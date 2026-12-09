"""Bot usage analytics: daily aggregation + persistent mart.

Raw material is the durable inbox log (every inbound MAX update with its full
payload). The worker periodically recomputes recent days into analytics_daily
— the admin page reads only that mart, so usage growth never slows the page
down. The mart stores per-day user id lists (JSON) so period-unique counts
and returning-user logic stay correct across multi-day windows.

Metric definitions mirror the reference report:
  unique users   — distinct sender ids active that day
  new starts     — bot_started events (a user launching the bot fresh)
  sessions       — series of actions with a 30-minute inactivity gap
  returning      — active users whose first-ever activity predates that day
  actions        — user-initiated updates (callbacks + user messages + starts)
  button clicks  — message_callback count
  text questions — message_created rows that are not slash commands
  bot stops      — bot_stopped updates, if MAX ever emits them
  errors         — rows that failed processing and never succeeded
"""

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..models import AnalyticsDaily, InboxEvent

MSK = ZoneInfo("Europe/Moscow")
SESSION_GAP = timedelta(minutes=30)

# worker recompute window: today + yesterday, since today's events keep
# arriving and yesterday straddles the midnight boundary. Older rows are
# immutable (inbox rows never change retroactively).
RECOMPUTE_DAYS = 2


@dataclass
class DayAcc:
    """Accumulator for one MSK day while scanning inbox rows."""

    users: set[int] = field(default_factory=set)
    starts: int = 0
    actions: int = 0
    clicks: int = 0
    texts: int = 0
    stops: int = 0
    errors: int = 0
    touches: dict[int, list[datetime]] = field(default_factory=dict)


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


def scan_inbox(rows: list[InboxEvent]) -> tuple[dict[str, DayAcc], dict[int, datetime]]:
    """Group inbox rows into per-day accumulators + first-ever-seen per user."""
    days: dict[str, DayAcc] = {}
    first_seen: dict[int, datetime] = {}

    for row in rows:
        uid, kind = classify(row)
        ts = row.received_at
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        iso = ts.astimezone(MSK).date().isoformat()
        acc = days.setdefault(iso, DayAcc())

        if row.last_error and not row.processed_at:
            acc.errors += 1
        if uid is None:
            continue

        if uid not in first_seen or ts < first_seen[uid]:
            first_seen[uid] = ts

        acc.users.add(uid)
        acc.touches.setdefault(uid, []).append(ts)
        if kind in ("click", "text", "command"):
            acc.actions += 1
        if kind == "start":
            acc.starts += 1
            acc.actions += 1
        elif kind == "click":
            acc.clicks += 1
        elif kind == "text":
            acc.texts += 1
        elif kind == "stop":
            acc.stops += 1

    return days, first_seen


def count_sessions(touches: dict[int, list[datetime]]) -> int:
    total = 0
    for times in touches.values():
        if not times:
            continue
        times.sort()
        sessions = 1
        for prev, cur in zip(times, times[1:]):
            if cur - prev > SESSION_GAP:
                sessions += 1
        total += sessions
    return total


async def compute_day(session: AsyncSession, iso_date: str) -> AnalyticsDaily:
    """Recompute one MSK day from the inbox and upsert the mart row."""
    rows = list((await session.execute(select(InboxEvent))).scalars())
    days, first_seen = scan_inbox(rows)
    acc = days.get(iso_date, DayAcc())

    day_start = datetime.strptime(iso_date, "%Y-%m-%d").date()
    returning = sum(
        1 for uid in acc.users
        if uid in first_seen and first_seen[uid].astimezone(MSK).date() < day_start
    )

    row = (await session.execute(
        select(AnalyticsDaily).where(AnalyticsDaily.date == iso_date)
    )).scalar_one_or_none()
    if row is None:
        row = AnalyticsDaily(date=iso_date)
        session.add(row)
    row.users_count = len(acc.users)
    row.starts = acc.starts
    row.sessions = count_sessions(acc.touches)
    row.returning_users = returning
    row.actions = acc.actions
    row.clicks = acc.clicks
    row.texts = acc.texts
    row.stops = acc.stops
    row.errors = acc.errors
    row.user_ids = json.dumps(sorted(acc.users))
    row.computed_at = datetime.now(timezone.utc)
    await session.commit()
    return row


async def recompute_recent(session: AsyncSession, days: int = RECOMPUTE_DAYS) -> list[str]:
    """Refresh the mart for the trailing window (today backwards)."""
    today = datetime.now(MSK).date()
    updated = []
    for i in range(days):
        iso = (today - timedelta(days=i)).isoformat()
        await compute_day(session, iso)
        updated.append(iso)
    return updated


async def backfill(session: AsyncSession) -> int:
    """First-run fill: compute every day present in the inbox. Returns count."""
    rows = list((await session.execute(select(InboxEvent))).scalars())
    if not rows:
        return 0
    days, _ = scan_inbox(rows)
    existing = set((await session.execute(select(AnalyticsDaily.date))).scalars())
    filled = 0
    isos = sorted(set(days) | {datetime.now(MSK).date().isoformat()})
    for iso in isos:
        if iso not in existing:
            await compute_day(session, iso)
            filled += 1
    return filled


# ---------- reading the mart (what the admin page uses) ----------


@dataclass
class DayStat:
    date: str  # dd.mm
    iso: str
    users_count: int
    starts: int
    sessions: int
    returning: int
    actions: int
    clicks: int
    texts: int
    stops: int
    errors: int


async def read_stats(session: AsyncSession, days: int = 10) -> tuple[list[DayStat], dict]:
    """Read the mart for the trailing `days` window, newest day first.

    Returns (per-day rows, totals). Period-unique users come from the stored
    id lists; every other column sums.
    """
    today = datetime.now(MSK).date()
    start = (today - timedelta(days=days - 1)).isoformat()
    rows = list((await session.execute(
        select(AnalyticsDaily).where(AnalyticsDaily.date >= start).order_by(AnalyticsDaily.date.desc())
    )).scalars())

    stats: list[DayStat] = []
    all_users: set[int] = set()
    tot = dict.fromkeys(("users", "starts", "sessions", "returning", "actions", "clicks", "texts", "stops", "errors"), 0)
    for r in rows:
        d = datetime.strptime(r.date, "%Y-%m-%d").date()
        stats.append(DayStat(
            date=d.strftime("%d.%m"), iso=r.date,
            users_count=r.users_count, starts=r.starts, sessions=r.sessions,
            returning=r.returning_users, actions=r.actions, clicks=r.clicks,
            texts=r.texts, stops=r.stops, errors=r.errors,
        ))
        try:
            all_users |= set(json.loads(r.user_ids or "[]"))
        except ValueError:
            pass
        for key in ("starts", "sessions", "actions", "clicks", "texts", "stops", "errors"):
            tot[key] += getattr(r, key)
        tot["returning"] += r.returning_users
    tot["users"] = len(all_users)
    return stats, tot
