"""Phase 2: event_type / block / format fields (model, init_db, admin form,
query filters)."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.models import EVENT_BLOCKS, EVENT_TYPES, Event


def _ev(ext: str, *, days: float = 2, **kw) -> Event:
    fields = dict(
        source="admin", external_id=ext, title=f"T-{ext}",
        starts_at=datetime.now(timezone.utc) + timedelta(days=days),
    )
    fields.update(kw)
    return Event(**fields)


# ---------------- 2.1 model + init_db ----------------

def test_type_and_block_vocabulary():
    assert list(EVENT_TYPES) == ["competition", "mass"]
    assert list(EVENT_BLOCKS) == ["parks", "grounds", "ice", "longevity", "mass_events", "gto"]


async def test_new_event_defaults_to_competition(session):
    ev = _ev("d1")
    session.add(ev)
    await session.commit()
    assert ev.event_type == "competition"
    assert ev.block is None
    assert ev.format is None


async def test_event_stores_mass_block_and_format(session):
    ev = _ev("d2", event_type="mass", block="parks", format="командный")
    session.add(ev)
    await session.commit()
    got = (await session.execute(select(Event).where(Event.external_id == "d2"))).scalar_one()
    assert (got.event_type, got.block, got.format) == ("mass", "parks", "командный")


LEGACY_DDL = """
CREATE TABLE events (
    id VARCHAR(36) PRIMARY KEY,
    source VARCHAR(50), external_id VARCHAR(255), title VARCHAR(500),
    starts_at DATETIME, is_active BOOLEAN, is_cancelled BOOLEAN NOT NULL DEFAULT 0,
    deleted_at DATETIME, updated_at DATETIME
)
"""


async def test_init_db_backfills_existing_as_mass_and_is_idempotent(tmp_path):
    from app.db import init_db

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'legacy.db'}")
    async with engine.begin() as conn:
        await conn.execute(text(LEGACY_DDL))
        await conn.execute(text(
            "INSERT INTO events (id, source, external_id, title, starts_at, is_active)"
            " VALUES ('id-0', 'admin', 'e0', 't', '2030-01-01 10:00:00', 1)"
        ))
    await init_db(engine)
    await init_db(engine)  # second run must be a no-op
    async with engine.connect() as conn:
        row = (await conn.execute(text(
            "SELECT event_type, block, format FROM events WHERE external_id='e0'"
        ))).one()
        idx = {r[0] for r in (await conn.execute(text(
            "SELECT name FROM sqlite_master WHERE type='index'"
        ))).all()}
    # existing rows: mass with no block, the admin reclassifies them
    assert tuple(row) == ("mass", None, None)
    assert {"ix_events_event_type", "ix_events_block"} <= idx
    await engine.dispose()


async def test_init_db_does_not_touch_classified_rows(tmp_path):
    from app.db import init_db

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'new.db'}")
    await init_db(engine)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as s:
        s.add(_ev("comp"))
        s.add(_ev("ice", event_type="mass", block="ice"))
        await s.commit()
    await init_db(engine)
    async with maker() as s:
        rows = {e.external_id: (e.event_type, e.block) for e in (await s.execute(select(Event))).scalars()}
    assert rows == {"comp": ("competition", None), "ice": ("mass", "ice")}
    await engine.dispose()


