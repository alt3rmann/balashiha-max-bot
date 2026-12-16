"""Recurring events: materialised occurrences (Phase 3).

A recurring event (recurrence_kind weekly/manual) is one Event row plus
dated EventOccurrence rows. Weekly series are generated GENERATION_HORIZON_WEEKS
ahead and extended hourly by the worker (rolling_extend); manual series get
exactly the dates the admin picked (set_manual_dates).

Time of day comes from Event.starts_at in Europe/Moscow; everything is
stored tz-aware UTC. SQLite (tests) hands back naive datetimes, so every
read goes through _aware().

Rows the admin touched (cancel/move/restore => manual_edits=True, or status
other than scheduled) are never deleted by regeneration.
"""
import logging
import json
from typing import overload
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import WEEKDAY_CODES, Event, EventOccurrence, OccurrenceStatus, Reminder, ReminderStatus

logger = logging.getLogger(__name__)

MSK = ZoneInfo("Europe/Moscow")
GENERATION_HORIZON_WEEKS = 8
RECURRING_KINDS = ("weekly", "manual")


class OccurrenceError(ValueError):
    """Invalid per-date operation (past time, slot collision)."""


@overload
def _aware(dt: datetime) -> datetime: ...
@overload
def _aware(dt: None) -> None: ...
@overload
def _aware(dt: datetime | None) -> datetime | None: ...
def _aware(dt):
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def is_recurring(ev: Event) -> bool:
    return (ev.recurrence_kind or "none") in RECURRING_KINDS


def parse_days(value: str | None) -> list[int]:
    """'mon,thu,sat' -> [0, 3, 5]; unknown codes are ignored."""
    out = set()
    for part in (value or "").split(","):
        code = part.strip().lower()
        if code in WEEKDAY_CODES:
            out.add(WEEKDAY_CODES.index(code))
    return sorted(out)


def parse_times(value: str | None) -> dict[str, time]:
    """JSON '{"mon":"11:00","tue":"14:00"}' -> {code: time}; garbage ignored."""
    try:
        raw = json.loads(value) if value else {}
    except (ValueError, TypeError):
        return {}
    out: dict[str, time] = {}
    if not isinstance(raw, dict):
        return out
    for code, hhmm in raw.items():
        if not isinstance(code, str) or code not in WEEKDAY_CODES or not isinstance(hhmm, str):
            continue
        try:
            h, m = hhmm.split(":")
            out[code] = time(int(h), int(m))
        except (ValueError, TypeError):
            continue
    return out


def _ends(ev: Event, start: datetime) -> datetime | None:
    return start + timedelta(minutes=ev.duration_minutes) if ev.duration_minutes else None


def weekly_slots(ev: Event, now: datetime) -> list[datetime]:
    """Future weekly slot times (aware UTC) inside the horizon window."""
    days = parse_days(ev.recurrence_days)
    if ev.recurrence_kind != "weekly" or not days:
        return []
    now = _aware(now)
    template = _aware(ev.starts_at).astimezone(MSK)
    default_tod = time(template.hour, template.minute)
    per_day = parse_times(ev.recurrence_times)
    today = now.astimezone(MSK).date()
    first = max(today, template.date())
    horizon = today + timedelta(weeks=GENERATION_HORIZON_WEEKS)  # exclusive
    until = _aware(ev.recurrence_until)
    until_d: date | None = until.astimezone(MSK).date() if until else None
    slots = []
    d = first
    while d < horizon:
        if until_d is not None and d > until_d:
            break
        if d.weekday() in days:
            tod = per_day.get(WEEKDAY_CODES[d.weekday()], default_tod)
            start = datetime.combine(d, tod, tzinfo=MSK).astimezone(timezone.utc)
            if start > now:
                slots.append(start)
        d += timedelta(days=1)
    return slots


async def _rows(session: AsyncSession, ev: Event) -> list[EventOccurrence]:
    return list((await session.execute(
        select(EventOccurrence).where(EventOccurrence.event_id == ev.id).order_by(EventOccurrence.starts_at)
    )).scalars())


def _is_touched(occ: EventOccurrence) -> bool:
    return bool(occ.manual_edits) or occ.status != OccurrenceStatus.scheduled


def _taken_slots(rows: list[EventOccurrence]) -> set[datetime]:
    """Times blocked for generation: every existing start plus the original
    slot of moved rows (a moved Monday must not be recreated)."""
    taken = {_aware(o.starts_at) for o in rows}
    taken.update(_aware(o.moved_from) for o in rows if o.moved_from is not None)
    return taken


async def generate_occurrences(session: AsyncSession, event: Event, now: datetime | None = None) -> int:
    """Materialise missing weekly occurrences up to the horizon. Manual and
    one-off events are never auto-generated. Returns count created."""
    now = _aware(now) or datetime.now(timezone.utc)
    if event.recurrence_kind != "weekly":
        return 0
    taken = _taken_slots(await _rows(session, event))
    created = 0
    for start in weekly_slots(event, now):
        if start in taken:
            continue
        session.add(EventOccurrence(event_id=event.id, starts_at=start, ends_at=_ends(event, start)))
        taken.add(start)
        created += 1
    if created:
        await session.commit()
    await sync_event_start(session, event, now=now)
    return created


async def regenerate_future(session: AsyncSession, event: Event, now: datetime | None = None) -> None:
    """Series edited: drop future untouched rows that no longer match the
    schedule, then generate the missing ones. Cancelled/moved/manual rows and
    the past are kept; rows that still match stay as-is (their reminders
    survive)."""
    now = _aware(now) or datetime.now(timezone.utc)
    wanted = set(weekly_slots(event, now)) if event.recurrence_kind == "weekly" else set()
    for occ in await _rows(session, event):
        if _is_touched(occ) or _aware(occ.starts_at) <= now:
            continue
        if event.recurrence_kind == "manual":
            continue  # manual dates are managed by set_manual_dates only
        if _aware(occ.starts_at) in wanted:
            if occ.ends_at != _ends(event, _aware(occ.starts_at)):
                occ.ends_at = _ends(event, _aware(occ.starts_at))
            continue
        await session.delete(occ)
    await session.commit()
    await generate_occurrences(session, event, now=now)
    await sync_event_start(session, event, now=now)


async def set_manual_dates(
    session: AsyncSession, event: Event, dates: list[datetime], now: datetime | None = None,
    keep_existing: bool = False,
) -> int:
    """Manual series: make future untouched rows equal `dates`. Touched rows
    (cancelled/moved/edited) and the past survive. Returns count created.
    With keep_existing=True rows absent from `dates` are kept too — the edit
    form uses this because it never round-trips existing dates, so the input
    is purely additive there."""
    now = _aware(now) or datetime.now(timezone.utc)
    wanted = {_aware(d) for d in dates if _aware(d) > now}
    rows = await _rows(session, event)
    for occ in rows:
        start = _aware(occ.starts_at)
        if _is_touched(occ) or start <= now:
            continue
        if start in wanted:
            occ.ends_at = _ends(event, start)
        elif not keep_existing:
            await session.delete(occ)
    taken = _taken_slots([o for o in rows if o in session])
    created = 0
    for start in sorted(wanted):
        if start in taken:
            continue
        session.add(EventOccurrence(event_id=event.id, starts_at=start, ends_at=_ends(event, start)))
        created += 1
    await session.commit()
    await sync_event_start(session, event, now=now)
    return created


async def next_occurrence(session: AsyncSession, event: Event, now: datetime | None = None) -> EventOccurrence | None:
    """Nearest upcoming non-cancelled occurrence."""
    now = _aware(now) or datetime.now(timezone.utc)
    return (await session.execute(
        select(EventOccurrence).where(
            EventOccurrence.event_id == event.id,
            EventOccurrence.starts_at > now,
            EventOccurrence.status != OccurrenceStatus.cancelled,
        ).order_by(EventOccurrence.starts_at).limit(1)
    )).scalar_one_or_none()


async def upcoming_occurrences(
    session: AsyncSession, event: Event, limit: int = 5, now: datetime | None = None,
) -> list[EventOccurrence]:
    """Nearest upcoming occurrence rows including cancelled ones — the bot
    card's «Расписание» block shows cancellations explicitly."""
    now = _aware(now) or datetime.now(timezone.utc)
    return list((await session.execute(
        select(EventOccurrence).where(
            EventOccurrence.event_id == event.id,
            EventOccurrence.starts_at > now,
        ).order_by(EventOccurrence.starts_at).limit(limit)
    )).scalars())


async def display_dates_for(session: AsyncSession, events: list[Event], now: datetime | None = None) -> dict:
    """event.id -> datetime of the nearest upcoming occurrence, for recurring
    events only. Afisha lines show this date instead of Event.starts_at so a
    series appears once with its real next session. Per-event queries are
    acceptable: afisha pages are small."""
    out = {}
    for ev in events:
        if not is_recurring(ev):
            continue
        occ = await next_occurrence(session, ev, now=now)
        if occ is not None:
            out[ev.id] = occ.starts_at
    return out


async def get_occurrence_by_hex(session: AsyncSession, hex_id: str) -> EventOccurrence | None:
    """Resolve a dashless-hex occurrence id (occrem payload). Tries the exact
    uuid first, then a unique hex prefix."""
    import uuid as _u
    try:
        uid = _u.UUID(hex_id)
        return (await session.execute(
            select(EventOccurrence).where(EventOccurrence.id == uid)
        )).scalar_one_or_none()
    except (ValueError, AttributeError, TypeError):
        return None


async def sync_event_start(session: AsyncSession, event: Event, now: datetime | None = None) -> None:
    """Keep Event.starts_at/ends_at on the next upcoming slot (sorting,
    auto-archive, legacy readers). Weekly series keep their template time of
    day, so only an untouched slot is used for them."""
    if not is_recurring(event):
        return
    now = _aware(now) or datetime.now(timezone.utc)
    stmt = select(EventOccurrence).where(
        EventOccurrence.event_id == event.id,
        EventOccurrence.starts_at > now,
        EventOccurrence.status != OccurrenceStatus.cancelled,
    ).order_by(EventOccurrence.starts_at)
    if event.recurrence_kind == "weekly":
        stmt = stmt.where(EventOccurrence.status == OccurrenceStatus.scheduled)
    occ = (await session.execute(stmt.limit(1))).scalar_one_or_none()
    if occ is None:
        return
    start = _aware(occ.starts_at)
    if event.recurrence_kind == "weekly":
        # With per-day times the occurrence's clock time is not the template
        # time; copying it verbatim would corrupt the fallback time of day in
        # weekly_slots. Keep the template time, follow only the date.
        tmpl = _aware(event.starts_at).astimezone(MSK)
        occ_local = start.astimezone(MSK)
        start = datetime.combine(
            occ_local.date(), time(tmpl.hour, tmpl.minute), tzinfo=MSK,
        ).astimezone(timezone.utc)
    if _aware(event.starts_at) != start:
        event.starts_at = start
        event.ends_at = _aware(occ.ends_at)
        await session.commit()


async def repair_manual_series(session: AsyncSession, now: datetime | None = None) -> int:
    """Self-healing pass: a manual series whose Event.starts_at is still in
    the future but has no occurrence rows at all is invisible in the afisha
    (recurring entries without upcoming dates are dropped). This state only
    appears when the form roundtrip lost the picked dates; materialise the
    starts_at row so the event shows up instead of silently vanishing.
    Returns the number of series repaired."""
    from ..models import EventStatus
    now = _aware(now) or datetime.now(timezone.utc)
    events = list((await session.execute(
        select(Event).where(
            Event.recurrence_kind == "manual",
            Event.deleted_at.is_(None),
            Event.status.not_in([EventStatus.archive, EventStatus.cancelled]),
            Event.starts_at > now,
        )
    )).scalars())
    repaired = 0
    for ev in events:
        rows = await _rows(session, ev)
        if any(_aware(o.starts_at) > now for o in rows):
            continue
        if rows:
            # past rows exist: the series simply ran out — nothing to repair
            continue
        start = _aware(ev.starts_at)
        session.add(EventOccurrence(event_id=ev.id, starts_at=start, ends_at=_ends(ev, start)))
        repaired += 1
    if repaired:
        await session.commit()
        logger.warning("recurrence: repaired %d manual series without occurrences", repaired)
    return repaired


async def rolling_extend(session: AsyncSession, now: datetime | None = None) -> int:
    """Worker slow lane: extend every live weekly series to the horizon.
    Trash and terminal statuses (archive/cancelled) are skipped."""
    from ..models import EventStatus
    now = _aware(now) or datetime.now(timezone.utc)
    events = list((await session.execute(
        select(Event).where(
            Event.recurrence_kind == "weekly",
            Event.deleted_at.is_(None),
            Event.status.not_in([EventStatus.archive, EventStatus.cancelled]),
        )
    )).scalars())
    total = 0
    for ev in events:
        total += await generate_occurrences(session, ev, now=now)
    if total:
        logger.info("recurrence: %d occurrences generated", total)
    return total


# ---------------- per-date actions ----------------

async def cancel_occurrence(session: AsyncSession, occ: EventOccurrence, note: str | None) -> int:
    """Cancel one date: status cancelled, note saved, pending reminders of
    THIS date cancelled. Returns cancelled reminder count. The notification
    is a separate explicit admin action."""
    occ.status = OccurrenceStatus.cancelled
    occ.note = (note or "").strip() or None
    occ.manual_edits = True
    result = await session.execute(
        update(Reminder)
        .where(Reminder.occurrence_id == occ.id, Reminder.status == ReminderStatus.pending)
        .values(status=ReminderStatus.cancelled)
    )
    await session.commit()
    return result.rowcount or 0


async def _check_new_start(session: AsyncSession, occ: EventOccurrence, new_start: datetime, now: datetime) -> None:
    if new_start <= now:
        raise OccurrenceError("Новое время уже прошло")
    clash = (await session.execute(
        select(EventOccurrence.id).where(
            EventOccurrence.event_id == occ.event_id,
            EventOccurrence.starts_at == new_start,
            EventOccurrence.id != occ.id,
        )
    )).first()
    if clash is not None:
        raise OccurrenceError("На это время уже есть дата этого события")


async def _reschedule_reminders(session: AsyncSession, occ: EventOccurrence, start: datetime, now: datetime,
                                statuses: tuple[ReminderStatus, ...]) -> None:
    """Recompute fire_at = start - lead for the date's reminders. Reminders
    whose new fire time is already past stay cancelled (or get cancelled)."""
    rems = list((await session.execute(
        select(Reminder).where(Reminder.occurrence_id == occ.id, Reminder.status.in_(statuses))
    )).scalars())
    for r in rems:
        fire = start - timedelta(minutes=r.lead_minutes)
        r.fire_at = fire
        r.status = ReminderStatus.pending if fire > now else ReminderStatus.cancelled


async def move_occurrence(
    session: AsyncSession, occ: EventOccurrence, new_start: datetime, note: str | None,
    now: datetime | None = None,
) -> None:
    """Move one date. Reminders are kept and re-timed to the new start (the
    user asked to be reminded about this session). moved_from keeps the
    ORIGINAL slot across repeated moves."""
    now = _aware(now) or datetime.now(timezone.utc)
    new_start = _aware(new_start).astimezone(timezone.utc)
    await _check_new_start(session, occ, new_start, now)
    old = _aware(occ.starts_at)
    duration = (_aware(occ.ends_at) - old) if occ.ends_at is not None else None
    if occ.moved_from is None:
        occ.moved_from = old
    occ.starts_at = new_start
    occ.ends_at = new_start + duration if duration is not None else None
    occ.status = OccurrenceStatus.moved
    occ.note = (note or "").strip() or None
    occ.manual_edits = True
    await _reschedule_reminders(session, occ, new_start, now, (ReminderStatus.pending,))
    await session.commit()


async def restore_occurrence(session: AsyncSession, occ: EventOccurrence, now: datetime | None = None) -> None:
    """Undo a cancel: back to scheduled (or moved, if it had been moved), note
    cleared, cancelled reminders of the date revived when still in time."""
    now = _aware(now) or datetime.now(timezone.utc)
    if occ.status != OccurrenceStatus.cancelled:
        return
    occ.status = OccurrenceStatus.moved if occ.moved_from is not None else OccurrenceStatus.scheduled
    occ.note = None
    occ.manual_edits = True
    await _reschedule_reminders(session, occ, _aware(occ.starts_at), now, (ReminderStatus.cancelled,))
    await session.commit()
