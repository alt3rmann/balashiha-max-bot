import logging
import re
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import String, and_, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Event, EventStatus
from ..schemas import EventIn

logger = logging.getLogger(__name__)

# Statuses shown in the bot's afisha. Everything else (draft, results,
# archive, cancelled) is hidden from listings, categories and broadcasts.
VISIBLE_STATUSES: tuple[str, ...] = (
    EventStatus.announced.value,
    EventStatus.registration.value,
    EventStatus.ongoing.value,
)


def is_visible_status(status) -> bool:
    if status is None:
        return False
    return getattr(status, "value", status) in VISIBLE_STATUSES


def visible_events_clause():
    """WHERE clauses for every bot-facing event query: visible life-cycle
    status and not in the trash."""
    return (
        Event.status.in_([EventStatus(s) for s in VISIBLE_STATUSES]),
        Event.deleted_at.is_(None),
    )


def is_event_visible(ev: Event) -> bool:
    return ev.deleted_at is None and is_visible_status(ev.status)

_HEX_PREFIX_RE = re.compile(r"^[0-9a-fA-F]{4,32}$")
# Length of the public "ref" shown to users in /events output.
USER_REF_LEN = 8



# ---------------- life-cycle transitions ----------------

class IllegalTransition(ValueError):
    pass


# Legal status moves. cancelled and archive are terminal (only the trash /
# restore flow touches them). announced -> draft is the "unpublish" edge used
# by the admin list toggle (draft <-> announced).
TRANSITIONS: dict[EventStatus, frozenset[EventStatus]] = {
    EventStatus.draft: frozenset({EventStatus.announced, EventStatus.cancelled}),
    EventStatus.announced: frozenset({
        EventStatus.registration, EventStatus.cancelled, EventStatus.archive, EventStatus.draft,
    }),
    EventStatus.registration: frozenset({
        EventStatus.ongoing, EventStatus.cancelled, EventStatus.archive,
    }),
    EventStatus.ongoing: frozenset({EventStatus.results, EventStatus.archive}),
    EventStatus.results: frozenset({EventStatus.archive}),
    EventStatus.cancelled: frozenset(),
    EventStatus.archive: frozenset(),
}

# Past-event auto-archive thresholds (worker slow lane).
ARCHIVE_AFTER = timedelta(hours=24)
RESULTS_ARCHIVE_AFTER = timedelta(days=30)


def can_transition(src, dst) -> bool:
    src, dst = EventStatus(src), EventStatus(dst)
    return src == dst or dst in TRANSITIONS[src]


def apply_status(ev: Event, new_status) -> None:
    """Set status and keep the legacy is_active/is_cancelled flags in sync
    (they are still read by old code paths until the Phase 6 cleanup)."""
    new_status = EventStatus(new_status)
    ev.status = new_status
    ev.is_active = new_status.value in VISIBLE_STATUSES
    ev.is_cancelled = new_status == EventStatus.cancelled


async def transition_status(session: AsyncSession, ev: Event, new_status, *, force: bool = False) -> bool:
    """Move an event to new_status if the table allows it.

    Raises IllegalTransition otherwise (unless force=True, reserved for the
    admin form which may correct mistakes). Moving into cancelled drops all
    pending reminders. Returns True when the status actually changed."""
    new_status = EventStatus(new_status)
    old = EventStatus(ev.status) if ev.status is not None else EventStatus.draft
    if not force and not can_transition(old, new_status):
        raise IllegalTransition(f"{old.value} -> {new_status.value}")
    changed = old != new_status
    apply_status(ev, new_status)
    ev.updated_at = datetime.now(timezone.utc)
    await session.commit()
    if changed and new_status == EventStatus.cancelled:
        from .reminders import cancel_event_reminders
        await cancel_event_reminders(session, ev.id)
    return changed


async def auto_archive(session: AsyncSession, now: datetime | None = None) -> int:
    """Archive finished events. Visible statuses go to archive 24h after
    ends_at (or starts_at when there is no end); results stay readable for
    30 days, then archive. draft/cancelled are never touched."""
    now = now or datetime.now(timezone.utc)
    end = func.coalesce(Event.ends_at, Event.starts_at)
    stmt = select(Event).where(
        Event.deleted_at.is_(None),
        or_(
            and_(Event.status.in_([EventStatus(s) for s in VISIBLE_STATUSES]),
                 end < now - ARCHIVE_AFTER),
            and_(Event.status == EventStatus.results, end < now - RESULTS_ARCHIVE_AFTER),
        ),
    )
    rows = list((await session.execute(stmt)).scalars())
    for ev in rows:
        apply_status(ev, EventStatus.archive)
        ev.updated_at = now
    if rows:
        await session.commit()
        logger.info("auto-archive: %d events archived", len(rows))
    return len(rows)

async def upsert_events(session: AsyncSession, events: list[EventIn], source: str = "google_sheets") -> tuple[int, int, list[uuid.UUID]]:
    """Insert new events / update existing by (source, external_id).

    Returns (created, updated, created_ids) — created_ids covers only rows
    inserted in this run, the feed for new-event subscriber notifications."""
    created = updated = 0
    created_ids: list[uuid.UUID] = []
    for ev in events:
        stmt = select(Event).where(Event.source == source, Event.external_id == ev.external_id)
        existing = (await session.execute(stmt)).scalar_one_or_none()
        if existing is None:
            row = Event(source=source, **ev.model_dump())
            row.status = EventStatus.announced if ev.is_active else EventStatus.draft
            session.add(row)
            await session.flush()
            created_ids.append(row.id)
            created += 1
        else:
            for field, value in ev.model_dump(exclude={"external_id"}).items():
                setattr(existing, field, value)
            # the feed only knows published/hidden: it may flip draft<->announced
            # but never overrides a life-cycle status set in the admin
            if existing.status in (EventStatus.draft, EventStatus.announced, None):
                existing.status = EventStatus.announced if ev.is_active else EventStatus.draft
            updated += 1
    await session.commit()
    return created, updated, created_ids


_AGE_RANGE_RE = re.compile(r"^\s*(\d{1,3})\s*[-–—]\s*(\d{1,3})\s*$")
# Upper bound for Python-side age post-filtering (age is a free-form 'N-M'
# string that SQL dialects can't portably split).
FILTER_CANDIDATE_CAP = 500


def parse_age_range(value: str | None) -> tuple[int, int] | None:
    """Parse an age string like '6-12' into (6, 12).

    Returns None for None or anything that is not a plain 'N-M' range —
    callers must treat None as "fits any age filter".
    """
    if not value:
        return None
    m = _AGE_RANGE_RE.match(value)
    if not m:
        return None
    lo, hi = int(m.group(1)), int(m.group(2))
    if lo > hi:
        lo, hi = hi, lo
    return lo, hi


def _age_matches(value: str | None, age_min: int | None, age_max: int | None) -> bool:
    """True when the event's age range overlaps [age_min, age_max].

    Events with no age or an unparsable age match every filter (treated as
    open-to-all rather than dropped).
    """
    rng = parse_age_range(value)
    if rng is None:
        return True
    lo, hi = rng
    if age_min is not None and hi < age_min:
        return False
    if age_max is not None and lo > age_max:
        return False
    return True


def _text_matches(ev: Event, needle: str | None) -> bool:
    """Case-insensitive substring match on category or title.

    Done in Python: SQLite's LIKE/lower() are ASCII-only, so Cyrillic
    queries would silently miss — Postgres ILIKE can't be emulated portably.
    """
    if not needle:
        return True
    hay = f"{ev.category or ''}\n{ev.title or ''}".lower()
    return needle.lower() in hay


def block_list(event_or_value) -> list[str]:
    """Blocks of an event as a list: the block column may be a csv composite
    ("parks,longevity") — a single legacy value is a one-element list."""
    raw = getattr(event_or_value, "block", event_or_value)
    if not raw:
        return []
    return [p.strip() for p in str(raw).split(",") if p.strip()]


def block_matches_clause(block: str):
    """WHERE clause matching events whose block csv CONTAINS `block` as a whole
    comma-separated element. Plain substring LIKE would false-match partial
    names, so the four shapes are exact / head / tail / middle."""
    return or_(
        Event.block == block,
        Event.block.like(f"{block},%"),
        Event.block.like(f"%,{block}"),
        Event.block.like(f"%,{block},%"),
    )


def _classification_clause(stmt, event_type: str | None, block: str | None):
    """Optional event_type / block narrowing shared by list/count."""
    if event_type:
        stmt = stmt.where(Event.event_type == event_type)
    if block:
        stmt = stmt.where(block_matches_clause(block))
    return stmt


async def list_events_filtered(
    session: AsyncSession,
    *,
    category: str | None = None,
    text: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    age_min: int | None = None,
    age_max: int | None = None,
    event_type: str | None = None,
    block: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> list[Event]:
    """Single filtering entry point used by the UI and /events.

    An event matches the [start, end] window when it overlaps it:
    starts_at <= end AND coalesce(ends_at, starts_at) >= start.
    `text` is a case-insensitive substring match on category OR title.
    `event_type` / `block` narrow to one branch of the bot (None = all).
    """
    stmt = select(Event).where(*visible_events_clause())
    if category:
        stmt = stmt.where(Event.category == category)
    stmt = _classification_clause(stmt, event_type, block)
    start = start or datetime.now(timezone.utc)
    stmt = stmt.where(func.coalesce(Event.ends_at, Event.starts_at) >= start)
    if end is not None:
        stmt = stmt.where(Event.starts_at <= end)
    stmt = stmt.order_by(Event.starts_at)

    if not text and age_min is None and age_max is None:
        stmt = stmt.limit(limit).offset(offset)
        return list((await session.execute(stmt)).scalars())

    rows = list((await session.execute(stmt.limit(FILTER_CANDIDATE_CAP))).scalars())
    matched = [
        e for e in rows
        if _age_matches(e.age, age_min, age_max) and _text_matches(e, text)
    ]
    return matched[offset : offset + limit]


async def count_events_filtered(
    session: AsyncSession,
    *,
    category: str | None = None,
    text: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    age_min: int | None = None,
    age_max: int | None = None,
    event_type: str | None = None,
    block: str | None = None,
) -> int:
    """Total match count for the same filter args as list_events_filtered.

    Used for the "page x/y" indicator; Python-side filtering is capped at
    FILTER_CANDIDATE_CAP so the reported total is a lower bound at worst.
    """
    stmt = select(Event).where(*visible_events_clause())
    if category:
        stmt = stmt.where(Event.category == category)
    stmt = _classification_clause(stmt, event_type, block)
    start = start or datetime.now(timezone.utc)
    stmt = stmt.where(func.coalesce(Event.ends_at, Event.starts_at) >= start)
    if end is not None:
        stmt = stmt.where(Event.starts_at <= end)

    if not text and age_min is None and age_max is None:
        cnt = select(func.count()).select_from(stmt.subquery())
        return int((await session.execute(cnt)).scalar_one())

    rows = list((await session.execute(stmt.limit(FILTER_CANDIDATE_CAP))).scalars())
    return sum(1 for e in rows
               if _age_matches(e.age, age_min, age_max) and _text_matches(e, text))


async def list_events(
    session: AsyncSession,
    category: str | None = None,
    after: datetime | None = None,
    limit: int = 20,
    offset: int = 0,
) -> list[Event]:
    return await list_events_filtered(
        session, category=category, start=after, limit=limit, offset=offset
    )


async def list_categories(
    session: AsyncSession, limit: int = 20,
    event_type: str | None = None, block: str | None = None,
) -> list[str]:
    """Distinct non-null categories of visible events, stable order.
    event_type/block narrow the pool (branch-scoped sport pickers)."""
    stmt = (
        select(Event.category)
        .where(*visible_events_clause(), Event.category.is_not(None))
    )
    stmt = _classification_clause(stmt, event_type, block)
    stmt = stmt.distinct().order_by(Event.category).limit(limit)
    return [c for c in (await session.execute(stmt)).scalars() if c]


async def list_block_locations(session: AsyncSession, block: str, limit: int = 30) -> list[str]:
    """Distinct non-null locations of visible events in one mass block —
    the park/ground pickers of the «Системное расписание» branch."""
    stmt = (
        select(Event.location)
        .where(*visible_events_clause(), block_matches_clause(block), Event.location.is_not(None))
        .distinct()
        .order_by(Event.location)
        .limit(limit)
    )
    return [c for c in (await session.execute(stmt)).scalars() if c]


async def list_location_events(session: AsyncSession, block: str, location: str) -> list[Event]:
    """All visible upcoming events of one block at one exact location —
    the schedule of a single park/ground."""
    stmt = (
        select(Event)
        .where(
            *visible_events_clause(),
            block_matches_clause(block),
            Event.location == location,
            func.coalesce(Event.ends_at, Event.starts_at) >= datetime.now(timezone.utc),
        )
        .order_by(Event.starts_at)
    )
    return list((await session.execute(stmt)).scalars())


async def get_event(session: AsyncSession, event_id: uuid.UUID | str) -> Event | None:
    try:
        uid = uuid.UUID(str(event_id))
    except (ValueError, AttributeError, TypeError):
        return None
    stmt = select(Event).where(Event.id == uid)
    return (await session.execute(stmt)).scalar_one_or_none()


def event_ref(event: Event) -> str:
    """Short stable public identifier shown to users (first 8 hex of UUID)."""
    return str(event.id).replace("-", "")[:USER_REF_LEN]


async def get_event_by_user_ref(session: AsyncSession, ref: str) -> Event | None:
    """Resolve a user-typed reference to an Event.

    Accepts: full UUID, full external_id, or a unique hex prefix of the UUID
    (>=4 chars, as shown by event_ref). Returns None when not found or when
    a prefix is ambiguous; never raises on garbage input.
    """
    ref = (ref or "").strip()
    if not ref:
        return None

    # Full UUID
    try:
        return await get_event(session, uuid.UUID(ref))
    except (ValueError, AttributeError):
        pass

    # Unique UUID hex prefix (this is what /events displays)
    if _HEX_PREFIX_RE.match(ref):
        stmt = select(Event).where(cast(Event.id, String).like(f"{ref.lower()}%")).limit(2)
        matches = list((await session.execute(stmt)).scalars())
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            logger.warning("ambiguous event ref %r: %d matches", ref, len(matches))
            return None

    # Fallback: exact external_id
    stmt = select(Event).where(Event.external_id == ref).limit(2)
    matches = list((await session.execute(stmt)).scalars())
    if len(matches) == 1:
        return matches[0]
    return None
