"""Broadcast/notification delivery to bot subscribers and watchers.

Two notification flows:
- new-event: when an event becomes visible (import or admin publish), users
  subscribed to its category (or to everything) get a one-time notice;
- admin-triggered change/cancel notices to the event audience.

Every send is deduped through the notification_log table (event+user+kind)
so re-imports, toggle cycles and retried batches never spam twice.
"""
import logging
import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Event, EventStatus, Favorite, NotificationLog, Subscription, User
from ..config import settings

logger = logging.getLogger(__name__)

MSK = ZoneInfo("Europe/Moscow")


def fmt_msk(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(MSK).strftime("%d.%m.%Y в %H:%M")


def _event_cats(event: Event) -> list[str]:
    """Categories of an event for subscription matching: the category itself
    plus each part of a comma-joined compound ('мини-футбол, хоккей' matches
    subscribers of 'мини-футбол' and of 'хоккей')."""
    if not event.category:
        return []
    parts = [p.strip() for p in event.category.split(",") if p.strip()]
    return list(dict.fromkeys([event.category.strip(), *parts]))


async def already_notified(session: AsyncSession, event_id, user_id, kind: str, occurrence_id=None) -> bool:
    """Dedup key is (event, user, kind, occurrence); occurrence_id=None is the
    event-level notice, a different key from any per-date one."""
    occ_clause = (NotificationLog.occurrence_id.is_(None) if occurrence_id is None
                  else NotificationLog.occurrence_id == occurrence_id)
    row = (await session.execute(
        select(NotificationLog.id).where(
            NotificationLog.event_id == event_id,
            NotificationLog.user_id == user_id,
            NotificationLog.kind == kind,
            occ_clause,
        ).limit(1)
    )).first()
    return row is not None


async def _log_notified(session: AsyncSession, event_id, user_id, kind: str, occurrence_id=None) -> None:
    session.add(NotificationLog(event_id=event_id, user_id=user_id, kind=kind, occurrence_id=occurrence_id))


async def occurrence_audience(session: AsyncSession, event: Event, occurrence) -> list[User]:
    """Audience of one date of a series: users with a reminder on this date
    (any status: a cancel already switched them off) plus series trackers
    (favorites on the parent event). Category subscribers are not included:
    a per-date change concerns only people who follow the series."""
    from .events import is_event_visible
    if event.deleted_at is not None or not is_event_visible(event):
        return []
    from ..models import Reminder
    uid_rows: set[uuid.UUID] = set()
    rems = await session.execute(
        select(Reminder.user_id).where(Reminder.occurrence_id == occurrence.id)
    )
    uid_rows.update(r[0] for r in rems.all())
    favs = await session.execute(select(Favorite.user_id).where(Favorite.event_id == event.id))
    uid_rows.update(r[0] for r in favs.all())
    if not uid_rows:
        return []
    users = await session.execute(
        select(User).where(User.id.in_(uid_rows), User.is_active.is_(True), User.max_user_id != settings.max_bot_user_id)
    )
    return list(users.scalars())


async def event_audience(
    session: AsyncSession, event: Event, kind: str | None = None, occurrence=None,
) -> list[User]:
    """Distinct active users watching this event in any way (tracking it or
    subscribed to its category / everything).

    Hidden events (draft/results/archive/cancelled, trashed) have no
    audience, so they never broadcast. Exception: kind="cancel" also accepts
    a cancelled event, because the cancel notice is sent after the admin
    switched the status to cancelled.

    With `occurrence` the audience is scoped to that date (see
    occurrence_audience)."""
    from .events import is_event_visible
    if occurrence is not None:
        return await occurrence_audience(session, event, occurrence)
    if event.deleted_at is not None:
        return []
    allowed = is_event_visible(event) or (
        kind == "cancel" and event.status == EventStatus.cancelled
    )
    if not allowed:
        return []
    uid_rows: set[uuid.UUID] = set()
    favs = await session.execute(
        select(Favorite.user_id).where(Favorite.event_id == event.id)
    )
    uid_rows.update(r[0] for r in favs.all())
    from sqlalchemy import or_
    if event.category:
        cat_clause = or_(Subscription.category.is_(None), Subscription.category.in_(_event_cats(event)))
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


async def new_event_audience(session: AsyncSession, event: Event) -> list[User]:
    """Category subscribers (+ all-events subscribers) for a freshly published
    event. Trackers are irrelevant: the event has just appeared."""
    from sqlalchemy import or_
    if event.category:
        cat_clause = or_(Subscription.category.is_(None), Subscription.category.in_(_event_cats(event)))
    else:
        cat_clause = Subscription.category.is_(None)
    subs = await session.execute(
        select(Subscription.user_id).where(Subscription.is_active.is_(True), cat_clause)
    )
    uid_rows = {r[0] for r in subs.all()}
    if not uid_rows:
        return []
    users = await session.execute(
        select(User).where(User.id.in_(uid_rows), User.is_active.is_(True), User.max_user_id != settings.max_bot_user_id)
    )
    return list(users.scalars())


async def deliver(
    session: AsyncSession,
    client,
    users: list[User],
    event: Event,
    kind: str,
    text: str,
    occurrence=None,
) -> tuple[int, int]:
    """Send `text` to users, deduped by notification_log
    (event+user+kind+occurrence; occurrence=None = event-level notice).

    Returns (sent, failed). Log rows are committed per-user so a mid-batch
    crash never re-sends to people already notified."""
    occ_id = occurrence.id if occurrence is not None else None
    from ..bot.ui import notify_keyboard

    attachments = notify_keyboard(event)
    sent = failed = 0
    for user in users:
        if await already_notified(session, event.id, user.id, kind, occ_id):
            continue
        try:
            await client.send_message(user_id=user.max_user_id, text=text, attachments=attachments)
        except Exception:
            failed += 1
            logger.exception("notify %s/%s to %s failed", event.id, kind, user.max_user_id)
            continue
        try:
            await _log_notified(session, event.id, user.id, kind, occ_id)
            await session.commit()
        except Exception:
            await session.rollback()
            logger.exception("notify log write failed for user %s", user.max_user_id)
        sent += 1
    return sent, failed


def new_event_text(event: Event) -> str:
    lines = [
        f"🆕 Новое событие{f' ({event.category})' if event.category else ''}:",
        f"🎫 {event.title}",
        f"🕐 {fmt_msk(event.starts_at)} мск",
    ]
    if event.location:
        lines.append(f"📍 {event.location}")
    lines.append("")
    lines.append("Открой афишу в боте, чтобы посмотреть детали и начать отслеживать 🔔")
    return "\n".join(lines)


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


def occurrence_cancel_text(event: Event, occ) -> str:
    lines = [
        "❌ Занятие отменено:",
        f"🎫 {event.title}",
        f"🕐 {fmt_msk(occ.starts_at)} мск",
    ]
    if occ.note:
        lines.append(f"Причина: {occ.note}")
    if event.location:
        lines.append(f"📍 {event.location}")
    lines.append("")
    lines.append("Остальные даты по расписанию.")
    return "\n".join(lines)


def occurrence_move_text(event: Event, occ) -> str:
    lines = [
        "🔁 Занятие перенесено:",
        f"🎫 {event.title}",
    ]
    if occ.moved_from is not None:
        lines.append(f"было: {fmt_msk(occ.moved_from)} мск")
    lines.append(f"🕐 теперь: {fmt_msk(occ.starts_at)} мск")
    if occ.note:
        lines.append(f"Причина: {occ.note}")
    if event.location:
        lines.append(f"📍 {event.location}")
    return "\n".join(lines)


async def notify_new_events(session: AsyncSession, client, event_ids: list[uuid.UUID]) -> dict[str, int]:
    """Notify category subscribers about freshly published events.

    Only visible events (status in VISIBLE_STATUSES, not trashed) are sent;
    silently skips everything else."""
    from .events import is_event_visible
    stats = {"events": 0, "sent": 0, "failed": 0}
    for eid in event_ids:
        ev = (await session.execute(select(Event).where(Event.id == eid))).scalar_one_or_none()
        if ev is None or not is_event_visible(ev):
            continue
        users = await new_event_audience(session, ev)
        sent, failed = await deliver(session, client, users, ev, "new", new_event_text(ev))
        stats["events"] += 1
        stats["sent"] += sent
        stats["failed"] += failed
    return stats
