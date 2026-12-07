"""Broadcast messages to bot subscribers/watchers from the admin UI.

Audience for an event = users tracking the event OR subscribed to its
category OR subscribed to everything. Delivery is inline (small userbase);
failures are logged per-user and never abort the batch.
"""
import logging
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Event, Favorite, Subscription, User
from ..config import settings

logger = logging.getLogger(__name__)


async def event_audience(session: AsyncSession, event: Event) -> list[User]:
    """Distinct active users watching this event in any way."""
    uid_rows: set[uuid.UUID] = set()
    favs = await session.execute(
        select(Favorite.user_id).where(Favorite.event_id == event.id)
    )
    uid_rows.update(r[0] for r in favs.all())
    from sqlalchemy import or_
    if event.category:
        cat_clause = or_(Subscription.category.is_(None), Subscription.category == event.category)
    else:
        cat_clause = Subscription.category.is_(None)
    subs = await session.execute(
        select(Subscription.user_id).where(Subscription.is_active.is_(True), cat_clause)
    )
    uid_rows.update(r[0] for r in subs.all())
    if not uid_rows:
        return []
    users = await session.execute(
        select(User).where(User.id.in_(uid_rows), User.is_active.is_(True), User.max_user_id != settings.max_bot_user_id)
    )
    return list(users.scalars())


async def broadcast(session: AsyncSession, users: list[User], text: str) -> tuple[int, int]:
    """Send text to each user. Returns (sent, failed)."""
    from ..bot import MaxApiClient  # lazy: bot pulls httpx

    client = MaxApiClient()
    sent = failed = 0
    for user in users:
        try:
            await client.send_message(user_id=user.max_user_id, text=text)
            sent += 1
        except Exception:
            failed += 1
            logger.exception("broadcast to %s failed", user.max_user_id)
    return sent, failed


def cancellation_text(event: Event, when_msk: str) -> str:
    lines = [
        "❌ Мероприятие отменено:",
        f"🎫 {event.title}",
        f"🕐 должно было пройти {when_msk} мск",
    ]
    if event.location:
        lines.append(f"📍 {event.location}")
    return "\n".join(lines)


def change_text(event: Event, when_msk: str) -> str:
    lines = [
        "✏️ Мероприятие изменилось:",
        f"🎫 {event.title}",
        f"🕐 {when_msk} мск",
    ]
    if event.location:
        lines.append(f"📍 {event.location}")
    link = event.registration or event.url
    if link:
        lines.append(f"🔗 {link}")
    lines.append("")
    lines.append("Открой афишу в боте, чтобы посмотреть детали.")
    return "\n".join(lines)
