"""Phase 4: info pages (ГТО, катки, Красная машина, Арена).

Model + seeding, admin edit form, page subscriptions, bot rendering,
manual subscriber broadcast with audit log.
"""
import json

import pytest
from sqlalchemy import select

from app.config import settings
from app.db import init_db
from app.models import Event, EventOccurrence, InfoPage, OccurrenceStatus, PageNotificationLog, PageSubscription, User


async def _slugs(session):
    rows = (await session.execute(select(InfoPage.slug).order_by(InfoPage.slug))).scalars().all()
    return list(rows)


# ---------- model + seeding ----------

@pytest.mark.parametrize("slug", ["gto", "ice-red-machine", "ice-pestovo-booking", "ice-arena"])
async def test_seed_creates_known_pages(session, slug):
    await init_db(bind=session.bind)
    page = (await session.execute(select(InfoPage).where(InfoPage.slug == slug))).scalar_one()
    assert page.title
    assert page.body


async def test_seeding_idempotent(session):
    await init_db(bind=session.bind)
    first = await _slugs(session)
    assert len(first) == len(set(first)) == 4
    # admin edits content, re-running init_db must not overwrite it
    page = (await session.execute(select(InfoPage).where(InfoPage.slug == "gto"))).scalar_one()
    page.body = "ручная правка админа"
    await session.commit()
    await init_db(bind=session.bind)
    again = (await session.execute(select(InfoPage).where(InfoPage.slug == "gto"))).scalar_one()
    assert again.body == "ручная правка админа"
    assert await _slugs(session) == first


async def test_seed_content_from_tz(session):
    """Verbatim texts from the ТЗ doc land in the seeded bodies/links."""
    await init_db(bind=session.bind)
    rm = (await session.execute(select(InfoPage).where(InfoPage.slug == "ice-red-machine"))).scalar_one()
    assert "КРАСНАЯ МАШИНА ДВОР" in rm.body
    assert "Пестовск" in rm.body
    assert "экипировка" in rm.body
    pest = (await session.execute(select(InfoPage).where(InfoPage.slug == "ice-pestovo-booking"))).scalar_one()
    assert "искусственный лед" in pest.body or "искусственный лёд" in pest.body
    pest_links = json.loads(pest.links)
    assert any("sport.mosreg.ru/ice-rinks/29ad9a19-3087-4030-b936-0f85860caadb" in l["url"] for l in pest_links)
    arena = (await session.execute(select(InfoPage).where(InfoPage.slug == "ice-arena"))).scalar_one()
    assert "Ляпкина" in arena.body
    assert any("yclients.com" in l["url"] for l in json.loads(arena.links))
    gto = (await session.execute(select(InfoPage).where(InfoPage.slug == "gto"))).scalar_one()
    assert any("gto-balashikha.ru" in l["url"] for l in json.loads(gto.links))
    assert any(l["url"] == "https://www.gto.ru/normativy/" for l in json.loads(gto.links))
    assert "Контакты клуба" not in gto.body


async def test_red_machine_events_are_data_driven(session):
    from datetime import datetime, timedelta, timezone
    from app.bot.handler import handle_update

    await init_db(bind=session.bind)
    now = datetime.now(timezone.utc)
    series = Event(
        external_id="red-test", title="Красная машина: тренировка", block="ice",
        event_type="mass", category="хоккей", starts_at=now - timedelta(days=7),
        recurrence_kind="weekly", is_active=True,
    )
    session.add(series)
    session.add(Event(
        external_id="other-ice", title="Массовое катание", block="ice",
        event_type="mass", starts_at=now + timedelta(days=1),
        is_active=True,
    ))
    await session.flush()
    live = (now + timedelta(days=2)).replace(hour=6, minute=15)
    cancelled = (now + timedelta(days=1)).replace(hour=7, minute=45)
    session.add_all([
        EventOccurrence(event_id=series.id, starts_at=cancelled, status=OccurrenceStatus.cancelled),
        EventOccurrence(event_id=series.id, starts_at=live),
    ])
    await session.commit()
    client = _FakeClient()
    for payload in ("pg:ice-red-machine:ice", "pg:sub:ice-red-machine:ice"):
        await handle_update(session, _callback_update(payload), client)
        text = client.screens[-1]["text"]
        assert "Красная машина: тренировка" in text and "09:15" in text
        assert "Массовое катание" not in text and "10:45" not in text
        assert "placeholder.example" not in text


async def test_info_page_view_renders_current_event_schedule():
    from datetime import datetime, timezone
    from app.bot import ui

    class P:
        slug = "ice-red-machine"
        title = "Красная машина ДВОР"
        body = "Описание"
        links = "[]"

    event = type("E", (), {
        "title": "Тренировка на катке", "starts_at": datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc),
        "registration": "https://example.com/new", "url": None,
    })()
    text, _ = ui.info_page_view(P(), events=[(event.starts_at, event)])
    assert "Актуальное расписание" in text
    assert "Тренировка на катке" in text
    assert "https://example.com/new" in text


async def _user(session, max_id=1001):
    user = User(max_user_id=max_id, username="u")
    session.add(user)
    await session.commit()
    return user


async def test_page_subscription_toggle(session):
    from app.services.pages import is_page_subscribed, toggle_page_subscription

    await init_db(bind=session.bind)
    user = await _user(session)
    assert await toggle_page_subscription(session, user, "ice-red-machine") is True
    assert await is_page_subscribed(session, user, "ice-red-machine") is True
    # second toggle removes
    assert await toggle_page_subscription(session, user, "ice-red-machine") is False
    assert await is_page_subscribed(session, user, "ice-red-machine") is False
    # re-subscribe: no unique-constraint crash
    assert await toggle_page_subscription(session, user, "ice-red-machine") is True


async def test_list_page_subscribers(session):
    from app.services.pages import list_page_subscribers, toggle_page_subscription

    await init_db(bind=session.bind)
    u1 = await _user(session, 2001)
    u2 = await _user(session, 2002)
    await toggle_page_subscription(session, u1, "ice-red-machine")
    await toggle_page_subscription(session, u2, "ice-red-machine")
    subs = await list_page_subscribers(session, "ice-red-machine")
    assert {u.id for u in subs} == {u1.id, u2.id}
    assert await list_page_subscribers(session, "gto") == []


# ---------- bot rendering ----------

async def test_info_page_view_render_and_trim():
    from app.bot import ui

    class P:
        slug = "ice-red-machine"
        title = "Красная машина ДВОР"
        body = "x" * 5000
        links = json.dumps([{"label": "Регистрация суббота", "url": "https://example.com/reg"}])

    text, att = ui.info_page_view(P(), subscribed=False)
    assert len(text) <= ui.TEXT_LIMIT
    assert "Красная машина ДВОР" in text
    assert "https://example.com/reg" in text
    buttons = att[0]["payload"]["buttons"]
    flat = [b["payload"] for row in buttons for b in row]
    assert "pg:sub:ice-red-machine" in flat
    assert any("Отслеживать" in b["text"] for row in buttons for b in row)
    assert "menu" in flat


async def test_info_page_view_no_track_button_for_plain_pages():
    from app.bot import ui

    class P:
        slug = "gto"
        title = "ГТО"
        body = "инфо"
        links = "[]"

    text, att = ui.info_page_view(P(), subscribed=False)
    flat = [b["payload"] for row in att[0]["payload"]["buttons"] for b in row]
    assert not any(p.startswith("pg:sub") for p in flat)


async def test_info_page_view_subscribed_state_label():
    from app.bot import ui

    class P:
        slug = "ice-red-machine"
        title = "КМ"
        body = "b"
        links = "[]"

    _, att = ui.info_page_view(P(), subscribed=True)
    texts = [b["text"] for row in att[0]["payload"]["buttons"] for b in row]
    assert any("Не отслеживать" in t or "🔕" in t for t in texts)


# ---------- bot handler payloads ----------

def _callback_update(payload, uid=990001):
    return {
        "update_type": "message_callback",
        "callback": {
            "callback_id": "cb-1",
            "payload": payload,
            "user": {"user_id": uid, "first_name": "Тест"},
        },
        "message": {"sender": {"user_id": 1}},
    }


class _FakeClient:
    token = "x"

    def __init__(self):
        self.sent = []
        self.answered = []
        self.screens = []

    async def send_message(self, user_id, text, attachments=None):
        self.sent.append((user_id, text, attachments))
        self.screens.append({"text": text, "attachments": attachments})
        return {}

    async def answer_callback(self, callback_id, text=None, message=None):
        self.answered.append((callback_id, text, message))
        if message is not None:
            self.screens.append({"text": message.get("text"), "attachments": message.get("attachments")})
        return {}


async def test_handler_pg_view_renders_page(session):
    from app.bot.handler import handle_update

    await init_db(bind=session.bind)
    client = _FakeClient()
    await handle_update(session, _callback_update("pg:gto"), client)
    assert client.answered
    message = client.screens[-1]  # pg navigation is append: screen arrives as a new message
    assert message and "ГТО" in message["text"]


async def test_handler_pg_sub_toggle(session):
    from app.bot.handler import handle_update

    await init_db(bind=session.bind)
    client = _FakeClient()
    await handle_update(session, _callback_update("pg:sub:ice-red-machine", uid=990002), client)
    user = (await session.execute(select(User).where(User.max_user_id == 990002))).scalar_one()
    subs = (await session.execute(select(PageSubscription).where(PageSubscription.user_id == user.id))).scalars().all()
    assert len(subs) == 1
    # toggle off
    await handle_update(session, _callback_update("pg:sub:ice-red-machine", uid=990002), client)
    subs = (await session.execute(
        select(PageSubscription).where(PageSubscription.user_id == user.id)
        .execution_options(populate_existing=True)
    )).scalars().all()
    assert len(subs) == 0


async def test_handler_pg_unknown_slug(session):
    from app.bot.handler import handle_update

    await init_db(bind=session.bind)
    client = _FakeClient()
    await handle_update(session, _callback_update("pg:no-such-page"), client)
    note, _, message = client.answered[-1]
    assert note or message


# ---------- admin UI ----------

@pytest.fixture
def admin_creds():
    old = (settings.admin_username, settings.admin_password)
    settings.admin_username = "admin"
    settings.admin_password = "secret123"
    yield
    settings.admin_username, settings.admin_password = old


async def _login(client):
    return await client.post(
        "/admin/login", data={"username": "admin", "password": "secret123"}, follow_redirects=False,
    )


async def test_admin_pages_list_and_sidebar(client, session, admin_creds):
    await init_db(bind=session.bind)
    await _login(client)
    r = await client.get("/admin/pages")
    assert r.status_code == 200
    for slug in ("gto", "ice-red-machine", "ice-pestovo-booking", "ice-arena"):
        assert slug in r.text
    # sidebar entry exists on other admin pages too
    r = await client.get("/admin")
    assert "/admin/pages" in r.text
    assert "Страницы" in r.text


async def test_admin_page_edit_form_fields(client, session, admin_creds):
    await init_db(bind=session.bind)
    await _login(client)
    page = (await session.execute(select(InfoPage).where(InfoPage.slug == "gto"))).scalar_one()
    r = await client.get(f"/admin/pages/{page.id}/edit")
    assert r.status_code == 200
    for name in ('name="title"', 'name="body"', 'name="is_active"',
                 'name="link_label_1"', 'name="link_url_1"',
                 'name="link_label_2"', 'name="link_url_2"',
                 'name="link_label_3"', 'name="link_url_3"'):
        assert name in r.text, name


async def test_admin_page_edit_saves(client, session, admin_creds):
    await init_db(bind=session.bind)
    await _login(client)
    page = (await session.execute(select(InfoPage).where(InfoPage.slug == "gto"))).scalar_one()
    r = await client.post(f"/admin/pages/{page.id}/edit", data={
        "title": "ГТО новое",
        "body": "новый текст",
        "is_active": "on",
        "link_label_1": "Сайт ГТО", "link_url_1": "https://gto-balashikha.ru/x",
        "link_label_2": "", "link_url_2": "",
        "link_label_3": "Нормативы", "link_url_3": "https://example.com/norm",
    }, follow_redirects=False)
    assert r.status_code == 303
    page = (await session.execute(
        select(InfoPage).where(InfoPage.slug == "gto").execution_options(populate_existing=True)
    )).scalar_one()
    assert page.title == "ГТО новое"
    assert page.body == "новый текст"
    links = json.loads(page.links)
    assert links == [
        {"label": "Сайт ГТО", "url": "https://gto-balashikha.ru/x"},
        {"label": "Нормативы", "url": "https://example.com/norm"},
    ]


async def test_admin_page_deactivate(client, session, admin_creds):
    await init_db(bind=session.bind)
    await _login(client)
    page = (await session.execute(select(InfoPage).where(InfoPage.slug == "ice-arena"))).scalar_one()
    r = await client.post(f"/admin/pages/{page.id}/edit", data={
        "title": page.title, "body": page.body,
        "link_label_1": "", "link_url_1": "", "link_label_2": "", "link_url_2": "",
        "link_label_3": "", "link_url_3": "",
    }, follow_redirects=False)
    assert r.status_code == 303
    page = (await session.execute(
        select(InfoPage).where(InfoPage.slug == "ice-arena").execution_options(populate_existing=True)
    )).scalar_one()
    assert page.is_active is False


async def test_admin_notify_button_only_on_red_machine(client, session, admin_creds):
    await init_db(bind=session.bind)
    await _login(client)
    for slug, expected in (("ice-red-machine", True), ("gto", False)):
        page = (await session.execute(select(InfoPage).where(InfoPage.slug == slug))).scalar_one()
        r = await client.get(f"/admin/pages/{page.id}/edit")
        has = f"/admin/pages/{page.id}/notify" in r.text
        assert has is expected, slug


# ---------- subscriber broadcast ----------

async def test_notify_subscribers_sends_only_to_subs_and_logs(session):
    from app.services.pages import notify_page_subscribers, toggle_page_subscription

    await init_db(bind=session.bind)
    u_sub = await _user(session, 3001)
    u_other = await _user(session, 3002)
    await toggle_page_subscription(session, u_sub, "ice-red-machine")

    client = _FakeClient()
    sent, failed = await notify_page_subscribers(session, client, "ice-red-machine")
    assert (sent, failed) == (1, 0)
    assert len(client.sent) == 1
    uid, text, _ = client.sent[0]
    assert uid == 3001
    assert "Красная машина" in text
    assert "placeholder.example" not in text
    logs = (await session.execute(select(PageNotificationLog))).scalars().all()
    assert len(logs) == 1
    assert logs[0].user_id == u_sub.id
    assert logs[0].slug == "ice-red-machine"


async def test_admin_notify_endpoint(client, session, admin_creds, monkeypatch):
    await init_db(bind=session.bind)
    await _login(client)
    u = await _user(session, 4001)
    from app.services.pages import toggle_page_subscription
    await toggle_page_subscription(session, u, "ice-red-machine")

    sent_to = []

    class FakeMaxClient:
        token = "x"

        def __init__(self, *a, **kw):
            pass

        async def send_message(self, user_id, text, attachments=None):
            sent_to.append(user_id)
            return {}

    monkeypatch.setattr("app.bot.MaxApiClient", FakeMaxClient, raising=False)
    import app.bot
    monkeypatch.setattr(app.bot, "MaxApiClient", FakeMaxClient, raising=False)

    page = (await session.execute(select(InfoPage).where(InfoPage.slug == "ice-red-machine"))).scalar_one()
    r = await client.post(f"/admin/pages/{page.id}/notify", follow_redirects=False)
    assert r.status_code == 303
    assert sent_to == [4001]
    logs = (await session.execute(
        select(PageNotificationLog).execution_options(populate_existing=True)
    )).scalars().all()
    assert len(logs) == 1
