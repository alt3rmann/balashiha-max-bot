"""Tracking = the merged 'favorite + remind' concept shown to users as
«Отслеживать». Tracking an event stores a Favorite row (the list source)
and schedules one reminder per configured lead interval. Untracking removes
both."""
import logging
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Event, User
from . import reminders as rem_svc
from .favorites import add_favorite, is_favorite, list_favorites, remove_favorite
from .settings import get_reminder_leads
from ..config import settings

logger = logging.getLogger(__name__)


async def track_event(session: AsyncSession, user: User, event: Event) -> bool:
    """Start tracking: favorite + reminders per admin-configured intervals.
    Returns False when already tracked."""
    if not await add_favorite(session, user, event.id):
        return False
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
