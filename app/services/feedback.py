"""«Вопрос организаторам» inbox (Phase 6.2) and post-event feedback (6.3)."""
import logging
import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import EventFeedback, OrganizerQuestion, User

logger = logging.getLogger(__name__)

QUESTIONS_ADMIN_URL = "https://bal.tensey.ru/admin/questions"


async def add_organizer_question(session: AsyncSession, user: User, text: str) -> OrganizerQuestion:
    row = OrganizerQuestion(user_id=user.id, text=text.strip()[:4000], status="new")
    session.add(row)
    await session.commit()
    return row


async def notify_admins_new_question(session: AsyncSession, client, question_text: str) -> tuple[int, int]:
    """Ping the admins (settings.admin_notify_users, comma-separated max_user_id's)
    that a new question arrived. Empty setting -> nobody, (0, 0).

    Every recipient is independent: a send failure (user never started a
    dialog with the bot, network error) is logged, never raised — the
    question itself is already committed and must not be lost."""
    from .settings import get_admin_notify_users

    ids = await get_admin_notify_users(session)
    if not ids or client is None:
        return 0, 0
    from ..bot.ui import notify_keyboard

    text = f"❓ Новый вопрос организаторам:\n\n{question_text}\n\nОтветить: {QUESTIONS_ADMIN_URL}"
    attachments = notify_keyboard()
    sent = failed = 0
    for uid in ids:
        try:
            await client.send_message(user_id=uid, text=text, attachments=attachments)
            sent += 1
        except Exception:
            failed += 1
            logger.exception("admin question notify to %s failed", uid)
    return sent, failed


async def answer_organizer_question(
    session: AsyncSession, question: OrganizerQuestion, answer: str, answered_by: str | None,
) -> None:
    """Store the admin's answer and close the question. Delivery to the user
    is the caller's job (needs the bot client)."""
    question.answer_text = answer.strip()[:4000]
    question.answered_at = datetime.now(timezone.utc)
    question.answered_by = (answered_by or "")[:100] or None
    question.status = "answered"
    await session.commit()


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
