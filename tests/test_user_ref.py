import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import services
from app.bot import ui
from app.bot.handler import _handle_command
from app.models import Event
from app.schemas import EventIn


def _payload(external_id: str, title: str = "Событие") -> dict:
    return {
        "external_id": external_id,
        "title": title,
        "starts_at": (datetime.now(timezone.utc) + timedelta(days=3)).isoformat(),
    }


async def _user(session):
    return await services.get_or_create_user(session, max_user_id=555)


# --- resolver ---

@pytest.mark.asyncio
async def test_resolver_by_full_uuid(session, seed_event):
    found = await services.get_event_by_user_ref(session, str(seed_event.id))
    assert found is not None and found.id == seed_event.id


@pytest.mark.asyncio
async def test_resolver_by_short_ref(session, seed_event):
    ref = services.event_ref(seed_event)
    assert len(ref) == 8
    found = await services.get_event_by_user_ref(session, ref)
    assert found is not None and found.id == seed_event.id


@pytest.mark.asyncio
async def test_resolver_by_external_id(session, seed_event):
    found = await services.get_event_by_user_ref(session, seed_event.external_id)
    assert found is not None and found.id == seed_event.id


@pytest.mark.asyncio
async def test_resolver_rejects_garbage(session, seed_event):
    for bad in ("", "not-a-ref", "zzzz", str(uuid.uuid4())):
        assert await services.get_event_by_user_ref(session, bad) is None


@pytest.mark.asyncio
async def test_resolver_ambiguous_prefix(session, event_payload):
    """Two events sharing a UUID hex prefix must not resolve silently."""
    shared = "deadbeef"
    e1 = Event(id=uuid.UUID(f"{shared}-1111-4000-8000-000000000001"),
               title="A", starts_at=datetime.now(timezone.utc) + timedelta(days=1),
               source="t", external_id="a1")
    e2 = Event(id=uuid.UUID(f"{shared}-2222-4000-8000-000000000002"),
               title="B", starts_at=datetime.now(timezone.utc) + timedelta(days=1),
               source="t", external_id="a2")
    session.add_all([e1, e2])
    await session.commit()
    assert await services.get_event_by_user_ref(session, shared) is None


# --- handler ---

@pytest.mark.asyncio
async def test_events_list_shows_card_not_full_uuid(session, seed_event):
    text, _ = ui.events_list_view([seed_event], 0, has_more=False)
    assert seed_event.title in text
    assert str(seed_event.id) not in text


@pytest.mark.asyncio
async def test_help_is_human_friendly():
    assert "/report" in ui.HELP_TEXT
    assert "Соревнования" in ui.HELP_TEXT


@pytest.mark.asyncio
async def test_fav_by_ref(session, seed_event):
    user = await _user(session)
    ref = services.event_ref(seed_event)
    reply, _ = await _handle_command(session, f"/fav {ref}", user)
    assert reply.startswith("Отслеживаю")
    favs = await services.list_favorites(session, user)
    assert [e.id for e in favs] == [seed_event.id]


@pytest.mark.asyncio
async def test_fav_bad_ref_does_not_raise(session, seed_event):
    user = await _user(session)
    reply, _ = await _handle_command(session, "/fav garbage!!", user)
    assert reply == "Событие не найдено."


@pytest.mark.asyncio
async def test_remind_by_ref(session, seed_event):
    user = await _user(session)
    ref = services.event_ref(seed_event)
    reply, _ = await _handle_command(session, f"/remind {ref}", user)
    assert seed_event.title in reply or "Отслеживаю" in reply
    from app.models import Reminder
    rows = (await session.execute(select(Reminder))).scalars().all()
    assert len(rows) >= 1 and all(r.event_id == seed_event.id for r in rows)


@pytest.mark.asyncio
async def test_remind_bad_ref_does_not_raise(session, seed_event):
    user = await _user(session)
    reply, _ = await _handle_command(session, "/remind 0000", user)
    assert reply == "Событие не найдено."
