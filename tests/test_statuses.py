"""Phase 1: event life-cycle statuses (model, init_db backfill, visibility,
transitions, auto-archive)."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models import Event, EventStatus


def _ev(ext: str, status: EventStatus | None = None, *, days: float = 2, **kw) -> Event:
    fields = dict(
        source="admin", external_id=ext, title=f"T-{ext}",
        starts_at=datetime.now(timezone.utc) + timedelta(days=days),
    )
    fields.update(kw)
    if status is not None:
        fields["status"] = status
    return Event(**fields)


# ---------------- 1.1 model + init_db ----------------

async def test_event_has_status_default_announced(session):
    ev = _ev("x1")
    session.add(ev)
    await session.commit()
    assert ev.status == EventStatus.announced


async def test_status_enum_values():
    assert [s.value for s in EventStatus] == [
        "draft", "announced", "registration", "ongoing", "results", "archive", "cancelled",
    ]


LEGACY_DDL = """
CREATE TABLE events (
    id VARCHAR(36) PRIMARY KEY,
    source VARCHAR(50), external_id VARCHAR(255), title VARCHAR(500),
    starts_at DATETIME, is_active BOOLEAN, is_cancelled BOOLEAN NOT NULL DEFAULT 0,
    deleted_at DATETIME, updated_at DATETIME
)
"""


async def test_init_db_backfills_status_and_is_idempotent(tmp_path):
    from app.db import init_db

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'legacy.db'}")
    async with engine.begin() as conn:
        await conn.execute(text(LEGACY_DDL))
        for i, (active, cancelled) in enumerate([(1, 0), (0, 0), (0, 1), (1, 1)]):
            await conn.execute(text(
                "INSERT INTO events (id, source, external_id, title, starts_at, is_active, is_cancelled)"
                f" VALUES ('id-{i}', 'admin', 'e{i}', 't', '2030-01-01 10:00:00', {active}, {cancelled})"
            ))
    await init_db(engine)
    await init_db(engine)  # second run must be a no-op, not an error
    async with engine.connect() as conn:
        rows = dict((await conn.execute(text("SELECT external_id, status FROM events"))).all())
        idx = (await conn.execute(text(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='ix_events_status'"
        ))).all()
    assert rows == {"e0": "announced", "e1": "draft", "e2": "cancelled", "e3": "cancelled"}
    assert idx
    await engine.dispose()


async def test_init_db_backfill_does_not_override_existing_status(tmp_path):
    from app.db import init_db

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'new.db'}")
    await init_db(engine)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as s:
        s.add(_ev("keep", EventStatus.results, is_active=False))
        await s.commit()
    await init_db(engine)
    async with maker() as s:
        ev = (await s.execute(select(Event))).scalar_one()
        assert ev.status == EventStatus.results
    await engine.dispose()


# ---------------- 1.2 visibility ----------------

ALL = list(EventStatus)
VISIBLE = {EventStatus.announced, EventStatus.registration, EventStatus.ongoing}


async def _seed_all_statuses(session, category="футбол"):
    for st in ALL:
        session.add(_ev(f"s-{st.value}", st, category=category, title=f"ev-{st.value}"))
    session.add(_ev("trashed", EventStatus.announced, category=category, title="ev-trashed",
                    deleted_at=datetime.now(timezone.utc)))
    await session.commit()


async def test_visible_statuses_constant():
    from app.services.events import VISIBLE_STATUSES
    assert tuple(VISIBLE_STATUSES) == ("announced", "registration", "ongoing")


async def test_list_events_filtered_shows_only_visible_statuses(session):
    from app.services import count_events_filtered, list_events_filtered
    await _seed_all_statuses(session)
    rows = await list_events_filtered(session, limit=50)
    assert {e.status for e in rows} == VISIBLE
    assert all(e.deleted_at is None for e in rows)
    assert await count_events_filtered(session) == 3
    # python-side filtering branch (text/age) applies the same rule
    rows = await list_events_filtered(session, text="ev-", limit=50)
    assert {e.status for e in rows} == VISIBLE
    assert await count_events_filtered(session, text="ev-") == 3


async def test_visibility_ignores_stale_is_active(session):
    """status is the source of truth: a draft with is_active=True stays hidden."""
    from app.services import list_events_filtered
    session.add(_ev("d", EventStatus.draft, is_active=True))
    session.add(_ev("a", EventStatus.announced, is_active=False))
    await session.commit()
    rows = await list_events_filtered(session, limit=50)
    assert [e.external_id for e in rows] == ["a"]


async def test_list_categories_only_from_visible(session):
    from app.services import list_categories
    session.add(_ev("c1", EventStatus.draft, category="самбо"))
    session.add(_ev("c2", EventStatus.cancelled, category="бокс"))
    session.add(_ev("c3", EventStatus.archive, category="хоккей"))
    session.add(_ev("c4", EventStatus.registration, category="бег"))
    session.add(_ev("c5", EventStatus.announced, category="плавание",
                    deleted_at=datetime.now(timezone.utc)))
    await session.commit()
    assert await list_categories(session) == ["бег"]


async def _subscriber(session, mid, category=None):
    from app.services import add_subscription, get_or_create_user
    user = await get_or_create_user(session, max_user_id=mid)
    await add_subscription(session, user, category)
    return user


@pytest.mark.parametrize("status", [EventStatus.draft, EventStatus.archive])
async def test_event_audience_empty_for_hidden_events(session, status):
    from app.services.broadcast import event_audience
    await _subscriber(session, 5001)
    ev = _ev("aud", status, category="футбол")
    session.add(ev)
    await session.commit()
    assert await event_audience(session, ev) == []


async def test_event_audience_matches_visible_event(session):
    from app.services.broadcast import event_audience
    await _subscriber(session, 5002)
    ev = _ev("aud2", EventStatus.registration, category="футбол")
    session.add(ev)
    await session.commit()
    assert [u.max_user_id for u in await event_audience(session, ev)] == [5002]


async def test_event_audience_cancel_notice_reaches_cancelled_event(session):
    """The admin 'notify cancel' button runs after the status flip, so the
    cancel broadcast must still find the audience of a cancelled event."""
    from app.services.broadcast import event_audience
    await _subscriber(session, 5003)
    ev = _ev("aud3", EventStatus.cancelled, category="футбол")
    session.add(ev)
    await session.commit()
    assert await event_audience(session, ev) == []
    users = await event_audience(session, ev, kind="cancel")
    assert [u.max_user_id for u in users] == [5003]


async def test_notify_new_events_skips_hidden_statuses(session):
    from app.services.broadcast import notify_new_events
    await _subscriber(session, 5004)
    sent = []

    class FakeClient:
        token = "x"

        async def send_message(self, user_id=None, text=None, **kw):
            sent.append((user_id, text))

    draft = _ev("n1", EventStatus.draft, is_active=True)
    visible = _ev("n2", EventStatus.announced)
    session.add_all([draft, visible])
    await session.commit()
    stats = await notify_new_events(session, FakeClient(), [draft.id, visible.id])
    assert stats["events"] == 1 and len(sent) == 1


async def test_upsert_syncs_status_from_publish_flag(session):
    from app.schemas import EventIn
    from app.services import upsert_events
    base = {"title": "imp", "starts_at": datetime.now(timezone.utc) + timedelta(days=3)}
    await upsert_events(session, [EventIn(external_id="i1", is_active=True, **base),
                                  EventIn(external_id="i2", is_active=False, **base)])
    rows = {e.external_id: e for e in (await session.execute(select(Event))).scalars()}
    assert rows["i1"].status == EventStatus.announced
    assert rows["i2"].status == EventStatus.draft
    # an admin-set life-cycle status survives a re-import
    rows["i1"].status = EventStatus.registration
    await session.commit()
    await upsert_events(session, [EventIn(external_id="i1", is_active=True, **base),
                                  EventIn(external_id="i2", is_active=True, **base)])
    await session.refresh(rows["i1"]); await session.refresh(rows["i2"])
    assert rows["i1"].status == EventStatus.registration
    assert rows["i2"].status == EventStatus.announced


async def test_bot_card_hides_draft(session):
    from app.bot.handler import _event_card_reply
    from app.services import event_ref, get_or_create_user
    user = await get_or_create_user(session, max_user_id=6001)
    draft = _ev("card-d", EventStatus.draft)
    res = _ev("card-r", EventStatus.results)
    session.add_all([draft, res])
    await session.commit()
    note, text_, _ = await _event_card_reply(session, user, event_ref(draft))
    assert note == "Событие не найдено." and text_ is None
    note, text_, _ = await _event_card_reply(session, user, event_ref(res))
    assert note is None and "T-card-r" in text_


# ---------------- 1.3 transitions + auto-archive ----------------

LEGAL = {
    ("draft", "announced"), ("draft", "cancelled"),
    ("announced", "registration"), ("announced", "cancelled"), ("announced", "archive"),
    ("announced", "draft"),  # unpublish (list toggle draft<->announced)
    ("registration", "ongoing"), ("registration", "cancelled"), ("registration", "archive"),
    ("ongoing", "results"), ("ongoing", "archive"),
    ("results", "archive"),
}


@pytest.mark.parametrize("src", [s.value for s in EventStatus])
@pytest.mark.parametrize("dst", [s.value for s in EventStatus])
async def test_transition_table(session, src, dst):
    from app.services.events import IllegalTransition, can_transition, transition_status
    ev = _ev(f"t-{src}-{dst}", EventStatus(src))
    session.add(ev)
    await session.commit()
    expected = src == dst or (src, dst) in LEGAL
    assert can_transition(src, dst) is expected
    if expected:
        await transition_status(session, ev, dst)
        assert ev.status == EventStatus(dst)
    else:
        with pytest.raises(IllegalTransition):
            await transition_status(session, ev, dst)
        assert ev.status == EventStatus(src)


async def test_transition_syncs_legacy_flags(session):
    from app.services.events import transition_status
    ev = _ev("flags", EventStatus.draft, is_active=False)
    session.add(ev)
    await session.commit()
    await transition_status(session, ev, EventStatus.announced)
    assert ev.is_active is True and ev.is_cancelled is False
    await transition_status(session, ev, EventStatus.cancelled)
    assert ev.is_active is False and ev.is_cancelled is True


async def test_transition_to_cancelled_cancels_pending_reminders(session):
    from app.models import Reminder, ReminderStatus
    from app.services import get_or_create_user, track_event
    from app.services.events import transition_status
    ev = _ev("rem", EventStatus.announced, days=5)
    session.add(ev)
    await session.commit()
    user = await get_or_create_user(session, max_user_id=7001)
    await track_event(session, user, ev)
    assert (await session.execute(select(Reminder))).scalars().all()
    await transition_status(session, ev, EventStatus.cancelled)
    rows = (await session.execute(select(Reminder))).scalars().all()
    assert rows and all(r.status == ReminderStatus.cancelled for r in rows)


async def test_auto_archive(session):
    from app.services.events import auto_archive
    now = datetime.now(timezone.utc)
    specs = {
        # (status, starts_at offset, ends_at offset) -> expected status
        "ann-old": (EventStatus.announced, -3, None, EventStatus.archive),
        "reg-old": (EventStatus.registration, -2, None, EventStatus.archive),
        "ong-old-end": (EventStatus.ongoing, -10, -1.5, EventStatus.archive),
        "ong-running": (EventStatus.ongoing, -10, 2, EventStatus.ongoing),
        "ann-recent": (EventStatus.announced, -0.5, None, EventStatus.announced),
        "ann-future": (EventStatus.announced, 3, None, EventStatus.announced),
        "res-recent": (EventStatus.results, -10, None, EventStatus.results),
        "res-old": (EventStatus.results, -31, None, EventStatus.archive),
        "draft-old": (EventStatus.draft, -60, None, EventStatus.draft),
        "canc-old": (EventStatus.cancelled, -60, None, EventStatus.cancelled),
    }
    for ext, (st, s_off, e_off, _) in specs.items():
        session.add(_ev(ext, st, days=s_off,
                        ends_at=(now + timedelta(days=e_off)) if e_off is not None else None))
    await session.commit()
    moved = await auto_archive(session, now=now)
    assert moved == 4
    rows = {e.external_id: e for e in (await session.execute(select(Event))).scalars()}
    for ext, (*_, expected) in specs.items():
        assert rows[ext].status == expected, ext
    assert rows["ann-old"].is_active is False
    assert await auto_archive(session, now=now) == 0  # idempotent
