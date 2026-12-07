"""Admin UI tests: auth gate, login/logout, CRUD, toggle, import flag."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.config import settings
from app.models import Event, Setting


@pytest.fixture
def admin_creds():
    old = (settings.admin_username, settings.admin_password)
    settings.admin_username = "admin"
    settings.admin_password = "secret123"
    yield
    settings.admin_username, settings.admin_password = old


async def _login(client, username="admin", password="secret123"):
    return await client.post(
        "/admin/login",
        data={"username": username, "password": password},
        follow_redirects=False,
    )


FORM = {
    "title": "Тестовое событие",
    "category": "футбол",
    "location": "Стадион",
    "starts_at": "2030-06-15T18:30",
    "age_from": "6",
    "age_to": "12",
    "is_free": "on",
    "is_active": "on",
}


async def test_admin_closed_without_creds(client):
    settings.admin_username = ""
    settings.admin_password = ""
    r = await client.get("/admin", follow_redirects=False)
    assert r.status_code == 503
    r = await client.get("/admin/login", follow_redirects=False)
    assert r.status_code == 503


async def test_admin_requires_auth(client, admin_creds):
    r = await client.get("/admin", follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/admin/login"


async def test_login_logout(client, admin_creds):
    r = await _login(client, password="wrong")
    assert r.status_code == 303
    # still not authenticated
    r = await client.get("/admin", follow_redirects=False)
    assert r.status_code == 303

    r = await _login(client)
    assert r.status_code == 303
    r = await client.get("/admin")
    assert r.status_code == 200
    assert "События" in r.text

    r = await client.post("/admin/logout", follow_redirects=False)
    assert r.status_code == 303
    r = await client.get("/admin", follow_redirects=False)
    assert r.status_code == 303


async def test_create_event(client, session, admin_creds):
    await _login(client)
    r = await client.post("/admin/events/new", data=FORM, follow_redirects=False)
    assert r.status_code == 303
    ev = (await session.execute(select(Event).where(Event.source == "admin"))).scalar_one()
    assert ev.title == "Тестовое событие"
    assert ev.age == "6-12"
    assert ev.is_active and ev.is_free
    assert len(ev.external_id) == 32
    # Moscow time stored as UTC (sqlite returns naive; postgres returns aware)
    starts_utc = ev.starts_at if ev.starts_at.tzinfo else ev.starts_at.replace(tzinfo=timezone.utc)
    assert starts_utc.hour == 15 and starts_utc.minute == 30
    # appears on edit page with bot preview
    r = await client.get(f"/admin/events/{ev.id}/edit")
    assert r.status_code == 200
    assert "🎫 Тестовое событие" in r.text


async def test_create_validation(client, admin_creds):
    await _login(client)
    r = await client.post("/admin/events/new", data={**FORM, "title": ""})
    assert r.status_code == 422
    assert "Название обязательно" in r.text
    r = await client.post("/admin/events/new", data={**FORM, "starts_at": ""})
    assert r.status_code == 422


async def test_edit_event(client, session, seed_event, admin_creds):
    await _login(client)
    r = await client.post(
        f"/admin/events/{seed_event.id}/edit",
        data={**FORM, "title": "Новое название", "ends_at": "2030-06-15T20:00"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    await session.refresh(seed_event)
    assert seed_event.title == "Новое название"
    assert seed_event.ends_at is not None
    # is_free/is_active are on in FORM -> still True; source preserved
    assert seed_event.source == "google_sheets"


async def test_toggle_event(client, session, seed_event, admin_creds):
    await _login(client)
    assert seed_event.is_active
    r = await client.post(
        f"/admin/events/{seed_event.id}/toggle", follow_redirects=False
    )
    assert r.status_code == 303
    await session.refresh(seed_event)
    assert not seed_event.is_active
    await client.post(f"/admin/events/{seed_event.id}/toggle", follow_redirects=False)
    await session.refresh(seed_event)
    assert seed_event.is_active


async def test_delete_event(client, session, seed_event, admin_creds):
    await _login(client)
    r = await client.post(
        f"/admin/events/{seed_event.id}/delete", follow_redirects=False
    )
    assert r.status_code == 303
    assert (await session.execute(select(Event).where(Event.id == seed_event.id))).scalar_one_or_none() is None


async def test_list_search_and_filter(client, session, seed_event, admin_creds):
    await _login(client)
    r = await client.get("/admin")
    assert r.status_code == 200
    assert "Спортивный праздник" in r.text
    r = await client.get("/admin", params={"q": "праздник"})
    assert "Спортивный праздник" in r.text
    r = await client.get("/admin", params={"q": "не-найдётся"})
    assert "Спортивный праздник" not in r.text
    r = await client.get("/admin", params={"category": "спорт"})
    assert "Спортивный праздник" in r.text
    r = await client.get("/admin", params={"category": "шахматы"})
    assert "Спортивный праздник" not in r.text


async def test_import_flag_toggle(client, session, admin_creds):
    from app.services.settings import is_import_enabled

    await _login(client)
    r = await client.get("/admin/import")
    assert r.status_code == 200
    assert await is_import_enabled(session)

    r = await client.post("/admin/import/toggle", follow_redirects=False)
    assert r.status_code == 303
    session.expire_all()
    assert not await is_import_enabled(session)
    row = (await session.execute(select(Setting).where(Setting.key == "import_enabled"))).scalar_one()
    assert row.value == "0"

    await client.post("/admin/import/toggle", follow_redirects=False)
    session.expire_all()
    assert await is_import_enabled(session)


async def test_admin_404s(client, admin_creds):
    await _login(client)
    r = await client.get(f"/admin/events/{uuid.uuid4()}/edit")
    assert r.status_code == 404
    r = await client.get("/admin/events/not-a-uuid/edit")
    assert r.status_code == 404


async def test_category_normalized(client, session, admin_creds):

    await _login(client)

    r = await client.post("/admin/events/new", data={**FORM, "category": "ФУТБОЛ"}, follow_redirects=False)

    assert r.status_code == 303

    ev = (await session.execute(select(Event).where(Event.source == "admin"))).scalar_one()

    assert ev.category == "футбол"

    r = await client.post("/admin/events/new", data={**FORM, "category": "ГТО"}, follow_redirects=False)

    assert r.status_code == 303





async def test_category_new_sport_allowed(client, session, admin_creds):

    await _login(client)

    r = await client.post("/admin/events/new", data={**FORM, "category": "Пиклбол"}, follow_redirects=False)

    assert r.status_code == 303

    # form page contains the datalist with canonical suggestions

    r = await client.get("/admin/events/new")

    assert "sport-list" in r.text

    assert 'value="футбол"' in r.text





async def test_url_validation(client, session, admin_creds):

    await _login(client)

    r = await client.post("/admin/events/new", data={**FORM, "url": "не-ссылка"})

    assert r.status_code == 422

    assert "https://" in r.text

    r = await client.post("/admin/events/new", data={**FORM, "url": "https://ok.ru/x", "registration": "https://reg.ru"}, follow_redirects=False)

    assert r.status_code == 303





async def test_contact_validation(client, admin_creds):

    await _login(client)

    r = await client.post("/admin/events/new", data={**FORM, "contact": "просто текст"})

    assert r.status_code == 422

    r = await client.post("/admin/events/new", data={**FORM, "contact": "+7 987 928-94-25"}, follow_redirects=False)

    assert r.status_code == 303


async def test_list_view_filters(client, session, admin_creds):
    await _login(client)
    await client.post("/admin/events/new", data={**FORM, "title": "Видимое"}, follow_redirects=False)
    await client.post("/admin/events/new", data={**FORM, "title": "Скрытое"}, follow_redirects=False)
    # hide the second one
    evs = (await session.execute(select(Event))).scalars().all()
    hidden = [e for e in evs if e.title == "Скрытое"][0]
    hidden.is_active = False
    await session.commit()

    r = await client.get("/admin")
    assert "Видимое" in r.text and "Скрытое" in r.text  # общий список
    assert "всего" in r.text
    r = await client.get("/admin?view=active")
    assert "Видимое" in r.text and "Скрытое" not in r.text
    r = await client.get("/admin?view=hidden")
    assert "Скрытое" in r.text and "Видимое" not in r.text
    r = await client.get("/admin?view=upcoming")
    assert r.status_code == 200
