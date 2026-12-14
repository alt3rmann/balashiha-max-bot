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
    assert "бот спортивных и физкультурно-массовых мероприятий Балашихи" in text
    payloads = [b["payload"] for row in att[0]["payload"]["buttons"] for b in row]
    assert payloads == ["comp", "mass", "fav:list:0", "help"]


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
    ref = __import__("app.services", fromlist=["event_ref"]).event_ref(seed_event)
    assert "Афиша" in text
    assert seed_event.title in text
    rows = att[0]["payload"]["buttons"]
    # compact numbered button opens the card, carrying back-state (offset 0)
    assert [b["payload"] for b in rows[0]] == [f"ev:view:{ref}:0"]
    assert rows[0][0]["text"] == "1"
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

    text, att = ui.events_list_view(events[:5], 0, has_more=True, total=7)
    nav = [b["payload"] for b in att[0]["payload"]["buttons"][-1]]
    assert "ev:list:5" in nav and "menu" in nav
    nav_texts = [b["text"] for b in att[0]["payload"]["buttons"][-1]]
    assert "1/2" in nav_texts

    text2, att2 = ui.events_list_view(events[5:], 5, has_more=False, total=7)
    nav2 = [b["payload"] for b in att2[0]["payload"]["buttons"][-1]]
    assert "ev:list:0" in nav2  # ◀️ back to first page
    assert "2/2" in [b["text"] for b in att2[0]["payload"]["buttons"][-1]]
    assert "6️⃣" in text2


async def test_event_card(seed_event):
    text, att = ui.event_card(seed_event, "-1:a:x:0")
    assert seed_event.title in text
    assert "Бесплатно" in text
    payloads = [b["payload"] for row in att[0]["payload"]["buttons"] for b in row]
    ref = __import__("app.services", fromlist=["event_ref"]).event_ref(seed_event)
    assert f"ev:fav:{ref}:-1:a:x:0" in payloads
    assert "ev:fl:-1:a:x:0" in payloads  # back keeps filter + offset


async def test_event_card_favorite_toggle(seed_event):
    _, att = ui.event_card(seed_event, "0", is_favorite=True)
    payloads = [b["payload"] for row in att[0]["payload"]["buttons"] for b in row]
    ref = __import__("app.services", fromlist=["event_ref"]).event_ref(seed_event)
    assert f"ev:unfav:{ref}:0" in payloads
    assert "ev:list:0" in payloads  # plain-offset back → legacy list


async def test_card_payloads_fit_64(seed_event):
    st = ui.FilterState(cat=12, per="m", age="s", offset=995)
    ref = __import__("app.services", fromlist=["event_ref"]).event_ref(seed_event)
    assert len(st.view_payload(ref)) <= 64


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
    msg = client.screens[-1]
    assert seed_event.title in msg["text"]


async def test_callback_fav_notifies_and_persists(session, seed_event):
    from app.models import Favorite, User
    from app.services import event_ref
    client = FakeClient()
    await handler.handle_update(session, _callback_update(f"ev:fav:{event_ref(seed_event)}"), client)
    ans = client.answered[0]
    assert ans["notification"] == "Отслеживаю — напомню перед началом 🔔"
    # card re-rendered: now offers 💔 remove
    payloads = [b["payload"] for row in ans["message"]["attachments"][0]["payload"]["buttons"] for b in row]
    assert f"ev:unfav:{event_ref(seed_event)}" in payloads
    favs = (await session.execute(select(Favorite))).scalars().all()
    assert len(favs) == 1
    # user was created from callback.user
    assert (await session.execute(select(User))).scalar_one().max_user_id == 42


async def test_callback_unfav_removes(session, seed_event):
    from app.models import Favorite
    from app.services import event_ref
    client = FakeClient()
    ref = event_ref(seed_event)
    await handler.handle_update(session, _callback_update(f"ev:fav:{ref}:fav:0"), client)
    await handler.handle_update(session, _callback_update(f"ev:unfav:{ref}:fav:0"), client)
    ans = client.answered[-1]
    assert ans["notification"] == "Больше не отслеживается 🔕"
    payloads = [b["payload"] for row in ans["message"]["attachments"][0]["payload"]["buttons"] for b in row]
    assert f"ev:fav:{ref}:fav:0" in payloads
    assert "fav:list:0" in payloads  # back → favorites page
    assert (await session.execute(select(Favorite))).scalars().all() == []


async def test_callback_rem_notifies(session, seed_event):
    from app.models import Reminder
    from app.services import event_ref
    client = FakeClient()
    await handler.handle_update(session, _callback_update(f"ev:rem:{event_ref(seed_event)}"), client)
    assert client.answered[0]["notification"] == "Отслеживаю — напомню перед началом 🔔"
    card = client.answered[0]["message"]
    payloads = [b["payload"] for row in card["attachments"][0]["payload"]["buttons"] for b in row]
    assert any(p.startswith("ev:unfav:") for p in payloads)
    rows = (await session.execute(select(Reminder))).scalars().all()
    assert len(rows) >= 1 and all(r.status.value == "pending" for r in rows)
    # second tap: idempotent — no new reminders
    await handler.handle_update(session, _callback_update(f"ev:rem:{event_ref(seed_event)}"), client)
    assert client.answered[-1]["notification"] == "Уже отслеживается 🔔"
    assert len((await session.execute(select(Reminder))).scalars().all()) == len(rows)


async def test_callback_view_back_keeps_filter(session, seed_event):
    from app.services import event_ref
    client = FakeClient()
    ref = event_ref(seed_event)
    await handler.handle_update(session, _callback_update(f"ev:view:{ref}:2:w:k:10"), client)
    card = client.screens[-1]
    payloads = [b["payload"] for row in card["attachments"][0]["payload"]["buttons"] for b in row]
    assert "ev:fl:2:w:k:10" in payloads  # ◀️ back to filtered page

    await handler.handle_update(session, _callback_update("ev:fl:2:w:k:10"), client)
    lst = client.answered[-1]["message"]
    assert lst["text"].startswith("📅 Афиша")


async def test_callback_subscribe_by_category_index(session, seed_event):
    client = FakeClient()
    await handler.handle_update(session, _callback_update("sub:menu"), client)
    menu_msg = client.screens[-1]
    assert "Подписки" in menu_msg["text"]
    # the seed category is offered as a subscribe button
    buttons = [b for row in menu_msg["attachments"][0]["payload"]["buttons"] for b in row]
    assert any(b["text"] == "🔔 спорт" for b in buttons)

    await handler.handle_update(session, _callback_update("sub:cat:0"), client)
    assert "Подписан на «спорт»" in client.answered[-1]["notification"]
    # menu re-rendered: the subscription now shows as a 🔕 unsubscribe button
    menu_msg = client.answered[-1]["message"]
    buttons = [b for row in menu_msg["attachments"][0]["payload"]["buttons"] for b in row]
    assert any(b["text"] == "🔕 спорт" for b in buttons)
    assert not any(b["text"] == "🔔 спорт" for b in buttons)

    # unsubscribe flow removes it again
    await handler.handle_update(session, _callback_update("sub:unsub:0"), client)
    assert "Отписался" in client.answered[-1]["notification"]
    menu_msg = client.answered[-1]["message"]
    buttons = [b for row in menu_msg["attachments"][0]["payload"]["buttons"] for b in row]
    assert any(b["text"] == "🔔 спорт" for b in buttons)


async def test_callback_unknown_payload(session):
    client = FakeClient()
    await handler.handle_update(session, _callback_update("zz:what:1"), client)
    assert "устарела" in client.answered[0]["notification"]


async def test_callback_help(session):
    client = FakeClient()
    await handler.handle_update(session, _callback_update("help"), client)
    assert "/report" in client.screens[-1]["text"]


async def test_callback_actor_uses_callback_user_not_bot_message_sender(session, seed_event):
    """Regression: MAX embeds the bot as message.sender in callbacks; the real
    actor is callback.user. Buttons must keep working."""
    from app.models import User
    client = FakeClient()
    upd = {
        "update_type": "message_callback",
        "callback": {
            "callback_id": "cb-bot-sender",
            "payload": "help",
            "user": {"user_id": 35423147, "first_name": "Дмитрий", "is_bot": False},
        },
        "message": {
            "sender": {"user_id": 599851426, "username": "my_sportbalashiha_bot", "is_bot": True},
            "body": {"text": "menu"},
        },
    }
    await handler.handle_update(session, upd, client)
    assert client.answered, "callback was ignored as bot echo"
    assert (await session.execute(select(User))).scalar_one().max_user_id == 35423147
