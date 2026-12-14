import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Event, Reminder, ReminderStatus, User


async def schedule_reminder(
    session: AsyncSession,
    user: User,
    event_id: uuid.UUID | str,
    fire_at: datetime,
    lead_minutes: int = 1440,
) -> Reminder | None:
    """Create a pending reminder for one lead interval; returns existing one if already scheduled."""
    event_id = uuid.UUID(str(event_id))
    event = (await session.execute(select(Event).where(Event.id == event_id))).scalar_one_or_none()
    if event is None:
        return None
    stmt = select(Reminder).where(
        Reminder.user_id == user.id,
        Reminder.event_id == event_id,
        Reminder.lead_minutes == lead_minutes,
        Reminder.occurrence_id.is_(None),
    )
    existing = (await session.execute(stmt)).scalar_one_or_none()
    if existing is not None:
        # The unique index ignores status, so a cancelled row still occupies
        # the key. Revive it instead of inserting a duplicate (IntegrityError
        # caused the 2026-12-14 poisonous inbox row).
        if existing.status != ReminderStatus.pending:
            existing.status = ReminderStatus.pending
            existing.fire_at = fire_at
            await session.commit()
            await session.refresh(existing)
        return existing
    reminder = Reminder(user_id=user.id, event_id=event_id, fire_at=fire_at, lead_minutes=lead_minutes)
    session.add(reminder)
    await session.commit()
    await session.refresh(reminder)
    return reminder


async def cancel_pending_reminders(session: AsyncSession, user: User, event_id: uuid.UUID | str) -> int:
    """Cancel all pending reminders for user+event (untrack). Returns count."""
    from sqlalchemy import update
    event_id = uuid.UUID(str(event_id))
    stmt = (
        update(Reminder)
        .where(
            Reminder.user_id == user.id,
            Reminder.event_id == event_id,
            Reminder.status == ReminderStatus.pending,
        )
        .values(status=ReminderStatus.cancelled)
    )
    result = await session.execute(stmt)
    await session.commit()
    return result.rowcount or 0


async def cancel_event_reminders(session: AsyncSession, event_id: uuid.UUID | str) -> int:
    """Cancel ALL pending reminders of an event (event cancelled in admin)."""
    from sqlalchemy import update
    event_id = uuid.UUID(str(event_id))
    stmt = (
        update(Reminder)
        .where(Reminder.event_id == event_id, Reminder.status == ReminderStatus.pending)
        .values(status=ReminderStatus.cancelled)
    )
    result = await session.execute(stmt)
    await session.commit()
    return result.rowcount or 0


async def has_pending_reminder(session: AsyncSession, user: User, event_id: uuid.UUID | str) -> bool:
    event_id = uuid.UUID(str(event_id))
    stmt = select(Reminder).where(
        Reminder.user_id == user.id,
        Reminder.event_id == event_id,
        Reminder.status == ReminderStatus.pending,
    )
    return (await session.execute(stmt)).scalar_one_or_none() is not None


async def due_reminders(session: AsyncSession, now: datetime | None = None, limit: int = 100) -> list[Reminder]:
    now = now or datetime.now(timezone.utc)
    stmt = (
        select(Reminder)
        .where(Reminder.status == ReminderStatus.pending, Reminder.fire_at <= now)
        .order_by(Reminder.fire_at)
        .limit(limit)
    )
    return list((await session.execute(stmt)).scalars())


async def mark_sent(session: AsyncSession, reminder: Reminder) -> None:
    reminder.status = ReminderStatus.sent
    await session.commit()
