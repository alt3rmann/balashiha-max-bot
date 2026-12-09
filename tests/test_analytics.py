"""Daily analytics aggregation tests."""

import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app.models import InboxEvent
from app.services.analytics import daily_stats, totals

MSK = ZoneInfo("Europe/Moscow")


def _row(update_type: str, payload: dict, when: datetime) -> InboxEvent:
    row = InboxEvent(
        update_id=f"u{when.timestamp()}{update_type}{len(payload)}",
        update_type=update_type,
        payload=json.dumps(payload, ensure_ascii=False),
        received_at=when,
        processed_at=when,
    )
    return row


def _cb(uid: int) -> dict:
    return {"callback": {"user": {"user_id": uid}, "payload": "ev:list:0"}}


def _msg(uid: int, text: str) -> dict:
    return {"message": {"sender": {"user_id": uid}, "text": text}}


def _started(uid: int) -> dict:
    return {"user": {"user_id": uid}}


async def test_daily_stats_groups_and_counts(session):
    now = datetime.now(timezone.utc).astimezone(MSK)
    today_noon = now.replace(hour=12, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    yesterday = today_noon - timedelta(days=1)

    rows = [
        # yesterday: new user starts, clicks twice
        _row("bot_started", _started(111), yesterday),
        _row("message_callback", _cb(111), yesterday + timedelta(minutes=2)),
        _row("message_callback", _cb(111), yesterday + timedelta(minutes=5)),
        # today: same user returns, clicks and asks a text question; a second user clicks
        _row("message_callback", _cb(111), today_noon),
        _row("message_created", _msg(111, "а что где?"), today_noon + timedelta(minutes=1)),
        _row("message_created", _msg(222, "/start"), today_noon + timedelta(minutes=3)),
        _row("message_callback", _cb(222), today_noon + timedelta(minutes=4)),
    ]
    for r in rows:
        r.update_id += str(r.received_at.timestamp()) + str(len(rows))
    session.add_all(rows)
    await session.commit()

    stats = await daily_stats(session, days=3)
    by_iso = {s.iso: s for s in stats}
    today_iso = now.date().isoformat()
    y_iso = (now.date() - timedelta(days=1)).isoformat()

    t = by_iso[today_iso]
    assert sorted(t.users) == [111, 222]
    assert t.clicks == 2
    assert t.texts == 1
    assert t.returning == 1  # user 111 was first seen yesterday
    assert t.sessions == 2  # one per user
    # actions: clicks + texts + commands = 2+1+1 = 4
    assert t.actions == 4

    y = by_iso[y_iso]
    assert sorted(y.users) == [111]
    assert y.starts == 1
    assert y.clicks == 2
    assert y.returning == 0
    assert y.sessions == 1

    tot = totals(stats)
    assert tot["users"] == 2
    assert tot["starts"] == 1
    assert tot["clicks"] == 4


async def test_session_splitting_on_gap(session):
    now = datetime.now(timezone.utc).astimezone(MSK)
    base = now.replace(hour=10, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    rows = [
        _row("message_callback", _cb(111), base),
        # 40 minutes later — a new session (gap > 30 min)
        _row("message_callback", _cb(111), base + timedelta(minutes=40)),
    ]
    for i, r in enumerate(rows):
        r.update_id = f"gap{i}"
    session.add_all(rows)
    await session.commit()

    stats = await daily_stats(session, days=1)
    assert stats[0].sessions == 2
    assert stats[0].clicks == 2


async def test_bot_identity_excluded(session):
    now = datetime.now(timezone.utc)
    row = _row("message_callback", _cb(599851426), now)  # the bot itself
    row.update_id = "self"
    session.add(row)
    await session.commit()

    stats = await daily_stats(session, days=1)
    assert stats[0].users == set()
    assert stats[0].clicks == 0
