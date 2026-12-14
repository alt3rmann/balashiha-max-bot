"""Customer complaint 2026-12: proactive messages (reminders, broadcasts,
page updates) arrived bare — the only way back to navigation was scrolling
up to the last menu message. Every proactive message must carry its own
way home: a button to the event plus «🏠 Главное меню»."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.bot import ui
from app.models import Event


class FakeClient:
    def __init__(self):
        self.sent = []
        self.token = "test-token"

    async def send_message(self, user_id=None, chat_id=None, text="", attachments=None, **kw):
        self.sent.append({"user_id": user_id, "text": text, "attachments": attachments})
        return {"ok": True}


def _buttons(attachments):
    assert attachments, "message must carry an inline keyboard"
    return [b for row in attachments[0]["payload"]["buttons"] for b in row]


def test_notify_keyboard_has_menu_button():
    att = ui.notify_keyboard(None)
    btns = _buttons(att)
    assert any(b["payload"] == "menu" for b in btns)
    assert any("меню" in b["text"].lower() for b in btns)


def test_notify_keyboard_with_event_has_event_link():
    ev = Event(
        source="admin", external_id=str(uuid.uuid4()), title="Тест",
        starts_at=datetime.now(timezone.utc) + timedelta(days=1),
    )
    ev.id = uuid.uuid4()
    att = ui.notify_keyboard(ev)
    btns = _buttons(att)
    ref = str(ev.id).replace("-", "")[:8]
    assert any(b["payload"] == f"ev:view:{ref}" for b in btns)
    assert any(b["payload"] == "menu" for b in btns)


@pytest.mark.asyncio
async def test_broadcast_deliver_attaches_keyboard(session):
    from app.models import User
    from app.services import broadcast

    user = User(max_user_id=770001, first_name="T")
    ev = Event(
        source="admin", external_id=str(uuid.uuid4()), title="Событие",
        starts_at=datetime.now(timezone.utc) + timedelta(days=1),
    )
    session.add_all([user, ev])
    await session.commit()

    client = FakeClient()
    sent, failed = await broadcast.deliver(session, client, [user], ev, "new", "текст")
    assert sent == 1 and failed == 0
    btns = _buttons(client.sent[0]["attachments"])
    assert any(b["payload"] == "menu" for b in btns)
    ref = str(ev.id).replace("-", "")[:8]
    assert any(b["payload"] == f"ev:view:{ref}" for b in btns)
