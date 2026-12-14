"""Regression test for the production outage of 2026-12-14: one poisonous
inbox row killed the whole drain loop for days.

Mechanism: process_pending iterates rows sharing one session. When a row
fails inside handle_update, the except branch does session.rollback().
Rollback expires ALL session objects unconditionally (independent of
expire_on_commit=False). The next loop iteration then reads row.update_id
BEFORE the try block in process_one — a lazy refresh on an expired object
inside async context raises MissingGreenlet synchronously, OUTSIDE the try,
so it escapes process_one, kills process_pending, and every subsequent
worker cycle dies on the same first failing row. New incoming updates pile
up unprocessed forever: the bot appears dead while the webhook keeps
accepting updates.
"""
import json

import pytest

import app.bot
from app.models import InboxEvent
from app.services import inbox


def _update(uid: str) -> dict:
    return {
        "update_type": "message_created",
        "timestamp": 1700000000000,
        "message": {
            "sender": {"user_id": 123456, "name": "T"},
            "body": {"mid": uid, "text": "привет"},
        },
    }


@pytest.mark.asyncio
async def test_failing_row_does_not_poison_following_rows(session, monkeypatch):
    """Row 1 fails in handle_update (triggers rollback). Row 2 arrives later
    and must still be processed in the SAME drain pass. Before the fix, the
    rollback expired row 2 and reading row.update_id raised MissingGreenlet
    outside the try, killing the whole loop."""
    # order matters: failing row first (earlier received_at)
    ok_payload = _update("u-survivor")
    assert await inbox.record_inbox(session, "u-boom", "message_created", _update("u-boom"))
    assert await inbox.record_inbox(session, "u-survivor", "message_created", ok_payload)

    async def boom_first(payload, *a, **kw):
        # fail only the poisonous row; the survivor must go through
        if json.loads(payload["payload"] if isinstance(payload, dict) and "payload" in payload else "{}") is None:
            pass
        raise RuntimeError("handler exploded")

    calls = {"n": 0}

    async def selective(session_arg, payload, client=None):
        calls["n"] += 1
        text = (payload.get("message") or {}).get("body", {}).get("text", "")
        mid = (payload.get("message") or {}).get("body", {}).get("mid", "")
        if mid == "u-boom":
            raise RuntimeError("handler exploded")
        # survivor: mimic a successful no-op handling

    monkeypatch.setattr(app.bot, "handle_update", selective)

    stats = await inbox.process_pending(session)

    boom_row = await session.get(InboxEvent, "u-boom")
    survivor_row = await session.get(InboxEvent, "u-survivor")
    assert boom_row.processed_at is None
    assert boom_row.attempts >= 1
    assert "handler exploded" in (boom_row.last_error or "")
    # the whole point: the survivor is processed, not collateral damage
    assert survivor_row.processed_at is not None
    assert stats["processed"] == 1
    assert stats["failed"] == 1


@pytest.mark.asyncio
async def test_process_one_never_raises_outside_try(session, monkeypatch):
    """Defense in depth: even if the row object is expired (simulate by
    expiring explicitly), process_one must not raise synchronously — worst
    case it marks the row failed and returns False."""
    assert await inbox.record_inbox(session, "u-exp", "message_created", _update("u-exp"))
    row = await session.get(InboxEvent, "u-exp")
    session.expire(row)  # force expired state, as a rollback would

    async def noop(*a, **kw):
        return None

    monkeypatch.setattr(app.bot, "handle_update", noop)
    # must not raise MissingGreenlet; either processes or fails gracefully
    result = await inbox.process_one(session, row)
    assert result in (True, False)
