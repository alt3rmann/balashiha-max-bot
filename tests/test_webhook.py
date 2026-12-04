import pytest

# Official header per dev.max.ru docs: MAX sends the subscription `secret`
# back as X-Max-Bot-Api-Secret on every webhook request.
SECRET_HEADERS = {"X-Max-Bot-Api-Secret": "test-secret"}
LEGACY_HEADERS = {"X-Max-Webhook-Secret": "test-secret"}


def _update(update_id="u-1", text="/help"):
    return {
        "update_id": update_id,
        "update_type": "message_created",
        "message": {
            "sender": {"user_id": 123, "username": "tester"},
            "body": {"text": text},
        },
    }


@pytest.mark.asyncio
async def test_health(client):
    resp = await client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


@pytest.mark.asyncio
async def test_webhook_rejects_bad_secret(client):
    resp = await client.post(
        "/webhook/max", json=_update(), headers={"X-Max-Bot-Api-Secret": "wrong"}
    )
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_webhook_rejects_missing_secret(client):
    resp = await client.post("/webhook/max", json=_update())
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_webhook_rejects_legacy_header_name(client):
    """Old X-Max-Webhook-Secret header is not a substitute for the official one."""
    resp = await client.post("/webhook/max", json=_update(), headers=LEGACY_HEADERS)
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_webhook_production_fails_closed_without_secret(client, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "max_webhook_secret", "")
    resp = await client.post("/webhook/max", json=_update(), headers=SECRET_HEADERS)
    assert resp.status_code == 503


@pytest.mark.asyncio
async def test_webhook_accepts_and_dedupes(client):
    resp = await client.post("/webhook/max", json=_update(), headers=SECRET_HEADERS)
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"

    dup = await client.post("/webhook/max", json=_update(), headers=SECRET_HEADERS)
    assert dup.status_code == 200
    assert dup.json()["status"] == "duplicate"


@pytest.mark.asyncio
async def test_webhook_requires_update_id(client):
    bad = {"update_type": "message_created", "message": {"sender": {"user_id": 1}}}
    resp = await client.post("/webhook/max", json=bad, headers=SECRET_HEADERS)
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_webhook_rejects_non_object_body(client):
    resp = await client.post("/webhook/max", json=[1, 2], headers=SECRET_HEADERS)
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_webhook_events_command(client, seed_event):
    upd = _update(update_id="u-2", text="/events")
    resp = await client.post("/webhook/max", json=upd, headers=SECRET_HEADERS)
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


@pytest.mark.asyncio
async def test_inbox_rows_marked_processed(client, session):
    from sqlalchemy import select

    from app.models import InboxEvent

    resp = await client.post("/webhook/max", json=_update("u-9"), headers=SECRET_HEADERS)
    assert resp.status_code == 200
    row = (
        await session.execute(select(InboxEvent).where(InboxEvent.update_id == "u-9"))
    ).scalar_one()
    assert row.processed_at is not None
    assert row.attempts == 0


@pytest.mark.asyncio
async def test_inbox_failed_row_is_retryable(session, monkeypatch):
    """A failing handler must not lose the event: row keeps pending with error,
    and a later process_pending pass succeeds without re-delivery."""
    import app.bot

    from app.models import InboxEvent
    from app.services import inbox

    payload = _update("u-retry")
    assert await inbox.record_inbox(session, "u-retry", "message_created", payload)

    async def boom(*a, **kw):
        raise RuntimeError("handler exploded")

    monkeypatch.setattr(app.bot, "handle_update", boom)

    # First pass fails -> attempts incremented, still pending, error recorded
    row = await session.get(InboxEvent, "u-retry")
    assert await inbox.process_one(session, row) is False
    row = await session.get(InboxEvent, "u-retry")
    assert row.processed_at is None
    assert row.attempts == 1
    assert "handler exploded" in row.last_error

    monkeypatch.undo()

    # Malformed stored payload also stays retryable, not lost
    session.add(InboxEvent(update_id="u-bad", update_type="x", payload="not-json"))
    await session.commit()
    stats = await inbox.process_pending(session)
    bad = await session.get(InboxEvent, "u-bad")
    assert bad.processed_at is None
    assert bad.attempts == 1
    assert bad.last_error

    # Good row eventually processes (client=None is fine: handler tolerates it)
    assert stats["processed"] >= 1
    row = await session.get(InboxEvent, "u-retry")
    assert row.processed_at is not None
    assert row.last_error is None
