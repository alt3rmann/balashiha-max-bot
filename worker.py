"""Background worker: periodic sheet re-import and due-reminder delivery.

Run: python worker.py
No polling of the MAX API — webhooks are the only inbound transport.
"""

import asyncio
import json
import logging
from datetime import datetime, timezone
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


async def import_once() -> None:
    """One import cycle. Skips silently when the admin disabled auto-import
    (settings key import_enabled='0'); records last-run stats under
    import_last for /admin/import."""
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
    if result.events:
        async with SessionLocal() as session:
            created, updated = await upsert_events(session, result.events)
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


async def deliver_due_reminders(client: MaxApiClient) -> None:
    async with SessionLocal() as session:
        reminders = await due_reminders(session)
        for reminder in reminders:
            event = (
                await session.execute(select(Event).where(Event.id == reminder.event_id))
            ).scalar_one_or_none()
            if event is None or event.is_cancelled:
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
    await import_once()
    while True:
        await asyncio.sleep(settings.reminder_poll_seconds)
        try:
            await drain_inbox(client)
            await deliver_due_reminders(client)
            await import_once()
        except Exception:
            logger.exception("worker cycle failed")


if __name__ == "__main__":
    asyncio.run(main())
