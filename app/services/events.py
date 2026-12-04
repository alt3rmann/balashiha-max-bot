import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Event
from ..schemas import EventIn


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


async def get_event(session: AsyncSession, event_id: uuid.UUID | str) -> Event | None:
    stmt = select(Event).where(Event.id == uuid.UUID(str(event_id)))
    return (await session.execute(stmt)).scalar_one_or_none()
