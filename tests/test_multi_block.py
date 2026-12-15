"""Multi-block events (Анна 2026-12): one mass event may belong to several
blocks at once, stored as a csv composite in events.block."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.models import Event
from app.services.events import block_list


def _ev(ext: str, *, days: float = 2, **kw) -> Event:
    fields = dict(
        source="admin", external_id=ext, title=f"T-{ext}",
        starts_at=datetime.now(timezone.utc) + timedelta(days=days),
    )
    fields.update(kw)
    return Event(**fields)


# ---------------- block_list helper ----------------

def test_block_list_splits_csv():
    assert block_list(_ev("x", block="parks,longevity")) == ["parks", "longevity"]
    assert block_list(_ev("x", block="ice")) == ["ice"]
    assert block_list(_ev("x", block=None)) == []
    assert block_list(_ev("x")) == []
    # accepts a raw string too
    assert block_list("a,b") == ["a", "b"]
    assert block_list("") == []
    assert block_list(None) == []


# ---------------- SQL matching ----------------

async def _seed_blocks(session):
    session.add_all([
        _ev("both", event_type="mass", block="parks,longevity"),
        _ev("parks-only", event_type="mass", block="parks"),
        _ev("ice-one", event_type="mass", block="ice"),
    ])
    await session.commit()


async def test_composite_matches_every_branch(session):
    from app.services import count_events_filtered, list_events_filtered

    await _seed_blocks(session)
    parks = await list_events_filtered(session, event_type="mass", block="parks")
    assert {e.external_id for e in parks} == {"both", "parks-only"}
    long = await list_events_filtered(session, event_type="mass", block="longevity")
    assert [e.external_id for e in long] == ["both"]
    assert await count_events_filtered(session, block="parks") == 2
    assert await count_events_filtered(session, block="longevity") == 1


async def test_block_match_exact_element_no_substring_hits(session):
    """'ice' must not catch lookalike substrings: an event whose csv element
    merely contains 'ice' (there is no such block in the vocabulary, but the
    clause must not rely on that) or a prefix like 'mass' inside 'mass_events'
    never matches."""
    from app.services import list_events_filtered

    session.add_all([
        _ev("mass-ev", event_type="mass", block="mass_events"),
        _ev("ice-ev", event_type="mass", block="ice"),
        _ev("combo", event_type="mass", block="gto,ice,parks"),
    ])
    await session.commit()
    # 'mass' is not a block, but if somebody filters by it the csv element
    # 'mass_events' must NOT match as a substring
    assert await list_events_filtered(session, block="mass") == []
    # ice matches exact element in single AND composite values
    got = {e.external_id for e in await list_events_filtered(session, block="ice")}
    assert got == {"ice-ev", "combo"}
    # boundaries: head, tail, middle elements
    head = await list_events_filtered(session, block="gto")
    assert [e.external_id for e in head] == ["combo"]
    mid = await list_events_filtered(session, block="parks")
    assert [e.external_id for e in mid] == ["combo"]


async def test_composite_in_location_queries(session):
    from app.services import list_block_locations, list_location_events

    session.add_all([
        _ev("both", event_type="mass", block="parks,longevity", location="Парк Победы"),
        _ev("long-only", event_type="mass", block="longevity", location="Центр долголетия"),
    ])
    await session.commit()
    # composite event feeds the parks picker even though parks is its FIRST element…
    assert "Парк Победы" in await list_block_locations(session, "parks")
    # …and the longevity picker (non-first element of the csv)
    locs = await list_block_locations(session, "longevity")
    assert set(locs) == {"Парк Победы", "Центр долголетия"}
    evs = await list_location_events(session, "parks", "Парк Победы")
    assert [e.external_id for e in evs] == ["both"]
    evs = await list_location_events(session, "longevity", "Парк Победы")
    assert [e.external_id for e in evs] == ["both"]


async def test_composite_in_category_picker(session):
    from app.services import list_categories

    session.add_all([
        _ev("both", event_type="mass", block="parks,longevity", category="скандинавская ходьба"),
        _ev("parks-only", event_type="mass", block="parks", category="зарядка"),
    ])
    await session.commit()
    # the longevity sport picker sees the composite event's category
    cats = await list_categories(session, event_type="mass", block="longevity")
    assert cats == ["скандинавская ходьба"]
    cats = await list_categories(session, event_type="mass", block="parks")
    assert set(cats) == {"скандинавская ходьба", "зарядка"}


# ---------------- init_db widening ----------------

async def test_init_db_multi_block_column_is_idempotent(tmp_path):
    from app.db import init_db

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'w.db'}")
    await init_db(engine)
    await init_db(engine)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as s:
        s.add(_ev("combo", event_type="mass", block="parks,longevity,mass_events"))
        await s.commit()
        got = (await s.execute(select(Event).where(Event.external_id == "combo"))).scalar_one()
        assert got.block == "parks,longevity,mass_events"
    await engine.dispose()


# ---------------- admin form ----------------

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



def _multi(data_pairs):
    """application/x-www-form-urlencoded body with repeated fields — httpx
    AsyncClient refuses list-of-tuples data (sync encoder)."""
    from urllib.parse import urlencode
    return {"content": urlencode(data_pairs), "headers": {"content-type": "application/x-www-form-urlencoded"}}

FORM = {
    "title": "Мультиблочное событие",
    "category": "ходьба",
    "starts_at": "2030-06-15T18:30",
    "status": "announced",
}


async def test_form_renders_block_checkboxes(client, admin_creds):
    await _login(client)
    r = await client.get("/admin/events/new")
    assert r.status_code == 200
    # checkboxes, not a select: several picks must be possible
    assert '<select id="f-block"' not in r.text
    assert r.text.count('type="checkbox" name="block"') == 6


async def test_create_mass_multi_block_stores_csv(client, session, admin_creds):
    await _login(client)
    # httpx accepts a list of tuples for repeated fields
    data = [(k, v) for k, v in FORM.items()]
    data += [("event_type", "mass"), ("block", "parks"), ("block", "longevity")]
    r = await client.post("/admin/events/new", follow_redirects=False, **_multi(data))
    assert r.status_code == 303
    ev = (await session.execute(select(Event))).scalar_one()
    assert ev.block == "parks,longevity"
    # edit form re-checks both picks
    r = await client.get(f"/admin/events/{ev.id}/edit")
    assert 'value="parks" checked' in r.text
    assert 'value="longevity" checked' in r.text
    assert 'value="ice" checked' not in r.text


async def test_create_mass_still_requires_a_block(client, session, admin_creds):
    await _login(client)
    r = await client.post("/admin/events/new", data={**FORM, "event_type": "mass"})
    assert r.status_code == 422
    assert "блок" in r.text.lower()
    assert (await session.execute(select(Event))).scalars().first() is None


async def test_unknown_block_in_multi_rejected(client, session, admin_creds):
    await _login(client)
    data = [(k, v) for k, v in FORM.items()]
    data += [("event_type", "mass"), ("block", "parks"), ("block", "moon")]
    r = await client.post("/admin/events/new", **_multi(data))
    assert r.status_code == 422
    assert (await session.execute(select(Event))).scalars().first() is None


async def test_block_csv_canonical_order_and_dedup(client, session, admin_creds):
    """Picks are stored in EVENT_BLOCKS order regardless of click order."""
    await _login(client)
    data = [(k, v) for k, v in FORM.items()]
    data += [("event_type", "mass"), ("block", "longevity"), ("block", "parks"), ("block", "parks")]
    r = await client.post("/admin/events/new", follow_redirects=False, **_multi(data))
    assert r.status_code == 303
    ev = (await session.execute(select(Event))).scalar_one()
    assert ev.block == "parks,longevity"


async def test_edit_can_add_second_block(client, session, admin_creds):
    ev = _ev("grow", event_type="mass", block="parks")
    session.add(ev)
    await session.commit()
    await _login(client)
    data = [(k, v) for k, v in FORM.items()]
    data += [("event_type", "mass"), ("block", "parks"), ("block", "longevity")]
    r = await client.post(f"/admin/events/{ev.id}/edit", follow_redirects=False, **_multi(data))
    assert r.status_code == 303
    await session.refresh(ev)
    assert ev.block == "parks,longevity"


# ---------------- notification dedup ----------------

async def test_category_notification_not_duplicated_for_multi_block(session):
    """The event is one row: notification_log dedups on (event,user,kind), so
    a subscriber of its category gets exactly one copy even though the event
    shows in several blocks."""
    from app.models import NotificationLog, User
    from app.services.broadcast import event_audience
    from app.services.users import get_or_create_user

    ev = _ev("both", event_type="mass", block="parks,longevity", category="зарядка")
    session.add(ev)
    user = await get_or_create_user(session, 777)
    from app.services.subscriptions import add_subscription
    await add_subscription(session, user, "зарядка")
    await session.commit()
    audience = await event_audience(session, ev)
    ids = [u.id for u in audience]
    assert ids.count(user.id) == 1
