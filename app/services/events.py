import logging
import re
import uuid
from datetime import datetime, timezone

from sqlalchemy import String, cast, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Event
from ..schemas import EventIn

logger = logging.getLogger(__name__)

_HEX_PREFIX_RE = re.compile(r"^[0-9a-fA-F]{4,32}$")
# Length of the public "ref" shown to users in /events output.
USER_REF_LEN = 8


async def upsert_events(session: AsyncSession, events: list[EventIn], source: str = "google_sheets") -> tuple[int, int]:
    """Insert new events / update existing by (source, external_id). Returns (created, updated)."""
    created = updated = 0
    for ev in events:
        stmt = select(Event).where(Event.source == source, Event.external_id == ev.external_id)
        existing = (await session.execute(stmt)).scalar_one_or_none()
        if existing is None:
            session.add(Event(source=source, **ev.model_dump()))
            created += 1
        else:
            for field, value in ev.model_dump(exclude={"external_id"}).items():
                setattr(existing, field, value)
            updated += 1
    await session.commit()
    return created, updated


async def list_events(
    session: AsyncSession,
    category: str | None = None,
    after: datetime | None = None,
    limit: int = 20,
    offset: int = 0,
) -> list[Event]:
    stmt = select(Event).where(Event.is_active.is_(True))
    if category:
        stmt = stmt.where(Event.category == category)
    stmt = stmt.where(Event.starts_at >= (after or datetime.now(timezone.utc)))
    stmt = stmt.order_by(Event.starts_at).limit(limit).offset(offset)
    return list((await session.execute(stmt)).scalars())


async def list_categories(session: AsyncSession, limit: int = 20) -> list[str]:
    """Distinct non-null categories of active future-ish events, stable order."""
    stmt = (
        select(Event.category)
        .where(Event.is_active.is_(True), Event.category.is_not(None))
        .distinct()
        .order_by(Event.category)
        .limit(limit)
    )
    return [c for c in (await session.execute(stmt)).scalars() if c]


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
