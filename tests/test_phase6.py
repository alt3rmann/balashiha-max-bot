"""Phase 6: service scenarios — weekend period, organizer questions,
post-event feedback, default reminder leads."""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import services
from app.bot import handler, ui
from app.models import (
    Event, EventFeedback, Favorite, OrganizerQuestion, User, UserState,
)


class FakeClient:
    def __init__(self):
        self.token = "fake"
        self.sent = []
        self.answered = []
        self.screens = []

    async def send_message(self, user_id=None, chat_id=None, text="", **extra):
        self.sent.append({"user_id": user_id, "text": text, **extra})
        self.screens.append({"text": text, "attachments": extra.get("attachments")})
        return {"ok": True}

    async def answer_callback(self, callback_id, text=None, message=None):
        self.answered.append({"callback_id": callback_id, "notification": text, "message": message})
        if message is not None:
            self.screens.append({"text": message.get("text"), "attachments": message.get("attachments")})
        return {"ok": True}


def _cb_update(payload, user_id=42, callback_id="cb-1"):
    return {
        "update_type": "message_callback",
        "callback": {"callback_id": callback_id, "payload": payload,
                     "user": {"user_id": user_id, "first_name": "Тест"}},
        "message": {"body": {"text": "старый текст"}},
    }


def _msg_update(text, user_id=42):
    return {
        "update_type": "message_created",
        "message": {"sender": {"user_id": user_id, "first_name": "Тест"},
                    "body": {"text": text}},
    }


def _payloads(att):
    return [b["payload"] for row in att[0]["payload"]["buttons"] for b in row]


def _mk_event(session, *, title="Событие", days=2, starts=None, ends=None,
              recurrence_kind="none", status=None):
    ev = Event(
        external_id=f"ext-{uuid.uuid4().hex[:8]}", source="admin", title=title,
        starts_at=starts or (datetime.now(timezone.utc) + timedelta(days=days)),
        ends_at=ends, recurrence_kind=recurrence_kind,
    )
    if status is not None:
        ev.status = status
    session.add(ev)
    return ev


async def _mk_user(session, max_user_id=42):
    return await services.get_or_create_user(session, max_user_id=max_user_id, first_name="Тест")


# ---------- 6.1 weekend period ----------


def _wednesday() -> datetime:
    # 2026-12-09 is a Wednesday; 15:00 UTC == 18:00 MSK
    return datetime(2026, 12, 9, 15, 0, tzinfo=timezone.utc)


def test_weekend_in_period_codes():
    assert "we" in ui.PERIOD_CODES
    assert ui.PERIOD_LABELS["we"] == "выходные"
    assert any(code == "we" for _label, code in ui.PERIOD_BUTTONS)


def test_weekend_bounds_from_wednesday():
    now = _wednesday()  # Wed 18:00 MSK
    start, end = ui.period_bounds("we", now)
    start_msk, end_msk = start.astimezone(ui.MSK), end.astimezone(ui.MSK)
    # nearest upcoming weekend: Sat 12 Dec 00:00 .. Sun 13 Dec end-of-day
    assert start_msk.date().isoformat() == "2026-12-12"
    assert start_msk.hour == 0 and start_msk.minute == 0
    assert end_msk.date().isoformat() == "2026-12-13"
    assert end_msk.hour == 23


def test_weekend_bounds_on_saturday_is_current_weekend():
    # Sat 12 Dec 2026, 10:00 UTC == 13:00 MSK — same-weekend window starts now
    now = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)
    start, end = ui.period_bounds("we", now)
    end_msk = end.astimezone(ui.MSK)
    assert start == now  # don't hide events already running today
    assert end_msk.date().isoformat() == "2026-12-13"


def test_weekend_bounds_on_sunday_is_current_weekend():
    # Sun 13 Dec 2026, 08:00 UTC == 11:00 MSK
    now = datetime(2026, 12, 13, 8, 0, tzinfo=timezone.utc)
    start, end = ui.period_bounds("we", now)
    end_msk = end.astimezone(ui.MSK)
    assert start == now
    assert end_msk.date().isoformat() == "2026-12-13"


def test_weekend_bounds_on_monday_next_weekend():
    # Mon 7 Dec 2026
    now = datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)
    start, end = ui.period_bounds("we", now)
    assert start.astimezone(ui.MSK).date().isoformat() == "2026-12-12"
    assert end.astimezone(ui.MSK).date().isoformat() == "2026-12-13"


def test_weekend_button_in_picker():
    _, att = ui.period_picker_view(ui.FilterState())
    texts = [b["text"] for row in att[0]["payload"]["buttons"] for b in row]
    assert any("Выходные" in t for t in texts)
    payloads = _payloads(att)
    assert any(":we:" in p for p in payloads)


def test_parse_filter_code_weekend_roundtrip():
    st = ui.FilterState(per="we")
    parsed = ui.parse_filter_code(st.list_payload().split("ev:fl:")[1])
    assert parsed.per == "we"


# ---------- 6.2 organizer question state machine ----------


async def test_ask_button_in_help_screen():
    _, att = ui.help_screen()
    assert "ask" in _payloads(att)


async def test_ask_tap_prompts_and_sets_state(session):
    client = FakeClient()
    await handler.handle_update(session, _cb_update("ask"), client)
    user = await _mk_user(session)
    state = await services.get_user_state(session, user, "awaiting_question")
    assert state is not None
    assert state.expires_at.replace(tzinfo=timezone.utc) > datetime.now(timezone.utc)
    answered = client.answered[-1]
    assert "одним сообщением" in answered["message"]["text"]


async def test_question_text_saved_and_state_cleared(session):
    client = FakeClient()
    await handler.handle_update(session, _cb_update("ask"), client)
    await handler.handle_update(session, _msg_update("Когда откроют каток?"), client)
    user = await _mk_user(session)
    assert await services.get_user_state(session, user, "awaiting_question") is None
    rows = list((await session.execute(select(OrganizerQuestion))).scalars())
    assert len(rows) == 1
    assert rows[0].text == "Когда откроют каток?"
    assert rows[0].status == "new"
    assert rows[0].user_id == user.id
    assert "передал" in client.sent[-1]["text"] or "принял" in client.sent[-1]["text"]


async def test_question_state_expires(session):
    client = FakeClient()
    await handler.handle_update(session, _cb_update("ask"), client)
    user = await _mk_user(session)
    # age the state beyond its TTL
    row = (await session.execute(
        select(UserState).where(UserState.user_id == user.id))).scalar_one()
    row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    await session.commit()
    # the next text must fall through to the normal free-text path
    await handler.handle_update(session, _msg_update("Когда откроют каток?"), client)
    assert list((await session.execute(select(OrganizerQuestion))).scalars()) == []
    assert await services.get_user_state(session, user, "awaiting_question") is None


async def test_question_text_not_sport_matched(session):
    """A sports-looking word while awaiting_question is the question itself,
    never the sport search — pending state wins over sport_match."""
    client = FakeClient()
    _mk_event(session, title="Турнир по хоккею", days=2)
    await session.commit()
    await handler.handle_update(session, _cb_update("ask"), client)
    await handler.handle_update(session, _msg_update("хоккей"), client)
    rows = list((await session.execute(select(OrganizerQuestion))).scalars())
    assert len(rows) == 1 and rows[0].text == "хоккей"


@pytest.fixture
def admin_creds():
    from app.config import settings

    old = (settings.admin_username, settings.admin_password)
    settings.admin_username = "admin"
    settings.admin_password = "secret123"
    yield
    settings.admin_username, settings.admin_password = old


async def _login(client, password="secret123"):
    return await client.post(
        "/admin/login", data={"username": "admin", "password": password},
        follow_redirects=False,
    )


async def test_admin_questions_list_filter_and_answered(client, session, admin_creds):
    await _login(client)
    user = await _mk_user(session, max_user_id=777)
    q1 = OrganizerQuestion(user_id=user.id, text="вопрос один")
    q2 = OrganizerQuestion(user_id=user.id, text="вопрос два", status="answered")
    session.add_all([q1, q2])
    await session.commit()

    r = await client.get("/admin/questions")
    assert r.status_code == 200
    assert "вопрос один" in r.text

    # filter new/answered
    r = await client.get("/admin/questions?status=answered")
    assert "вопрос два" in r.text and "вопрос один" not in r.text
    r = await client.get("/admin/questions?status=new")
    assert "вопрос один" in r.text and "вопрос два" not in r.text

    # mark answered
    r = await client.post(f"/admin/questions/{q1.id}/answered", follow_redirects=False)
    assert r.status_code == 303
    await session.refresh(q1)
    assert q1.status == "answered"
    r = await client.get("/admin/questions?status=new")
    assert "вопрос один" not in r.text


async def test_admin_sidebar_has_questions_link(client, admin_creds):
    await _login(client)
    r = await client.get("/admin")
    assert "/admin/questions" in r.text


# ---------- 6.3 feedback ----------


async def _tracked_past_event(session, *, hours_ago=5, max_user_id=42):
    """One non-recurring event that ended `hours_ago` (dur 1h), tracked by user."""
    now = datetime.now(timezone.utc)
    starts = now - timedelta(hours=hours_ago + 1)
    ev = _mk_event(session, title="Прошедшее", starts=starts, ends=starts + timedelta(hours=1))
    await session.commit()
    user = await _mk_user(session, max_user_id=max_user_id)
    session.add(Favorite(user_id=user.id, event_id=ev.id))
    await session.commit()
    return ev, user


async def test_feedback_request_sent_once(session):
    from worker import send_feedback_requests

    ev, user = await _tracked_past_event(session)
    client = FakeClient()
    await send_feedback_requests(client, session_factory=_session_factory(session))
    assert len(client.sent) == 1
    msg = client.sent[0]
    assert msg["user_id"] == 42
    assert "Как прошло" in msg["text"]
    payloads = _payloads(msg["attachments"])
    ref = services.event_ref(ev)
    assert f"fb:{ref}:up" in payloads and f"fb:{ref}:down" in payloads
    # dedup: a second worker pass sends nothing
    await send_feedback_requests(client, session_factory=_session_factory(session))
    assert len(client.sent) == 1


async def test_feedback_request_window(session):
    from worker import send_feedback_requests

    now = datetime.now(timezone.utc)
    # too fresh (ended 1h ago) and too old (ended 30h ago): neither fires
    for hours_ago in (1, 30):
        starts = now - timedelta(hours=hours_ago + 1)
        ev = _mk_event(session, starts=starts, ends=starts + timedelta(hours=1))
        await session.commit()
        user = await services.get_or_create_user(session, max_user_id=500 + hours_ago)
        session.add(Favorite(user_id=user.id, event_id=ev.id))
    await session.commit()
    client = FakeClient()
    await send_feedback_requests(client, session_factory=_session_factory(session))
    assert client.sent == []


async def test_feedback_not_sent_for_recurring(session):
    from worker import send_feedback_requests

    now = datetime.now(timezone.utc)
    starts = now - timedelta(hours=6)
    ev = _mk_event(session, starts=starts, ends=starts + timedelta(hours=1),
                   recurrence_kind="weekly")
    await session.commit()
    user = await _mk_user(session)
    session.add(Favorite(user_id=user.id, event_id=ev.id))
    await session.commit()
    client = FakeClient()
    await send_feedback_requests(client, session_factory=_session_factory(session))
    assert client.sent == []


async def test_feedback_rating_saved_and_comment_flow(session):
    ev, user = await _tracked_past_event(session)
    ref = services.event_ref(ev)
    client = FakeClient()
    await handler.handle_update(session, _cb_update(f"fb:{ref}:up"), client)
    rows = list((await session.execute(select(EventFeedback))).scalars())
    assert len(rows) == 1
    assert rows[0].rating == "up" and rows[0].comment is None
    # after the rating the user is offered an optional comment
    assert await services.get_user_state(session, user, "awaiting_feedback_comment") is not None
    answered = client.answered[-1]
    assert "пропустить" in answered["message"]["text"].lower() or \
           "fb:skip" in str(answered["message"]["attachments"])

    # user writes the comment
    await handler.handle_update(session, _msg_update("всё супер"), client)
    row = (await session.execute(select(EventFeedback))).scalar_one()
    assert row.comment == "всё супер"
    assert await services.get_user_state(session, user, "awaiting_feedback_comment") is None


async def test_feedback_comment_skippable(session):
    ev, user = await _tracked_past_event(session)
    ref = services.event_ref(ev)
    client = FakeClient()
    await handler.handle_update(session, _cb_update(f"fb:{ref}:down"), client)
    row = (await session.execute(select(EventFeedback))).scalar_one()
    assert row.rating == "down"
    await handler.handle_update(session, _cb_update("fb:skip"), client)
    await session.refresh(row)
    assert row.comment is None
    assert await services.get_user_state(session, user, "awaiting_feedback_comment") is None


async def test_feedback_rating_switch_updates_not_duplicates(session):
    ev, user = await _tracked_past_event(session)
    ref = services.event_ref(ev)
    client = FakeClient()
    await handler.handle_update(session, _cb_update(f"fb:{ref}:up"), client)
    await handler.handle_update(session, _cb_update("fb:skip"), client)
    await handler.handle_update(session, _cb_update(f"fb:{ref}:down"), client)
    rows = list((await session.execute(select(EventFeedback))).scalars())
    assert len(rows) == 1 and rows[0].rating == "down"


# ---------- 6.4 default reminder leads ----------


async def test_default_reminder_leads(session):
    from app.services.settings import DEFAULT_REMINDER_LEADS, get_reminder_leads

    assert DEFAULT_REMINDER_LEADS == [24, 2]
    assert await get_reminder_leads(session) == [24, 2]


# ---------- helpers ----------


def _session_factory(session):
    """Adapt one open test session into the factory shape the worker expects."""
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _ctx():
        yield session

    class _Factory:
        def __call__(self):
            return _ctx()

    return _Factory()


# ---------- 6.2b answer-in-admin + admin notifications ----------


async def test_answer_saved_and_delivered_to_max(client, session, admin_creds, monkeypatch):
    """(а)+(б): POST /admin/questions/{id}/answer stores the answer with
    answered_at/answered_by, flips status, and pushes the answer into MAX."""
    await _login(client)
    user = await _mk_user(session, max_user_id=555)
    q = OrganizerQuestion(user_id=user.id, text="когда каток?")
    session.add(q)
    await session.commit()

    sent = []

    async def fake_send(self, user_id=None, chat_id=None, text="", **extra):
        sent.append({"user_id": user_id, "text": text, **extra})
        return {"ok": True}

    from app.bot import MaxApiClient
    monkeypatch.setattr(MaxApiClient, "send_message", fake_send)

    r = await client.post(f"/admin/questions/{q.id}/answer", data={"answer_text": "в декабре"}, follow_redirects=False)
    assert r.status_code == 303
    await session.refresh(q)
    assert q.status == "answered"
    assert q.answer_text == "в декабре"
    assert q.answered_at is not None
    assert q.answered_by == "admin"
    assert len(sent) == 1
    assert sent[0]["user_id"] == 555
    assert "в декабре" in sent[0]["text"]
    assert "Ответ организаторов" in sent[0]["text"]
    assert sent[0]["attachments"]  # notify_keyboard


async def test_answer_delivery_failure_keeps_answer(client, session, admin_creds, monkeypatch):
    """MAX send failure: answer is still committed, admin gets a warning flash."""
    await _login(client)
    user = await _mk_user(session, max_user_id=556)
    q = OrganizerQuestion(user_id=user.id, text="вопрос")
    session.add(q)
    await session.commit()

    async def broken_send(self, *a, **kw):
        raise RuntimeError("no dialog with bot")

    from app.bot import MaxApiClient
    monkeypatch.setattr(MaxApiClient, "send_message", broken_send)

    r = await client.post(f"/admin/questions/{q.id}/answer", data={"answer_text": "ответ"}, follow_redirects=True)
    assert r.status_code == 200
    await session.refresh(q)
    assert q.status == "answered"
    assert q.answer_text == "ответ"
    assert "не дошёл" in r.text


async def test_answered_question_shows_answer_text(client, session, admin_creds):
    """(г): the list renders the stored answer on answered rows."""
    await _login(client)
    user = await _mk_user(session, max_user_id=557)
    q = OrganizerQuestion(
        user_id=user.id, text="вопрос три", status="answered",
        answer_text="потому что гладиолус", answered_by="admin",
        answered_at=datetime.now(timezone.utc),
    )
    session.add(q)
    await session.commit()
    r = await client.get("/admin/questions")
    assert r.status_code == 200
    assert "потому что гладиолус" in r.text


async def test_empty_answer_rejected(client, session, admin_creds):
    await _login(client)
    user = await _mk_user(session, max_user_id=558)
    q = OrganizerQuestion(user_id=user.id, text="вопрос")
    session.add(q)
    await session.commit()
    r = await client.post(f"/admin/questions/{q.id}/answer", data={"answer_text": "  "}, follow_redirects=False)
    assert r.status_code == 303
    await session.refresh(q)
    assert q.status == "new"
    assert q.answer_text is None


async def test_new_question_notifies_admins_from_setting(session, monkeypatch):
    """(в): user ids from the admin_notify_users setting get the ping."""
    from app.services.settings import set_setting, ADMIN_NOTIFY_USERS_KEY
    await set_setting(session, ADMIN_NOTIFY_USERS_KEY, "1001, 1002")
    client = FakeClient()
    sent_before = len(client.sent)
    await handler.handle_update(session, _cb_update("ask"), client)
    await handler.handle_update(session, _msg_update("Когда каток?"), client)
    admin_msgs = [m for m in client.sent if m["user_id"] in (1001, 1002)]
    assert len(admin_msgs) == 2
    assert "Когда каток?" in admin_msgs[0]["text"]
    assert "Новый вопрос" in admin_msgs[0]["text"]
    assert "bal.tensey.ru/admin/questions" in admin_msgs[0]["text"]
    rows = list((await session.execute(select(OrganizerQuestion))).scalars())
    assert len(rows) == 1


async def test_new_question_empty_setting_notifies_nobody(session):
    client = FakeClient()
    await handler.handle_update(session, _cb_update("ask"), client)
    await handler.handle_update(session, _msg_update("вопросик"), client)
    notify = [m for m in client.sent if "Новый вопрос" in m["text"]]
    assert notify == []
    rows = list((await session.execute(select(OrganizerQuestion))).scalars())
    assert len(rows) == 1


async def test_admin_notify_failure_does_not_lose_question(session, monkeypatch):
    """A recipient with no dialog raises inside send — question is still saved."""
    from app.services.settings import set_setting, ADMIN_NOTIFY_USERS_KEY
    await set_setting(session, ADMIN_NOTIFY_USERS_KEY, "9999")

    client = FakeClient()

    async def flaky(user_id=None, chat_id=None, text="", **extra):
        if user_id == 9999:
            raise RuntimeError("user never wrote to the bot")
        return {"ok": True}

    orig = client.send_message
    client.send_message = flaky
    await handler.handle_update(session, _cb_update("ask"), client)
    client.send_message = flaky
    await handler.handle_update(session, _msg_update("вопрос с ошибкой"), client)
    rows = list((await session.execute(select(OrganizerQuestion))).scalars())
    assert len(rows) == 1
    assert rows[0].text == "вопрос с ошибкой"


async def test_settings_page_saves_admin_notify_users(client, session, admin_creds):
    await _login(client)
    r = await client.get("/admin/settings")
    assert r.status_code == 200
    assert "admin_notify_users" in r.text
    r = await client.post("/admin/settings", data={"reminder_leads": "24,2", "admin_notify_users": "111, 222"}, follow_redirects=False)
    assert r.status_code == 303
    from app.services.settings import get_admin_notify_users
    assert await get_admin_notify_users(session) == [111, 222]
