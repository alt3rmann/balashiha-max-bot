"""Background worker: periodic sheet re-import and due-reminder delivery.

Run: python worker.py
No polling of the MAX API — webhooks are the only inbound transport.
"""

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app.bot import MaxApiClient
from app.config import settings
from app.db import SessionLocal, init_db
from app.importer import GoogleSheetsImporter
from app.models import Event, EventStatus
from app.services import due_reminders, inbox, mark_sent, upsert_events
from app.services.settings import lead_label
from sqlalchemy import select

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("worker")

TRASH_DAYS = 14


async def import_once(client: MaxApiClient | None = None) -> None:
    """One import cycle. Skips silently when the admin disabled auto-import
    (settings key import_enabled='0'); records last-run stats under
    import_last for /admin/import. Notifies category subscribers about
    genuinely new published events (deduped via notification_log)."""
    from app.services.settings import IMPORT_LAST_KEY, is_import_enabled, set_setting

    async with SessionLocal() as session:
        if not await is_import_enabled(session):
            logger.info("import: skipped (disabled in admin)")
            return

    importer = GoogleSheetsImporter()
    result = importer.fetch_result()
    for issue in result.issues:
        logger.warning("import row %s [%s] %s", issue.row, issue.code, issue.message)

    created = updated = 0
    created_ids: list = []
    if result.events:
        async with SessionLocal() as session:
            created, updated, created_ids = await upsert_events(session, result.events)
    else:
        logger.info("import: no events fetched")

    last = {
        "finished_at_msk": datetime.now(timezone.utc)
        .astimezone(ZoneInfo("Europe/Moscow"))
        .strftime("%d.%m.%Y %H:%M:%S"),
        "created": created,
        "updated": updated,
        "issues": len(result.issues),
        "issue_messages": [f"row {i.row} [{i.code}] {i.message}" for i in result.issues[:50]],
    }
    async with SessionLocal() as session:
        await set_setting(session, IMPORT_LAST_KEY, json.dumps(last, ensure_ascii=False))
    logger.info("import: %d created, %d updated, %d issues", created, updated, len(result.issues))

    if created_ids and client is not None and client.token:
        from app.services.broadcast import notify_new_events

        async with SessionLocal() as session:
            nstats = await notify_new_events(session, client, created_ids)
        if nstats["events"]:
            logger.info(
                "new-event notifications: %d events, %d sent, %d failed",
                nstats["events"], nstats["sent"], nstats["failed"],
            )


async def purge_trash() -> None:
    """Hard-delete events sitting in the trash longer than TRASH_DAYS.

    Rows cascade away favorites/reminders/notification_log references thanks
    to FK ondelete=CASCADE."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=TRASH_DAYS)
    async with SessionLocal() as session:
        rows = list((await session.execute(
            select(Event).where(Event.deleted_at.is_not(None), Event.deleted_at < cutoff)
        )).scalars())
        for ev in rows:
            logger.info("trash purge: deleting %s (%s)", ev.id, ev.title)
            await session.delete(ev)
        await session.commit()
        if rows:
            logger.info("trash purge: %d events deleted", len(rows))


async def archive_finished_events() -> None:
    """Slow-lane life-cycle housekeeping: finished events -> archive."""
    from app.services.events import auto_archive

    async with SessionLocal() as session:
        await auto_archive(session)


async def extend_recurring_events() -> None:
    """Slow lane: keep weekly series materialised GENERATION_HORIZON_WEEKS ahead."""
    from app.services.recurrence import repair_manual_series, rolling_extend

    async with SessionLocal() as session:
        await repair_manual_series(session)
        await rolling_extend(session)


async def resolve_reminder_delivery(session, reminder) -> tuple:
    """Resolve when/what a pending reminder fires for.

    Returns (starts_at, skip). Occurrence reminders take their time from the
    occurrence, not the event; a cancelled or missing occurrence means the
    date must not fire (double safety — cancel_occurrence already cancels
    pending rows)."""
    from app.models import Event, EventOccurrence, OccurrenceStatus
    from sqlalchemy import select as _select

    event = (
        await session.execute(_select(Event).where(Event.id == reminder.event_id))
    ).scalar_one_or_none()
    from app.services.events import is_event_visible
    if event is None or not is_event_visible(event):
        return None, True

    starts = event.starts_at
    if reminder.occurrence_id is not None:
        occ = (
            await session.execute(
                _select(EventOccurrence).where(EventOccurrence.id == reminder.occurrence_id))
        ).scalar_one_or_none()
        if occ is None or occ.status == OccurrenceStatus.cancelled:
            return None, True
        starts = occ.starts_at
    if starts.tzinfo is None:
        starts = starts.replace(tzinfo=timezone.utc)
    return starts, False


async def deliver_due_reminders(client: MaxApiClient) -> None:
    async with SessionLocal() as session:
        reminders = await due_reminders(session)
        for reminder in reminders:
            event = (
                await session.execute(select(Event).where(Event.id == reminder.event_id))
            ).scalar_one_or_none()
            starts, skip = await resolve_reminder_delivery(session, reminder)
            if skip or event is None:
                await mark_sent(session, reminder)
                continue
            msk = starts.astimezone(ZoneInfo("Europe/Moscow"))
            lines = [f"⏰ Напоминание ({lead_label(reminder.lead_minutes)} до начала):",
                     f"🎫 {event.title}",
                     f"🕐 {msk.strftime('%d.%m.%Y в %H:%M')} мск"]
            if event.location:
                lines.append(f"📍 {event.location}")
            link = event.registration or event.url
            if link:
                lines.append(f"🔗 {link}")
            text = "\n".join(lines)
            if client.token:
                from app.bot.ui import notify_keyboard
                from app.models import User
                user = (
                    await session.execute(select(User).where(User.id == reminder.user_id))
                ).scalar_one_or_none()
                if user is not None:
                    try:
                        await client.send_message(
                            user_id=user.max_user_id, text=text,
                            attachments=notify_keyboard(event))
                    except Exception:
                        logger.exception("reminder %s delivery failed", reminder.id)
                        continue
            else:
                logger.info("reminder suppressed (no token): %s", text)
            await mark_sent(session, reminder)


async def deliver_feedback_requests(client: MaxApiClient) -> None:
    """Slow-lane feedback pass over the app's own session factory."""
    await send_feedback_requests(client, session_factory=SessionLocal)


async def send_feedback_requests(client: MaxApiClient, session_factory=None) -> dict:
    """Post-event feedback (Phase 6.3): one «Как прошло?» per tracker.

    Window: the event ended 3-24h ago (ends_at, falling back to starts_at —
    most events in the sheet have no explicit end). Recurring series are
    skipped: they don't end. Dedup: Favorite.feedback_requested_at is stamped
    after a successful (or suppressed) send, so re-runs never ask twice."""
    from app.bot.ui import cb, keyboard
    from app.models import Favorite, User

    factory = session_factory or SessionLocal
    now = datetime.now(timezone.utc)
    stats = {"asked": 0, "failed": 0}
    async with factory() as session:
        candidates = list((await session.execute(
            select(Event, Favorite, User)
            .join(Favorite, Favorite.event_id == Event.id)
            .join(User, User.id == Favorite.user_id)
            .where(
                Favorite.feedback_requested_at.is_(None),
                Event.deleted_at.is_(None),
                Event.recurrence_kind == "none",
                Event.status.in_([
                    EventStatus.announced, EventStatus.registration,
                    EventStatus.ongoing, EventStatus.results, EventStatus.archive,
                ]),
            )
        )).all())
        for event, fav, user in candidates:
            end = event.ends_at or event.starts_at
            if end.tzinfo is None:
                end = end.replace(tzinfo=timezone.utc)
            age = now - end
            if not (timedelta(hours=3) <= age <= timedelta(hours=24)):
                continue
            ref = str(event.id).replace("-", "")[:8]
            text = (
                f"Как прошло «{event.title}»? 🙂\n"
                "Пара секунд — оцени, пожалуйста: это помогает организаторам "
                "понять, что нравится жителям."
            )
            attachments = keyboard([
                cb("👍 Понравилось", f"fb:{ref}:up"),
                cb("👎 Не очень", f"fb:{ref}:down"),
            ], [
                cb("🏠 Главное меню", "menu"),
            ])
            sent = False
            if client.token:
                try:
                    await client.send_message(user_id=user.max_user_id, text=text, attachments=attachments)
                    sent = True
                except Exception:
                    logger.exception("feedback request failed user=%s event=%s", user.max_user_id, event.id)
                    stats["failed"] += 1
                    continue
            else:
                logger.info("feedback request suppressed (no token): %s", text[:60])
                sent = True  # don't re-attempt in token-less environments
            if sent:
                fav.feedback_requested_at = now
                stats["asked"] += 1
        await session.commit()
    if stats["asked"] or stats["failed"]:
        logger.info("feedback requests: %d sent, %d failed", stats["asked"], stats["failed"])
    return stats


INBOX_RETENTION_DAYS = 183  # ~6 months


async def purge_inbox() -> None:
    """Delete processed inbox rows older than the retention window.

    The inbox doubles as the analytics raw log; everything it feeds is
    already aggregated into analytics_daily long before 6 months pass, so
    dropping raw rows loses no reportable information.
    """
    from sqlalchemy import delete
    from app.models import InboxEvent

    cutoff = datetime.now(timezone.utc) - timedelta(days=INBOX_RETENTION_DAYS)
    async with SessionLocal() as session:
        result = await session.execute(
            delete(InboxEvent).where(
                InboxEvent.received_at < cutoff,
                InboxEvent.processed_at.is_not(None),
            )
        )
        await session.commit()
        if result.rowcount:
            logger.info("inbox retention: %d rows older than %d days deleted", result.rowcount, INBOX_RETENTION_DAYS)


async def refresh_analytics(backfill_done: bool) -> bool:
    """Recompute recent days into the analytics mart; backfill on first pass."""
    from app.services.analytics import backfill, recompute_recent

    async with SessionLocal() as session:
        if not backfill_done:
            filled = await backfill(session)
            if filled:
                logger.info("analytics backfill: %d days computed", filled)
            backfill_done = True
        updated = await recompute_recent(session)
    logger.info("analytics refreshed: %s", ", ".join(sorted(updated)))
    return backfill_done


async def drain_inbox(client: MaxApiClient) -> None:
    """Retryable inbox pass: webhook stores updates durably, worker finishes
    anything the background task couldn't (handler error, restart, etc.)."""
    async with SessionLocal() as session:
        stats = await inbox.process_pending(session, client=client)
    if stats["processed"] or stats["failed"]:
        logger.info("inbox drain: %d processed, %d failed", stats["processed"], stats["failed"])


async def write_heartbeat() -> None:
    """Freshness marker for the external watchdog. Written ONLY after a
    cycle where the core lanes (inbox drain + reminders) completed without
    an exception: a process stuck in a dirty error loop (2026-12-14 outage)
    must look dead to monitoring even though the loop keeps spinning."""
    from app.services.settings import set_setting

    async with SessionLocal() as session:
        await set_setting(session, "worker_heartbeat", datetime.now(timezone.utc).isoformat())


async def main() -> None:
    await init_db()
    client = MaxApiClient()
    await import_once(client)
    analytics_backfilled = False
    last_slow_pass = -3600.0  # first loop iteration runs the slow lane at once
    while True:
        await asyncio.sleep(settings.reminder_poll_seconds)
        try:
            await drain_inbox(client)
            await deliver_due_reminders(client)
            await import_once(client)
            await purge_trash()
            # slow lane, once an hour: mart recompute + inbox retention
            now = asyncio.get_event_loop().time()
            if now - last_slow_pass >= 3600:
                last_slow_pass = now
                analytics_backfilled = await refresh_analytics(analytics_backfilled)
                await purge_inbox()
                await extend_recurring_events()
                await archive_finished_events()
                await deliver_feedback_requests(client)
        except Exception:
            logger.exception("worker cycle failed")
            continue  # no heartbeat on a dirty cycle — watchdog must notice
        try:
            await write_heartbeat()
        except Exception:
            logger.exception("heartbeat write failed")


if __name__ == "__main__":
    asyncio.run(main())
