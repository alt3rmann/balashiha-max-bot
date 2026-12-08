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
from app.models import Event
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


async def deliver_due_reminders(client: MaxApiClient) -> None:
    async with SessionLocal() as session:
        reminders = await due_reminders(session)
        for reminder in reminders:
            event = (
                await session.execute(select(Event).where(Event.id == reminder.event_id))
            ).scalar_one_or_none()
            if event is None or not event.is_active or event.deleted_at is not None:
                await mark_sent(session, reminder)
                continue
            starts = event.starts_at
            if starts.tzinfo is None:
                starts = starts.replace(tzinfo=timezone.utc)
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
                from app.models import User
                user = (
                    await session.execute(select(User).where(User.id == reminder.user_id))
                ).scalar_one_or_none()
                if user is not None:
                    try:
                        await client.send_message(user_id=user.max_user_id, text=text)
                    except Exception:
                        logger.exception("reminder %s delivery failed", reminder.id)
                        continue
            else:
                logger.info("reminder suppressed (no token): %s", text)
            await mark_sent(session, reminder)


async def drain_inbox(client: MaxApiClient) -> None:
    """Retryable inbox pass: webhook stores updates durably, worker finishes
    anything the background task couldn't (handler error, restart, etc.)."""
    async with SessionLocal() as session:
        stats = await inbox.process_pending(session, client=client)
    if stats["processed"] or stats["failed"]:
        logger.info("inbox drain: %d processed, %d failed", stats["processed"], stats["failed"])


async def main() -> None:
    await init_db()
    client = MaxApiClient()
    await import_once(client)
    while True:
        await asyncio.sleep(settings.reminder_poll_seconds)
        try:
            await drain_inbox(client)
            await deliver_due_reminders(client)
            await import_once(client)
            await purge_trash()
        except Exception:
            logger.exception("worker cycle failed")


if __name__ == "__main__":
    asyncio.run(main())
