"""Daily bot usage analytics, aggregated from the durable inbox log.

Every inbound MAX update is stored in inbox_events with its full payload, so
the inbox doubles as an activity journal. We group rows by Moscow-local day
and classify each update: bot_started (new user), message_callback (button
tap), message_created with a command vs free text, errors (rows that ever
failed processing).

Metric definitions mirror the reference report:
  unique users   — distinct sender ids active that day
  new starts     — bot_started events (a user launching the bot fresh)
  sessions       — distinct (user, day) pairs with a 30-minute inactivity gap
                   splitting separate sessions of the same user
  returning      — active users whose first-ever activity predates that day
  actions        — user-initiated updates (callbacks + user messages + starts)
  button clicks  — message_callback count
  text questions — message_created rows that are not slash commands
  bot stops      — bot_stopped updates, if MAX ever emits them
  errors         — rows with attempts > 0 and no successful processing
"""

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import InboxEvent
from ..config import settings

MSK = ZoneInfo("Europe/Moscow")
SESSION_GAP = timedelta(minutes=30)


@dataclass
class DayStat:
    date: str  # dd.mm
    iso: str
    users: set[int] = field(default_factory=set)
    starts: int = 0
    actions: int = 0
    clicks: int = 0
    texts: int = 0
    stops: int = 0
    errors: int = 0
    sessions: int = 0
    returning: int = 0
    # internal: per-user ordered timestamps for session counting
    _touches: dict[int, list[datetime]] = field(default_factory=dict)


def _sender_id(payload: dict) -> int | None:
    cb = payload.get("callback") or {}
    msg = payload.get("message") or {}
    sender = cb.get("user") or payload.get("user") or msg.get("sender") or {}
    uid = sender.get("user_id") or sender.get("id")
    try:
        return int(uid) if uid is not None else None
    except (TypeError, ValueError):
        return None


def _text_of(payload: dict) -> str:
    msg = payload.get("message") or {}
    body = msg.get("body") or {}
    return (body.get("text") or msg.get("text") or "").strip()


def classify(row: InboxEvent) -> tuple[int | None, str]:
    """(sender_id, kind) where kind: start/click/text/command/stop/other."""
    try:
        payload = json.loads(row.payload)
    except (ValueError, TypeError):
        return None, "other"
    uid = _sender_id(payload)
    if uid == settings.max_bot_user_id:
        return None, "other"
    utype = row.update_type
    if utype == "bot_started":
        return uid, "start"
    if utype == "bot_stopped":
        return uid, "stop"
    if utype == "message_callback":
        return uid, "click"
    if utype == "message_created":
        text = _text_of(payload)
        if text.startswith("/"):
            return uid, "command"
        return uid, "text"
    return uid, "other"


async def daily_stats(session: AsyncSession, days: int = 10) -> list[DayStat]:
    """Per-day stats for the last `days` calendar days (MSK), newest first."""
    now_msk = datetime.now(MSK)
    today = now_msk.date()
    start_day = today - timedelta(days=days - 1)
    start_utc = datetime(start_day.year, start_day.month, start_day.day, tzinfo=MSK).astimezone(timezone.utc)

    rows = (
        (await session.execute(select(InboxEvent).order_by(InboxEvent.received_at)))
        .scalars()
        .all()
    )

    buckets: dict[str, DayStat] = {}
    for i in range(days):
        d = start_day + timedelta(days=i)
        iso = d.isoformat()
        buckets[iso] = DayStat(date=d.strftime("%d.%m"), iso=iso)

    first_seen: dict[int, datetime] = {}
    for row in rows:
        uid, _kind = classify(row)
        if uid is not None:
            ts = row.received_at
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            if uid not in first_seen or ts < first_seen[uid]:
                first_seen[uid] = ts

    for row in rows:
        ts = row.received_at
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        if ts < start_utc:
            continue
        iso = ts.astimezone(MSK).date().isoformat()
        st = buckets.get(iso)
        if st is None:
            continue
        uid, kind = classify(row)
        if row.last_error and not row.processed_at:
            st.errors += 1
        if uid is None:
            continue
        st.users.add(uid)
        st._touches.setdefault(uid, []).append(ts)
        if kind in ("click", "text", "command"):
            st.actions += 1
        if kind == "start":
            st.starts += 1
            st.actions += 1
        elif kind == "click":
            st.clicks += 1
        elif kind == "text":
            st.texts += 1
        elif kind == "stop":
            st.stops += 1

    for st in buckets.values():
        day_start_msk = datetime.strptime(st.iso, "%Y-%m-%d").replace(tzinfo=MSK)
        for uid, touches in st._touches.items():
            touches.sort()
            sessions = 1
            for prev, cur in zip(touches, touches[1:]):
                if cur - prev > SESSION_GAP:
                    sessions += 1
            st.sessions += sessions
            first = first_seen.get(uid)
            if first is not None and first.astimezone(MSK).date() < day_start_msk.date():
                st.returning += 1

    return [buckets[iso] for iso in sorted(buckets, reverse=True)]


def totals(stats: list[DayStat]) -> dict:
    all_users: set[int] = set()
    for st in stats:
        all_users |= st.users
    return {
        "users": len(all_users),
        "starts": sum(s.starts for s in stats),
        "sessions": sum(s.sessions for s in stats),
        "returning": sum(s.returning for s in stats),
        "actions": sum(s.actions for s in stats),
        "clicks": sum(s.clicks for s in stats),
        "texts": sum(s.texts for s in stats),
        "stops": sum(s.stops for s in stats),
        "errors": sum(s.errors for s in stats),
    }
