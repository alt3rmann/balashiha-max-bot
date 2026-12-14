"""Tracking = the merged 'favorite + remind' concept shown to users as
«Отслеживать». Tracking an event stores a Favorite row (the list source)
and schedules one reminder per configured lead interval. Untracking removes
both.

Recurring series (variant A of the rework plan): series-level tracking is
ONLY change-notifications — no date reminders are created, since every
occurrence has its own 🔔 button (`toggle_occurrence_reminder`)."""
import logging
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Event, EventOccurrence, OccurrenceStatus, Reminder, ReminderStatus, User
from . import reminders as rem_svc
from .favorites import add_favorite, is_favorite, list_favorites, remove_favorite
from .settings import get_reminder_leads
from ..config import settings

logger = logging.getLogger(__name__)


def _is_recurring(event: Event) -> bool:
    from .recurrence import is_recurring
    return is_recurring(event)


async def track_event(session: AsyncSession, user: User, event: Event) -> bool:
    """Start tracking: favorite + reminders per admin-configured intervals.
    Recurring series get NO event-level reminders (per-date 🔔 buttons cover
    that); tracking there means schedule-change notifications only.
    Returns False when already tracked."""
    if not await add_favorite(session, user, event.id):
        return False
    if _is_recurring(event):
        return True
    now = datetime.now(timezone.utc)
    starts = event.starts_at
    if starts.tzinfo is None:
        starts = starts.replace(tzinfo=timezone.utc)
    leads_h = await get_reminder_leads(session)
    for hours in leads_h:
        minutes = hours * 60
        fire_at = starts - timedelta(minutes=minutes)
        if fire_at <= now:
            continue  # too late for this interval, skip silently
        await rem_svc.schedule_reminder(session, user, event.id, fire_at, lead_minutes=minutes)
    return True


async def untrack_event(session: AsyncSession, user: User, event: Event) -> bool:
    """Stop tracking: remove favorite + cancel pending reminders."""
    removed = await remove_favorite(session, user, event.id)
    await rem_svc.cancel_pending_reminders(session, user, event.id)
    return removed


async def is_tracked(session: AsyncSession, user: User, event_id: uuid.UUID | str) -> bool:
    return await is_favorite(session, user, event_id)


async def list_tracked(session: AsyncSession, user: User) -> list[Event]:
    return await list_favorites(session, user)


# ---------------- per-date (occurrence) reminders ----------------

async def list_occ_reminded(session: AsyncSession, user: User, event_id) -> set:
    """Occurrence ids of one event the user has pending reminders on —
    renders 🔕 on those dates in the card."""
    stmt = select(Reminder.occurrence_id).where(
        Reminder.user_id == user.id,
        Reminder.event_id == uuid.UUID(str(event_id)),
        Reminder.occurrence_id.is_not(None),
        Reminder.status == ReminderStatus.pending,
    )
    return set((await session.execute(stmt)).scalars().all())


async def toggle_occurrence_reminder(session: AsyncSession, user: User, occ: EventOccurrence) -> bool:
    """occrem tap: schedule per-lead reminders for this one date, or cancel
    them when already set. Returns the new state (True = reminding)."""
    now = datetime.now(timezone.utc)
    stmt = select(Reminder).where(
        Reminder.user_id == user.id,
        Reminder.occurrence_id == occ.id,
        Reminder.status == ReminderStatus.pending,
    )
    existing = list((await session.execute(stmt)).scalars())
    if existing:
        for r in existing:
            r.status = ReminderStatus.cancelled
        await session.commit()
        return False

    starts = occ.starts_at
    if starts.tzinfo is None:
        starts = starts.replace(tzinfo=timezone.utc)
    leads_h = await get_reminder_leads(session)
    for hours in leads_h:
        minutes = hours * 60
        fire_at = starts - timedelta(minutes=minutes)
        if fire_at <= now:
            continue  # too late for this interval, skip silently
        dup = (await session.execute(select(Reminder).where(
            Reminder.user_id == user.id,
            Reminder.occurrence_id == occ.id,
            Reminder.lead_minutes == minutes,
        ))).scalar_one_or_none()
        if dup is not None:
            # unique index is status-blind: revive instead of duplicating
            if dup.status != ReminderStatus.pending:
                dup.status = ReminderStatus.pending
                dup.fire_at = fire_at
            continue
        session.add(Reminder(
            user_id=user.id, event_id=occ.event_id, occurrence_id=occ.id,
            fire_at=fire_at, lead_minutes=minutes,
        ))
    await session.commit()
    return True
