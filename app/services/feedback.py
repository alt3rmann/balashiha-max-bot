"""«Вопрос организаторам» inbox (Phase 6.2) and post-event feedback (6.3)."""
import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import EventFeedback, OrganizerQuestion, User


async def add_organizer_question(session: AsyncSession, user: User, text: str) -> OrganizerQuestion:
    row = OrganizerQuestion(user_id=user.id, text=text.strip()[:4000], status="new")
    session.add(row)
    await session.commit()
    return row


async def save_rating(
    session: AsyncSession, user: User, event_id: uuid.UUID | str, rating: str,
) -> EventFeedback | None:
    """upsert the user's rating for one event; unknown rating -> None."""
    if rating not in ("up", "down"):
        return None
    event_id = uuid.UUID(str(event_id))
    row = (await session.execute(select(EventFeedback).where(
        EventFeedback.user_id == user.id, EventFeedback.event_id == event_id,
    ))).scalar_one_or_none()
    if row is None:
        row = EventFeedback(user_id=user.id, event_id=event_id, rating=rating)
        session.add(row)
    else:
        row.rating = rating  # tapping the other button re-rates in place
    await session.commit()
    return row


async def save_feedback_comment(session: AsyncSession, feedback_id: int, comment: str) -> bool:
    row = (await session.execute(
        select(EventFeedback).where(EventFeedback.id == feedback_id))).scalar_one_or_none()
    if row is None:
        return False
    row.comment = comment.strip()[:2000]
    await session.commit()
    return True
