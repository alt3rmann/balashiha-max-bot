"""Phase 1: event life-cycle statuses (model, init_db backfill, visibility,
transitions, auto-archive)."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models import Event, EventStatus


def _ev(ext: str, status: EventStatus | None = None, *, days: float = 2, **kw) -> Event:
    fields = dict(
        source="admin", external_id=ext, title=f"T-{ext}",
        starts_at=datetime.now(timezone.utc) + timedelta(days=days),
    )
    fields.update(kw)
    if status is not None:
        fields["status"] = status
    return Event(**fields)


# ---------------- 1.1 model + init_db ----------------

async def test_event_has_status_default_announced(session):
    ev = _ev("x1")
    session.add(ev)
    await session.commit()
    assert ev.status == EventStatus.announced


async def test_status_enum_values():
    assert [s.value for s in EventStatus] == [
        "draft", "announced", "registration", "ongoing", "results", "archive", "cancelled",
    ]


LEGACY_DDL = """
CREATE TABLE events (
    id VARCHAR(36) PRIMARY KEY,
    source VARCHAR(50), external_id VARCHAR(255), title VARCHAR(500),
    starts_at DATETIME, is_active BOOLEAN, is_cancelled BOOLEAN NOT NULL DEFAULT 0,
    deleted_at DATETIME, updated_at DATETIME
)
"""


async def test_init_db_backfills_status_and_is_idempotent(tmp_path):
    from app.db import init_db

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'legacy.db'}")
    async with engine.begin() as conn:
        await conn.execute(text(LEGACY_DDL))
        for i, (active, cancelled) in enumerate([(1, 0), (0, 0), (0, 1), (1, 1)]):
            await conn.execute(text(
                "INSERT INTO events (id, source, external_id, title, starts_at, is_active, is_cancelled)"
                f" VALUES ('id-{i}', 'admin', 'e{i}', 't', '2030-01-01 10:00:00', {active}, {cancelled})"
            ))
    await init_db(engine)
    await init_db(engine)  # second run must be a no-op, not an error
    async with engine.connect() as conn:
        rows = dict((await conn.execute(text("SELECT external_id, status FROM events"))).all())
        idx = (await conn.execute(text(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='ix_events_status'"
        ))).all()
    assert rows == {"e0": "announced", "e1": "draft", "e2": "cancelled", "e3": "cancelled"}
    assert idx
    await engine.dispose()


async def test_init_db_backfill_does_not_override_existing_status(tmp_path):
    from app.db import init_db

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'new.db'}")
    await init_db(engine)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as s:
        s.add(_ev("keep", EventStatus.results, is_active=False))
        await s.commit()
    await init_db(engine)
    async with maker() as s:
        ev = (await s.execute(select(Event))).scalar_one()
        assert ev.status == EventStatus.results
    await engine.dispose()
