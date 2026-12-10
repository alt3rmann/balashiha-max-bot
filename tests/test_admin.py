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
    """Delete is a soft trash move now, not a hard delete."""
    await _login(client)
    r = await client.post(
        f"/admin/events/{seed_event.id}/delete", follow_redirects=False
    )
    assert r.status_code == 303
    await session.refresh(seed_event)
    assert seed_event.deleted_at is not None
    assert seed_event.is_active is False
    # restore brings it back (still hidden)
    r = await client.post(
        f"/admin/events/{seed_event.id}/restore-trash", follow_redirects=False
    )
    assert r.status_code == 303
    await session.refresh(seed_event)
    assert seed_event.deleted_at is None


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


async def test_import_endpoints_gone(client, session, admin_creds):
    """Google Sheets import is retired: the admin page and toggle are 404,
    and auto-import is off by default."""
    from app.services.settings import is_import_enabled

    await _login(client)
    r = await client.get("/admin/import")
    assert r.status_code == 404
    r = await client.post("/admin/import/toggle", follow_redirects=False)
    assert r.status_code == 404
    assert not await is_import_enabled(session)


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
    # visibility is driven by the life-cycle status now, not is_active
    from app.models import EventStatus
    hidden.status = EventStatus.draft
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


async def test_settings_page_and_save(client, admin_creds, session):
    await _login(client)
    r = await client.get("/admin/settings")
    assert r.status_code == 200 and "24" in r.text
    r = await client.post("/admin/settings", data={"reminder_leads": "24, 6"}, follow_redirects=False)
    assert r.status_code == 303
    from app.services.settings import get_reminder_leads
    assert await get_reminder_leads(session) == [24, 6]
    r = await client.post("/admin/settings", data={"reminder_leads": "abc"})
    assert r.status_code == 422


async def test_users_pages(client, admin_creds, session):
    await _login(client)
    r = await client.post("/admin/events/new", data={**FORM, "title": "Отслеживаемое"}, follow_redirects=False)
    assert r.status_code == 303
    # create a user who tracks it
    from app.models import User
    from app.services import get_or_create_user, track_event
    user = await get_or_create_user(session, max_user_id=777, username="testu", first_name="Тест")
    ev = (await session.execute(select(Event).where(Event.title == "Отслеживаемое"))).scalar_one()
    await track_event(session, user, ev)

    r = await client.get("/admin/users")
    assert r.status_code == 200 and "testu" in r.text
    r = await client.get(f"/admin/users/{user.id}")
    assert r.status_code == 200 and "Отслеживаемое" in r.text
    # event edit shows the watcher
    r = await client.get(f"/admin/events/{ev.id}/edit")
    assert r.status_code == 200 and "testu" in r.text and "Отслеживают" in r.text


async def test_cancel_event_broadcast(client, admin_creds, session, monkeypatch):
    await _login(client)
    await client.post("/admin/events/new", data={**FORM, "title": "Отменяемое"}, follow_redirects=False)
    ev = (await session.execute(select(Event).where(Event.title == "Отменяемое"))).scalar_one()
    from app.services import get_or_create_user, track_event, add_subscription
    user = await get_or_create_user(session, max_user_id=888)
    await track_event(session, user, ev)
    user2 = await get_or_create_user(session, max_user_id=889)
    await add_subscription(session, user2, None)  # подписан на всё

    sent_calls = []
    from app.bot import MaxApiClient
    async def fake_send(self, user_id=None, chat_id=None, text=None, attachments=None):
        sent_calls.append((user_id, text))
        return {"ok": True}
    monkeypatch.setattr(MaxApiClient, "send_message", fake_send)

    r = await client.post(f"/admin/events/{ev.id}/notify-cancel", follow_redirects=False)
    assert r.status_code == 303
    await session.refresh(ev)
    # notify is message-only: the event itself is untouched
    assert ev.is_active is True
    # both tracker and subscriber got the cancellation
    assert len(sent_calls) == 2
    assert all("отменено" in t.lower() for _, t in sent_calls)
    # dedupe: a repeated click never resends to the same users
    sent_calls.clear()
    r = await client.post(f"/admin/events/{ev.id}/notify-cancel", follow_redirects=False)
    assert r.status_code == 303
    assert sent_calls == []

    # unpublishing through the form drops pending reminders (a hidden event
    # must not ping trackers)
    from app.models import Reminder
    data = {k: v for k, v in FORM.items() if k != "is_active"}
    r = await client.post(
        f"/admin/events/{ev.id}/edit",
        data={**data, "title": "Отменяемое"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    await session.refresh(ev)
    assert ev.is_active is False
    rows = (await session.execute(select(Reminder))).scalars().all()
    assert all(x.status.value == "cancelled" for x in rows)


async def test_notify_change_broadcast(client, admin_creds, session, monkeypatch):
    await _login(client)
    await client.post("/admin/events/new", data={**FORM, "title": "Изменяемое"}, follow_redirects=False)
    ev = (await session.execute(select(Event).where(Event.title == "Изменяемое"))).scalar_one()
    from app.services import get_or_create_user, track_event
    user = await get_or_create_user(session, max_user_id=890)
    await track_event(session, user, ev)

    sent_calls = []
    from app.bot import MaxApiClient
    async def fake_send(self, user_id=None, chat_id=None, text=None, attachments=None):
        sent_calls.append((user_id, text))
        return {"ok": True}
    monkeypatch.setattr(MaxApiClient, "send_message", fake_send)

    r = await client.post(f"/admin/events/{ev.id}/notify-change", follow_redirects=False)
    assert r.status_code == 303
    assert len(sent_calls) == 1 and "изменилось" in sent_calls[0][1].lower()


async def test_new_event_notifies_category_subscriber_once(client, admin_creds, session, monkeypatch):
    """Publishing a visible event pings category subscribers exactly once."""
    await _login(client)
    from app.services import get_or_create_user, add_subscription
    user = await get_or_create_user(session, max_user_id=891)
    await add_subscription(session, user, "футбол")
    other = await get_or_create_user(session, max_user_id=892)
    await add_subscription(session, other, "хоккей")

    sent_calls = []
    from app.bot import MaxApiClient
    async def fake_send(self, user_id=None, chat_id=None, text=None, attachments=None):
        sent_calls.append((user_id, text))
        return {"ok": True}
    monkeypatch.setattr(MaxApiClient, "send_message", fake_send)

    r = await client.post("/admin/events/new", data={**FORM, "title": "Футболка новая"}, follow_redirects=False)
    assert r.status_code == 303
    # only the футбол subscriber got the new-event notice
    assert len(sent_calls) == 1
    assert sent_calls[0][0] == 891
    assert "Новое событие" in sent_calls[0][1]

    # re-saving the same event does not spam again
    ev = (await session.execute(select(Event).where(Event.title == "Футболка новая"))).scalar_one()
    sent_calls.clear()
    await client.post(f"/admin/events/{ev.id}/edit", data={**FORM, "title": "Футболка новая"}, follow_redirects=False)
    assert sent_calls == []

    # hidden create sends nothing
    data = {k: v for k, v in FORM.items() if k != "is_active"}
    await client.post("/admin/events/new", data={**data, "title": "Скрытое футбольное"}, follow_redirects=False)
    assert sent_calls == []


async def test_trash_excluded_from_index_and_restorable(client, session, seed_event, admin_creds):
    await _login(client)
    await client.post(f"/admin/events/{seed_event.id}/delete", follow_redirects=False)
    r = await client.get("/admin")
    assert "Спортивный праздник" not in r.text
    r = await client.get("/admin", params={"view": "trash"})
    assert "Спортивный праздник" in r.text
    # bot-side listing excludes trashed too
    from app.services import list_events
    assert await list_events(session, category=seed_event.category) == []


# ---------------- Phase 1: life-cycle status control ----------------

async def test_form_renders_status_select(client, session, seed_event, admin_creds):
    await _login(client)
    r = await client.get("/admin/events/new")
    assert r.status_code == 200
    assert 'name="status"' in r.text and "Анонс" in r.text and "Черновик" in r.text
    r = await client.get(f"/admin/events/{seed_event.id}/edit")
    assert 'name="status"' in r.text
    # legal next steps from announced are offered, terminal-only jumps are not
    assert 'value="registration"' in r.text and 'value="results"' not in r.text


async def test_create_with_status(client, session, admin_creds):
    from app.models import EventStatus
    await _login(client)
    data = {k: v for k, v in FORM.items() if k != "is_active"}
    r = await client.post("/admin/events/new", data={**data, "status": "draft"}, follow_redirects=False)
    assert r.status_code == 303
    ev = (await session.execute(select(Event))).scalar_one()
    assert ev.status == EventStatus.draft and ev.is_active is False
    r = await client.post("/admin/events/new", data={**data, "title": "Рег", "status": "registration"},
                          follow_redirects=False)
    ev = (await session.execute(select(Event).where(Event.title == "Рег"))).scalar_one()
    assert ev.status == EventStatus.registration and ev.is_active is True


async def test_edit_status_cancelled_cancels_reminders(client, session, admin_creds):
    from app.models import EventStatus, Reminder, ReminderStatus
    from app.services import get_or_create_user, track_event
    await _login(client)
    await client.post("/admin/events/new", data={**FORM, "status": "announced"}, follow_redirects=False)
    ev = (await session.execute(select(Event))).scalar_one()
    user = await get_or_create_user(session, max_user_id=9101)
    await track_event(session, user, ev)
    assert (await session.execute(select(Reminder))).scalars().all()
    r = await client.post(f"/admin/events/{ev.id}/edit", data={**FORM, "status": "cancelled"},
                          follow_redirects=False)
    assert r.status_code == 303
    await session.refresh(ev)
    assert ev.status == EventStatus.cancelled and ev.is_cancelled and not ev.is_active
    rows = (await session.execute(select(Reminder))).scalars().all()
    assert rows and all(x.status == ReminderStatus.cancelled for x in rows)


async def test_edit_illegal_status_rejected(client, session, admin_creds):
    from app.models import EventStatus
    await _login(client)
    await client.post("/admin/events/new", data={**FORM, "status": "announced"}, follow_redirects=False)
    ev = (await session.execute(select(Event))).scalar_one()
    r = await client.post(f"/admin/events/{ev.id}/edit", data={**FORM, "status": "results"})
    assert r.status_code == 422 and "Нельзя перевести" in r.text
    await session.refresh(ev)
    assert ev.status == EventStatus.announced


async def test_draft_to_visible_notifies_subscribers(client, session, admin_creds, monkeypatch):
    from app.bot import MaxApiClient
    from app.services import add_subscription, get_or_create_user
    await _login(client)
    user = await get_or_create_user(session, max_user_id=9201)
    await add_subscription(session, user, "футбол")
    sent = []

    async def fake_send(self, user_id=None, chat_id=None, text=None, attachments=None):
        sent.append(user_id)
        return {"ok": True}
    monkeypatch.setattr(MaxApiClient, "send_message", fake_send)
    monkeypatch.setattr(settings, "max_bot_token", "t", raising=False)

    await client.post("/admin/events/new", data={**FORM, "status": "draft"}, follow_redirects=False)
    assert sent == []
    ev = (await session.execute(select(Event))).scalar_one()
    await client.post(f"/admin/events/{ev.id}/edit", data={**FORM, "status": "announced"},
                      follow_redirects=False)
    assert sent == [9201]


async def test_toggle_switches_draft_announced_only(client, session, admin_creds):
    from app.models import EventStatus
    await _login(client)
    await client.post("/admin/events/new", data={**FORM, "status": "registration"}, follow_redirects=False)
    ev = (await session.execute(select(Event))).scalar_one()
    r = await client.post(f"/admin/events/{ev.id}/toggle", follow_redirects=False)
    assert r.status_code == 303
    await session.refresh(ev)
    assert ev.status == EventStatus.registration  # not a draft/announced event: untouched


async def test_list_shows_status_badge(client, session, admin_creds):
    await _login(client)
    await client.post("/admin/events/new", data={**FORM, "title": "Отменённое", "status": "draft"},
                      follow_redirects=False)
    ev = (await session.execute(select(Event))).scalar_one()
    await client.post(f"/admin/events/{ev.id}/edit", data={**FORM, "title": "Отменённое", "status": "cancelled"},
                      follow_redirects=False)
    r = await client.get("/admin")
    assert "st-cancelled" in r.text and "Отменено" in r.text
    assert 'status on"><i></i>в боте' not in r.text
