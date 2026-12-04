"""UI layer tests: keyboard rendering, payload parsing, callback dispatch."""

import pytest
from sqlalchemy import select

from app.bot import handler, ui
from app.models import Event


class FakeClient:
    """Captures send_message / answer_callback calls instead of hitting MAX."""

    def __init__(self):
        self.token = "fake"
        self.sent = []
        self.answered = []

    async def send_message(self, user_id=None, chat_id=None, text="", **extra):
        self.sent.append({"user_id": user_id, "text": text, **extra})
        return {"ok": True}

    async def answer_callback(self, callback_id, text=None, message=None):
        self.answered.append({"callback_id": callback_id, "notification": text, "message": message})
        return {"ok": True}


def _callback_update(payload, user_id=42, callback_id="cb-1"):
    return {
        "update_type": "message_callback",
        "callback": {
            "callback_id": callback_id,
            "payload": payload,
            "user": {"user_id": user_id, "first_name": "Тест"},
        },
        "message": {"body": {"text": "старый текст"}},
    }


# ---------- rendering ----------

def test_keyboard_shape():
    att = ui.keyboard([ui.cb("A", "menu"), ui.cb("B", "help")])
    assert att[0]["type"] == "inline_keyboard"
    rows = att[0]["payload"]["buttons"]
    assert rows == [[{"type": "callback", "text": "A", "payload": "menu"},
                     {"type": "callback", "text": "B", "payload": "help"}]]


def test_main_menu_buttons():
    text, att = ui.main_menu()
    assert "Привет" in text
    payloads = [b["payload"] for row in att[0]["payload"]["buttons"] for b in row]
    assert payloads == ["ev:list:0", "fav:list:0", "sub:menu", "help"]


def test_parse_payload():
    assert ui.parse_payload("menu") == ("menu", None)
    assert ui.parse_payload("ev:view:1a2b3c") == ("ev:view", "1a2b3c")
    assert ui.parse_payload("sub:cat:12") == ("sub:cat", "12")
    assert ui.parse_payload("sub:menu") == ("sub:menu", None)
    assert ui.parse_payload(None) == ("", None)
    assert ui.parse_payload("") == ("", None)


def test_fmt_dt_msk(session):
    from datetime import datetime, timezone
    dt = datetime(2026, 6, 1, 9, 0, tzinfo=timezone.utc)
    assert ui.fmt_dt(dt) == "01.06 12:00"  # UTC -> +3 Moscow
    naive = datetime(2026, 6, 1, 9, 0)  # naive treated as UTC
    assert ui.fmt_dt(naive) == "01.06 12:00"


async def test_events_list_view_buttons(seed_event):
    events = [seed_event]
    text, att = ui.events_list_view(events, 0, has_more=False)
    ref = events[0] and __import__("app.services", fromlist=["event_ref"]).event_ref(seed_event)
    assert "Афиша" in text
    assert "1. " in text
    rows = att[0]["payload"]["buttons"]
    row0 = [b["payload"] for b in rows[0]]
    assert row0 == [f"ev:fav:{ref}", f"ev:rem:{ref}", f"ev:view:{ref}"]
    # nav row: menu only (no paging when single page)
    assert [b["payload"] for b in rows[-1]] == ["menu"]


async def test_events_list_pagination(session):
    from app.models import Event as Ev
    from datetime import datetime, timedelta, timezone
    for i in range(7):
        session.add(Ev(
            external_id=f"p{i}", title=f"Событие {i}",
            starts_at=datetime.now(timezone.utc) + timedelta(days=i + 1),
        ))
    await session.commit()
    events = (await session.execute(select(Ev).order_by(Ev.starts_at))).scalars().all()

    text, att = ui.events_list_view(events[:5], 0, has_more=True)
    nav = [b["payload"] for b in att[0]["payload"]["buttons"][-1]]
    assert "ev:list:5" in nav and "menu" in nav

    text2, att2 = ui.events_list_view(events[5:], 5, has_more=False)
    nav2 = [b["payload"] for b in att2[0]["payload"]["buttons"][-1]]
    assert "ev:list:0" in nav2  # ◀️ back to first page
    assert "6. " in text2


async def test_event_card(seed_event):
    text, att = ui.event_card(seed_event)
    assert seed_event.title in text
    assert "Бесплатно" in text
    payloads = [b["payload"] for row in att[0]["payload"]["buttons"] for b in row]
    ref = __import__("app.services", fromlist=["event_ref"]).event_ref(seed_event)
    assert f"ev:fav:{ref}" in payloads
    assert "ev:list:0" in payloads


# ---------- handler dispatch ----------

async def test_bot_started_sends_menu(session):
    client = FakeClient()
    upd = {"update_type": "bot_started", "user": {"user_id": 7, "username": "u"}}
    await handler.handle_update(session, upd, client)
    assert len(client.sent) == 1
    msg = client.sent[0]
    assert msg["user_id"] == 7
    assert msg["attachments"][0]["type"] == "inline_keyboard"


async def test_start_command_sends_keyboard(session):
    client = FakeClient()
    upd = {
        "update_type": "message_created",
        "message": {"sender": {"user_id": 8}, "body": {"text": "/start"}},
    }
    await handler.handle_update(session, upd, client)
    att = client.sent[0]["attachments"]
    assert att[0]["type"] == "inline_keyboard"


async def test_callback_list_edits_message(session, seed_event):
    client = FakeClient()
    await handler.handle_update(session, _callback_update("ev:list:0"), client)
    ans = client.answered[0]
    assert ans["callback_id"] == "cb-1"
    assert ans["notification"] is None
    assert ans["message"]["text"].startswith("📅")
    rows = ans["message"]["attachments"][0]["payload"]["buttons"]
    assert any(b["payload"].startswith("ev:view:") for row in rows for b in row)


async def test_callback_view_card(session, seed_event):
    from app.services import event_ref
    client = FakeClient()
    await handler.handle_update(session, _callback_update(f"ev:view:{event_ref(seed_event)}"), client)
    msg = client.answered[0]["message"]
    assert seed_event.title in msg["text"]


async def test_callback_fav_notifies_and_persists(session, seed_event):
    from app.models import Favorite, User
    from app.services import event_ref
    client = FakeClient()
    await handler.handle_update(session, _callback_update(f"ev:fav:{event_ref(seed_event)}"), client)
    ans = client.answered[0]
    assert ans["notification"] == "Добавлено в избранное ⭐"
    assert ans["message"] is None
    favs = (await session.execute(select(Favorite))).scalars().all()
    assert len(favs) == 1
    # user was created from callback.user
    assert (await session.execute(select(User))).scalar_one().max_user_id == 42


async def test_callback_rem_notifies(session, seed_event):
    from app.models import Reminder
    from app.services import event_ref
    client = FakeClient()
    await handler.handle_update(session, _callback_update(f"ev:rem:{event_ref(seed_event)}"), client)
    assert client.answered[0]["notification"] == "Напомним за день до начала ⏰"
    assert (await session.execute(select(Reminder))).scalar_one().status.value == "pending"


async def test_callback_subscribe_by_category_index(session, seed_event):
    client = FakeClient()
    await handler.handle_update(session, _callback_update("sub:menu"), client)
    menu_msg = client.answered[-1]["message"]
    assert "спорт" in menu_msg["text"] or "категор" in menu_msg["text"]

    await handler.handle_update(session, _callback_update("sub:cat:0"), client)
    assert "Подписан на «спорт»" in client.answered[-1]["notification"]

    await handler.handle_update(session, _callback_update("sub:list"), client)
    assert "спорт" in client.answered[-1]["message"]["text"]


async def test_callback_unknown_payload(session):
    client = FakeClient()
    await handler.handle_update(session, _callback_update("zz:what:1"), client)
    assert "устарела" in client.answered[0]["notification"]


async def test_callback_help(session):
    client = FakeClient()
    await handler.handle_update(session, _callback_update("help"), client)
    assert "/report" in client.answered[0]["message"]["text"]
