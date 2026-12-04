"""Webhook update handler for the events bot MVP.

Parses MAX update payloads defensively (the upstream schema may evolve),
dispatches text commands, and never raises on malformed input.
"""

import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from .. import services
from .client import MaxApiClient

logger = logging.getLogger(__name__)

HELP = (
    "Бот мероприятий Балашихи. Команды:\n"
    "/events — ближайшие мероприятия\n"
    "/events <категория> — фильтр по категории\n"
    "/fav <id> — добавить в избранное\n"
    "/favorites — моё избранное\n"
    "/subscribe [категория] — подписка на новые события\n"
    "/remind <id> — напомнить за 24 часа до начала\n"
    "/report <текст> — сообщить об ошибке\n"
    "/help — справка"
)


def _fmt_events(events) -> str:
    if not events:
        return "Мероприятий пока нет."
    lines = []
    for ev in events:
        when = ev.starts_at.strftime("%d.%m.%Y %H:%M")
        lines.append(f"{services.event_ref(ev)} | {ev.title} — {when}" + (f" | {ev.location}" if ev.location else ""))
    return "\n".join(lines)


def _sender(update: dict[str, Any]) -> tuple[int | None, dict[str, Any]]:
    msg = update.get("message") or {}
    sender = msg.get("sender") or update.get("user") or {}
    uid = sender.get("user_id") or sender.get("id")
    try:
        return int(uid), sender
    except (TypeError, ValueError):
        return None, sender


def _text(update: dict[str, Any]) -> str:
    msg = update.get("message") or {}
    body = msg.get("body") or {}
    return (body.get("text") or msg.get("text") or "").strip()


async def _handle_command(session: AsyncSession, text: str, user) -> str:
    parts = text.split(maxsplit=1)
    cmd = parts[0].lower().lstrip("/")
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in ("start", "help"):
        return HELP
    if cmd == "events":
        events = await services.list_events(session, category=arg or None)
        return _fmt_events(events)
    if cmd == "fav" and arg:
        event = await services.get_event_by_user_ref(session, arg)
        if event is None:
            return "Событие не найдено."
        ok = await services.add_favorite(session, user, event.id)
        return "Добавлено в избранное." if ok else "Уже в избранном."
    if cmd == "favorites":
        return _fmt_events(await services.list_favorites(session, user))
    if cmd == "subscribe":
        await services.add_subscription(session, user, arg or None)
        return f"Подписка оформлена{': ' + arg if arg else ' на все события'}."
    if cmd == "remind" and arg:
        event = await services.get_event_by_user_ref(session, arg)
        if event is None:
            return "Событие не найдено."
        from datetime import timedelta
        from ..config import settings
        fire_at = event.starts_at - timedelta(minutes=settings.reminder_lead_minutes)
        await services.schedule_reminder(session, user, event.id, fire_at)
        return "Напоминание установлено."
    if cmd == "report" and arg:
        await services.add_error_report(session, user, arg)
        return "Спасибо, отчёт отправлен."
    return "Неизвестная команда. /help — справка."


async def handle_update(session: AsyncSession, update: dict[str, Any], client: MaxApiClient | None = None) -> None:
    """Process one MAX update. Side effects: DB writes + optional API replies."""
    update_type = update.get("update_type") or update.get("type") or ""
    sender_id, sender = _sender(update)
    logger.info("received update type=%s sender=%s", update_type or "unknown", sender_id)

    if sender_id is None:
        logger.info("update without sender (type=%s); ignored", update_type)
        return

    user = await services.get_or_create_user(
        session,
        max_user_id=sender_id,
        username=sender.get("username") or sender.get("name"),
        first_name=sender.get("first_name"),
    )

    if update_type == "bot_started":
        reply = HELP
    else:
        text = _text(update)
        if not text:
            logger.info("update %s has no text; ignored", update_type)
            return
        reply = await _handle_command(session, text, user)

    if client is not None and client.token:
        try:
            result = await client.send_message(user_id=sender_id, text=reply)
            logger.info("reply sent to %s result=%s", sender_id, result)
        except Exception:
            logger.exception("failed to send reply to %s", sender_id)
    else:
        logger.info("reply suppressed (no client token): %s", reply[:80])
