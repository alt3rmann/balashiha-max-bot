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
) -> Reminder | None:
    """Create a pending reminder for an event; returns existing one if already scheduled."""
    event_id = uuid.UUID(str(event_id))
    event = (await session.execute(select(Event).where(Event.id == event_id))).scalar_one_or_none()
    if event is None:
        return None
    stmt = select(Reminder).where(
        Reminder.user_id == user.id,
        Reminder.event_id == event_id,
        Reminder.status == ReminderStatus.pending,
    )
    existing = (await session.execute(stmt)).scalar_one_or_none()
    if existing is not None:
        return existing
    reminder = Reminder(user_id=user.id, event_id=event_id, fire_at=fire_at)
    session.add(reminder)
    await session.commit()
    await session.refresh(reminder)
    return reminder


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
