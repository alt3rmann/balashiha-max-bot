"""Analytics mart tests: compute, backfill, read_stats."""

import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app.models import InboxEvent
from app.services.analytics import backfill, compute_day, read_stats, recompute_recent

MSK = ZoneInfo("Europe/Moscow")


def _row(update_type: str, payload: dict, when: datetime, uid: str) -> InboxEvent:
    return InboxEvent(
        update_id=uid,
        update_type=update_type,
        payload=json.dumps(payload, ensure_ascii=False),
        received_at=when,
        processed_at=when,
    )


def _cb(uid: int) -> dict:
    return {"callback": {"user": {"user_id": uid}, "payload": "ev:list:0"}}


def _msg(uid: int, text: str) -> dict:
    return {"message": {"sender": {"user_id": uid}, "text": text}}


def _started(uid: int) -> dict:
    return {"user": {"user_id": uid}}


async def _seed(session):
    now = datetime.now(timezone.utc).astimezone(MSK)
    today_noon = now.replace(hour=12, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    yesterday = today_noon - timedelta(days=1)
    rows = [
        _row("bot_started", _started(111), yesterday, "a1"),
        _row("message_callback", _cb(111), yesterday + timedelta(minutes=2), "a2"),
        _row("message_callback", _cb(111), yesterday + timedelta(minutes=5), "a3"),
        _row("message_callback", _cb(111), today_noon, "a4"),
        _row("message_created", _msg(111, "а что где?"), today_noon + timedelta(minutes=1), "a5"),
        _row("message_created", _msg(222, "/start"), today_noon + timedelta(minutes=3), "a6"),
        _row("message_callback", _cb(222), today_noon + timedelta(minutes=4), "a7"),
    ]
    session.add_all(rows)
    await session.commit()
    return now


async def test_compute_and_read_mart(session):
    now = await _seed(session)
    filled = await backfill(session)
    assert filled >= 2  # yesterday + today

    stats, tot = await read_stats(session, days=3)
    by_iso = {s.iso: s for s in stats}
    today_iso = now.date().isoformat()
    y_iso = (now.date() - timedelta(days=1)).isoformat()

    t = by_iso[today_iso]
    assert t.users_count == 2
    assert t.clicks == 2
    assert t.texts == 1
    assert t.returning == 1  # user 111 first seen yesterday
    assert t.sessions == 2
    assert t.actions == 4

    y = by_iso[y_iso]
    assert y.users_count == 1
    assert y.starts == 1
    assert y.clicks == 2
    assert y.returning == 0

    assert tot["users"] == 2
    assert tot["starts"] == 1
    assert tot["clicks"] == 4


async def test_session_splitting_on_gap(session):
    now = datetime.now(timezone.utc).astimezone(MSK)
    base = now.replace(hour=10, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    session.add_all([
        _row("message_callback", _cb(111), base, "g1"),
        _row("message_callback", _cb(111), base + timedelta(minutes=40), "g2"),
    ])
    await session.commit()

    await compute_day(session, now.date().isoformat())
    stats, _ = await read_stats(session, days=1)
    assert stats[0].sessions == 2
    assert stats[0].clicks == 2


async def test_bot_identity_excluded(session):
    now = datetime.now(timezone.utc)
    session.add(_row("message_callback", _cb(599851426), now, "self"))
    await session.commit()

    await compute_day(session, now.astimezone(MSK).date().isoformat())
    stats, _ = await read_stats(session, days=1)
    assert stats[0].users_count == 0
    assert stats[0].clicks == 0


async def test_recompute_recent_updates_today(session):
    now = await _seed(session)
    today_iso = now.date().isoformat()
    updated = await recompute_recent(session)
    assert today_iso in updated

    # a new click arrives -> recompute picks it up
    session.add(_row("message_callback", _cb(111), datetime.now(timezone.utc), "late1"))
    await session.commit()
    await recompute_recent(session)
    stats, _ = await read_stats(session, days=1)
    assert stats[0].clicks == 3


async def test_read_stats_empty_is_safe(session):
    stats, tot = await read_stats(session, days=10)
    assert stats == []
    assert tot["users"] == 0
