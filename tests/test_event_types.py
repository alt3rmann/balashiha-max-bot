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


# ---------------- 2.2 admin form ----------------

@pytest.fixture
def admin_creds():
    old = (settings.admin_username, settings.admin_password)
    settings.admin_username = "admin"
    settings.admin_password = "secret123"
    yield
    settings.admin_username, settings.admin_password = old


async def _login(client):
    return await client.post(
        "/admin/login", data={"username": "admin", "password": "secret123"},
        follow_redirects=False,
    )


FORM = {
    "title": "Типовое событие",
    "category": "футбол",
    "starts_at": "2030-06-15T18:30",
    "status": "announced",
}


async def test_form_renders_type_block_format_fields(client, admin_creds):
    await _login(client)
    r = await client.get("/admin/events/new")
    assert r.status_code == 200
    for name in ('name="event_type"', 'name="block"', 'name="format"'):
        assert name in r.text
    assert "Соревнование" in r.text and "Массовое мероприятие" in r.text
    assert "Активное долголетие" in r.text
    for fmt in ("личный", "командный", "смешанный"):
        assert f'value="{fmt}"' in r.text


async def test_create_mass_requires_block(client, session, admin_creds):
    await _login(client)
    r = await client.post("/admin/events/new", data={**FORM, "event_type": "mass", "block": ""})
    assert r.status_code == 422
    assert "блок" in r.text.lower()
    assert (await session.execute(select(Event))).scalars().first() is None


async def test_create_mass_with_block_and_format(client, session, admin_creds):
    await _login(client)
    r = await client.post("/admin/events/new", data={
        **FORM, "event_type": "mass", "block": "longevity", "format": " личный ",
    }, follow_redirects=False)
    assert r.status_code == 303
    ev = (await session.execute(select(Event))).scalar_one()
    assert (ev.event_type, ev.block, ev.format) == ("mass", "longevity", "личный")
    r = await client.get(f"/admin/events/{ev.id}/edit")
    assert 'value="longevity" selected' in r.text


async def test_competition_ignores_block(client, session, admin_creds):
    await _login(client)
    r = await client.post("/admin/events/new", data={
        **FORM, "event_type": "competition", "block": "parks", "format": "командный",
    }, follow_redirects=False)
    assert r.status_code == 303
    ev = (await session.execute(select(Event))).scalar_one()
    assert (ev.event_type, ev.block, ev.format) == ("competition", None, "командный")


async def test_unknown_type_or_block_rejected(client, session, admin_creds):
    await _login(client)
    r = await client.post("/admin/events/new", data={**FORM, "event_type": "party"})
    assert r.status_code == 422
    r = await client.post("/admin/events/new", data={**FORM, "event_type": "mass", "block": "moon"})
    assert r.status_code == 422
    assert (await session.execute(select(Event))).scalars().first() is None


async def test_edit_switch_mass_to_competition_clears_block(client, session, admin_creds):
    ev = _ev("sw", event_type="mass", block="parks")
    session.add(ev)
    await session.commit()
    await _login(client)
    r = await client.post(f"/admin/events/{ev.id}/edit", data={
        **FORM, "event_type": "competition", "block": "parks",
    }, follow_redirects=False)
    assert r.status_code == 303
    await session.refresh(ev)
    assert (ev.event_type, ev.block) == ("competition", None)


async def test_edit_without_type_fields_keeps_classification(client, session, admin_creds):
    """An old cached form without the new selects must not reclassify."""
    ev = _ev("old", event_type="mass", block="ice", format="личный")
    session.add(ev)
    await session.commit()
    await _login(client)
    r = await client.post(f"/admin/events/{ev.id}/edit", data=FORM, follow_redirects=False)
    assert r.status_code == 303
    await session.refresh(ev)
    assert (ev.event_type, ev.block, ev.format) == ("mass", "ice", "личный")


# ---------------- 2.3 query filters ----------------

async def _seed_mixed(session):
    session.add_all([
        _ev("c1"),
        _ev("c2", days=3),
        _ev("m-parks", event_type="mass", block="parks"),
        _ev("m-ice", event_type="mass", block="ice"),
        _ev("m-none", event_type="mass"),
    ])
    await session.commit()


async def test_filter_by_event_type(session):
    from app.services import count_events_filtered, list_events_filtered

    await _seed_mixed(session)
    comp = await list_events_filtered(session, event_type="competition")
    assert {e.external_id for e in comp} == {"c1", "c2"}
    assert await count_events_filtered(session, event_type="competition") == 2
    mass = await list_events_filtered(session, event_type="mass")
    assert {e.external_id for e in mass} == {"m-parks", "m-ice", "m-none"}
    assert await count_events_filtered(session, event_type="mass") == 3


async def test_filter_by_block(session):
    from app.services import count_events_filtered, list_events_filtered

    await _seed_mixed(session)
    got = await list_events_filtered(session, event_type="mass", block="ice")
    assert [e.external_id for e in got] == ["m-ice"]
    assert await count_events_filtered(session, block="parks") == 1
    # block filter also works with the python-side (text/age) path
    got = await list_events_filtered(session, block="parks", text="T-m")
    assert [e.external_id for e in got] == ["m-parks"]
    assert await count_events_filtered(session, block="parks", text="T-m") == 1


async def test_no_type_filter_unchanged(session):
    from app.services import count_events_filtered, list_events_filtered

    await _seed_mixed(session)
    assert len(await list_events_filtered(session)) == 5
    assert await count_events_filtered(session) == 5
