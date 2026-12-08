from datetime import datetime, timedelta, timezone

import pytest

from app import services
from app.schemas import EventIn


@pytest.mark.asyncio
async def test_upsert_idempotent(session, event_payload):
    ev = EventIn(**event_payload)
    created, updated, ids = await services.upsert_events(session, [ev])
    assert (created, updated) == (1, 0)
    assert len(ids) == 1
    created, updated, ids = await services.upsert_events(session, [ev])
    assert (created, updated) == (0, 1)
    assert ids == []


@pytest.mark.asyncio
async def test_list_events_filters(session, event_payload):
    from sqlalchemy import select
    from app.models import Event

    await services.upsert_events(session, [EventIn(**event_payload)])
    # re-activate in case starts_at parsing made it past; event is future so fine
    events = await services.list_events(session, category="спорт")
    assert len(events) == 1
    assert await services.list_events(session, category="музыка") == []


@pytest.mark.asyncio
async def test_user_favorites_flow(session, seed_event):
    user = await services.get_or_create_user(session, max_user_id=42, username="u42")
    same = await services.get_or_create_user(session, max_user_id=42)
    assert same.id == user.id

    assert await services.add_favorite(session, user, seed_event.id) is True
    assert await services.add_favorite(session, user, seed_event.id) is False
    favs = await services.list_favorites(session, user)
    assert [e.id for e in favs] == [seed_event.id]
    assert await services.remove_favorite(session, user, seed_event.id) is True
    assert await services.list_favorites(session, user) == []


@pytest.mark.asyncio
async def test_subscriptions(session):
    user = await services.get_or_create_user(session, max_user_id=7)
    sub = await services.add_subscription(session, user, "спорт")
    dup = await services.add_subscription(session, user, "спорт")
    assert dup.id == sub.id
    subs = await services.list_subscriptions(session, user)
    assert len(subs) == 1
    assert await services.remove_subscription(session, user, sub.id) is True


@pytest.mark.asyncio
async def test_reminders(session, seed_event):
    user = await services.get_or_create_user(session, max_user_id=9)
    fire_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    r = await services.schedule_reminder(session, user, seed_event.id, fire_at)
    assert r is not None
    dup = await services.schedule_reminder(session, user, seed_event.id, fire_at)
    assert dup.id == r.id
    due = await services.due_reminders(session)
    assert len(due) == 1
    await services.mark_sent(session, due[0])
    assert await services.due_reminders(session) == []


@pytest.mark.asyncio
async def test_error_report(session, seed_event):
    user = await services.get_or_create_user(session, max_user_id=11)
    report = await services.add_error_report(session, user, "Неверная дата", event_id=seed_event.id)
    assert report.id is not None
    assert report.event_id == seed_event.id
