"""Hybrid navigation model: section transitions append a NEW message at the
bottom of the chat; feeds, filter pickers, favorites and state toggles keep
editing the tapped message in place. Covers reply modes of _callback_reply
and the transport split in handle_update."""

import pytest

from app.bot.handler import _callback_reply, handle_update
from app.models import User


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


def _cb_update(payload, user_id=42, callback_id="cb-1"):
    return {
        "update_type": "message_callback",
        "callback": {"callback_id": callback_id, "payload": payload,
                     "user": {"user_id": user_id, "first_name": "Тест"}},
        "message": {"body": {"text": "старый текст"}},
    }


async def _user(session, uid=42):
    user = User(max_user_id=uid, first_name="Тест")
    session.add(user)
    await session.commit()
    return user


async def _mode(session, user, payload):
    *_, mode = await _callback_reply(session, {"payload": payload}, user)
    return mode


# ---------- reply modes: append ----------

@pytest.mark.parametrize("payload", [
    "menu",
    "help",
    "comp",
    "comp:role:p",
    "comp:role:z",
    "mass",
    "mass:sched",
    "mass:sched:parks",
    "mass:sched:grounds",
    "mass:sched:ice",
    "mass:events",
    "mass:long",
    "sub:menu",
    "sub:list",
])
async def test_section_navigation_is_append(session, payload):
    user = await _user(session)
    assert await _mode(session, user, payload) == "append"


async def test_mass_loc_is_append(session):
    """mass:loc:<blk>:<idx> — the venue schedule opens as a new message."""
    from datetime import datetime, timedelta, timezone
    from app.models import Event
    session.add(Event(
        external_id="loc-1", source="admin", title="Зарядка", event_type="mass",
        block="parks", category="зарядка", location="Парк Победы",
        starts_at=datetime.now(timezone.utc) + timedelta(days=1),
    ))
    await session.commit()
    user = await _user(session)
    note, text, att, mode = await _callback_reply(session, {"payload": "mass:loc:p:0"}, user)
    assert mode == "append"
    assert text is not None


async def test_info_pages_are_append(session):
    from app.services.pages import seed_info_pages
    await seed_info_pages(session)
    user = await _user(session)
    assert await _mode(session, user, "pg:gto") == "append"
    assert await _mode(session, user, "pg:ice-arena:ice") == "append"
    assert await _mode(session, user, "mass:gto") == "append"


async def test_event_card_is_append(session, seed_event):
    from app.services import event_ref
    user = await _user(session)
    note, text, att, mode = await _callback_reply(
        session, {"payload": f"ev:view:{event_ref(seed_event)}"}, user)
    assert mode == "append"
    assert seed_event.title in text


# ---------- reply modes: edit ----------

@pytest.mark.parametrize("payload", [
    "ev:list:0",
    "ev:list:5",
    "ev:fl:-1:a:x:0",
    "ev:fcat:-1:a:x:0",
    "ev:fper:-1:a:x:0",
    "ev:fage:-1:a:x:0",
    "fav:list:0",
    "sub:cat:0",
    "noop",
])
async def test_feeds_pickers_and_toggles_are_edit(session, payload):
    user = await _user(session)
    assert await _mode(session, user, payload) == "edit"


async def test_card_actions_are_edit(session, seed_event):
    from app.services import event_ref
    ref = event_ref(seed_event)
    user = await _user(session)
    assert await _mode(session, user, f"ev:fav:{ref}") == "edit"
    assert await _mode(session, user, f"ev:unfav:{ref}") == "edit"
    assert await _mode(session, user, f"ev:rem:{ref}") == "edit"


async def test_occrem_is_edit(session):
    from datetime import datetime, timedelta, timezone
    from app.models import Event
    from app.services.recurrence import generate_occurrences
    ev = Event(
        external_id="occ-1", source="admin", title="Зарядка", event_type="mass",
        block="parks", category="зарядка", location="Парк Победы",
        starts_at=datetime.now(timezone.utc) + timedelta(days=1),
        recurrence_kind="weekly", recurrence_days="mon",
    )
    session.add(ev)
    await session.commit()
    await session.refresh(ev)
    await generate_occurrences(session, ev)
    from sqlalchemy import select
    from app.models import EventOccurrence
    occ = (await session.execute(
        select(EventOccurrence).where(EventOccurrence.event_id == ev.id)
    )).scalars().first()
    user = await _user(session)
    assert await _mode(session, user, f"occrem:{occ.id.hex}") == "edit"


async def test_pg_sub_is_edit(session):
    from app.services.pages import seed_info_pages
    await seed_info_pages(session)
    user = await _user(session)
    assert await _mode(session, user, "pg:sub:ice-red-machine:ice") == "edit"


# ---------- transport ----------

async def test_transport_append_sends_new_message_and_answers_without_message(session):
    """Append mode: answer_callback carries NO message payload (the tapped
    message keeps its content) and the screen goes out via send_message."""
    client = FakeClient()
    await handle_update(session, _cb_update("menu"), client)
    assert len(client.answered) == 1
    assert client.answered[0]["message"] is None
    assert len(client.sent) == 1
    assert client.sent[0]["user_id"] == 42
    assert "Привет" in client.sent[0]["text"]
    assert client.sent[0]["attachments"][0]["type"] == "inline_keyboard"


async def test_transport_edit_edits_in_place_and_never_sends(session, seed_event):
    """Edit mode: answer_callback carries the message; send_message is not used."""
    client = FakeClient()
    await handle_update(session, _cb_update("ev:list:0"), client)
    assert len(client.answered) == 1
    assert client.answered[0]["message"] is not None
    assert client.answered[0]["message"]["text"].startswith("📅")
    assert client.sent == []


async def test_transport_notification_only_neither_edits_nor_sends(session):
    """noop: no screen at all — the callback is answered with empty body."""
    client = FakeClient()
    await handle_update(session, _cb_update("noop"), client)
    assert len(client.answered) == 1
    assert client.answered[0]["message"] is None
    assert client.sent == []


async def test_transport_append_keeps_notification_toast(session):
    """When a notification exists on an append transition, it still rides in
    answer_callback as the toast."""
    from datetime import datetime, timedelta, timezone
    from app.models import Event
    ev = Event(
        external_id="tr-1", source="admin", title="Зарядка", event_type="mass",
        block="parks", category="зарядка", location="Парк Победы",
        starts_at=datetime.now(timezone.utc) + timedelta(days=1),
    )
    session.add(ev)
    await session.commit()
    client = FakeClient()
    await handle_update(session, _cb_update("mass:loc:p:0"), client)
    assert client.answered[0]["message"] is None
    assert len(client.sent) == 1
    assert "Парк Победы" in client.sent[0]["text"]
