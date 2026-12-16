"""Phase 3: recurring events (occurrences) — model, init_db, generation,
per-date cancel/move/restore, occurrence-scoped notifications."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models import (
    Event, EventOccurrence, Favorite, NotificationLog, OccurrenceStatus, Reminder,
    ReminderStatus, User,
)

MSK = ZoneInfo("Europe/Moscow")
# Monday 2030-06-03 12:00 MSK
NOW = datetime(2030, 6, 3, 9, 0, tzinfo=timezone.utc)


def _aware(dt):
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _series(**kw) -> Event:
    fields = dict(
        source="admin", external_id=kw.pop("ext", "s1"), title="Скандинавская ходьба",
        # Saturday 2030-06-01 18:30 MSK — the template time of day
        starts_at=datetime(2030, 6, 1, 18, 30, tzinfo=MSK).astimezone(timezone.utc),
        recurrence_kind="weekly", recurrence_days="mon,sat", duration_minutes=90,
    )
    fields.update(kw)
    return Event(**fields)


async def _occs(session, ev) -> list[EventOccurrence]:
    rows = (await session.execute(
        select(EventOccurrence).where(EventOccurrence.event_id == ev.id).order_by(EventOccurrence.starts_at)
    )).scalars()
    return list(rows)


async def _user(session, mid: int) -> User:
    u = User(max_user_id=mid, first_name=f"u{mid}")
    session.add(u)
    await session.commit()
    return u


# ---------------- 3.1 model + init_db ----------------

async def test_event_recurrence_defaults(session):
    ev = Event(source="admin", external_id="plain", title="T", starts_at=NOW)
    session.add(ev)
    await session.commit()
    assert ev.recurrence_kind == "none"
    assert ev.recurrence_days is None and ev.recurrence_until is None and ev.duration_minutes is None


async def test_occurrence_unique_per_event_start(session):
    from sqlalchemy.exc import IntegrityError
    ev = _series()
    session.add(ev)
    await session.commit()
    session.add(EventOccurrence(event_id=ev.id, starts_at=NOW))
    await session.commit()
    session.add(EventOccurrence(event_id=ev.id, starts_at=NOW))
    with pytest.raises(IntegrityError):
        await session.commit()
    await session.rollback()


LEGACY_DDL = [
    """CREATE TABLE users (id VARCHAR(36) PRIMARY KEY, max_user_id BIGINT, username VARCHAR(255),
       first_name VARCHAR(255), is_active BOOLEAN, created_at DATETIME)""",
    """CREATE TABLE events (id VARCHAR(36) PRIMARY KEY, source VARCHAR(50), external_id VARCHAR(255),
       title VARCHAR(500), starts_at DATETIME, is_active BOOLEAN, is_cancelled BOOLEAN NOT NULL DEFAULT 0,
       deleted_at DATETIME, updated_at DATETIME)""",
    """CREATE TABLE reminders (id INTEGER PRIMARY KEY, user_id VARCHAR(36), event_id VARCHAR(36),
       fire_at DATETIME, lead_minutes INTEGER NOT NULL DEFAULT 1440, status VARCHAR(9), created_at DATETIME)""",
    """CREATE TABLE notification_log (id INTEGER PRIMARY KEY, event_id VARCHAR(36), user_id VARCHAR(36),
       kind VARCHAR(20), sent_at DATETIME)""",
]


async def test_init_db_adds_recurrence_columns_idempotently(tmp_path):
    from app.db import init_db

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'legacy.db'}")
    async with engine.begin() as conn:
        for ddl in LEGACY_DDL:
            await conn.execute(text(ddl))
        await conn.execute(text(
            "INSERT INTO events (id, source, external_id, title, starts_at, is_active)"
            " VALUES ('id-0', 'admin', 'e0', 't', '2030-01-01 10:00:00', 1)"
        ))
    await init_db(engine)
    await init_db(engine)  # second run must be a no-op

    async with engine.connect() as conn:
        def cols(sync_conn, table):
            from sqlalchemy import inspect
            return {c["name"] for c in inspect(sync_conn).get_columns(table)}
        ev_cols = await conn.run_sync(cols, "events")
        rem_cols = await conn.run_sync(cols, "reminders")
        log_cols = await conn.run_sync(cols, "notification_log")
        occ_cols = await conn.run_sync(cols, "event_occurrences")
        kind = (await conn.execute(text("SELECT recurrence_kind FROM events WHERE external_id='e0'"))).scalar_one()
    assert {"recurrence_kind", "recurrence_days", "recurrence_until", "duration_minutes"} <= ev_cols
    assert "occurrence_id" in rem_cols and "occurrence_id" in log_cols
    assert {"event_id", "starts_at", "ends_at", "status", "moved_from", "note", "manual_edits"} <= occ_cols
    assert kind == "none"
    await engine.dispose()


async def test_init_db_fresh_twice(tmp_path):
    from app.db import init_db
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'fresh.db'}")
    await init_db(engine)
    await init_db(engine)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as s:
        s.add(_series())
        await s.commit()
    await engine.dispose()


# ---------------- 3.2 generation ----------------

async def test_weekly_generation_days_time_and_horizon(session):
    from app.services.recurrence import GENERATION_HORIZON_WEEKS, generate_occurrences

    ev = _series()
    session.add(ev)
    await session.commit()
    created = await generate_occurrences(session, ev, now=NOW)
    occs = await _occs(session, ev)
    assert GENERATION_HORIZON_WEEKS == 8
    assert created == len(occs) == 16  # 8 Mondays + 8 Saturdays
    local = [_aware(o.starts_at).astimezone(MSK) for o in occs]
    assert {d.weekday() for d in local} == {0, 5}
    assert sum(d.weekday() == 0 for d in local) == 8
    assert all((d.hour, d.minute) == (18, 30) for d in local)
    assert local[0].date().isoformat() == "2030-06-03"
    assert max(local).date() < (NOW.astimezone(MSK) + timedelta(weeks=8)).date()
    assert all(_aware(o.ends_at) - _aware(o.starts_at) == timedelta(minutes=90) for o in occs)
    assert all(o.status == OccurrenceStatus.scheduled for o in occs)


async def test_generation_is_idempotent(session):
    from app.services.recurrence import generate_occurrences
    ev = _series()
    session.add(ev)
    await session.commit()
    await generate_occurrences(session, ev, now=NOW)
    assert await generate_occurrences(session, ev, now=NOW) == 0
    assert len(await _occs(session, ev)) == 16


async def test_generation_starts_from_series_start_not_today(session):
    from app.services.recurrence import generate_occurrences
    ev = _series(starts_at=datetime(2030, 7, 1, 10, 0, tzinfo=MSK).astimezone(timezone.utc))
    session.add(ev)
    await session.commit()
    await generate_occurrences(session, ev, now=NOW)
    local = [_aware(o.starts_at).astimezone(MSK) for o in await _occs(session, ev)]
    assert local[0].date().isoformat() == "2030-07-01"
    assert all(d.hour == 10 for d in local)


async def test_generation_skips_past_slots_today(session):
    from app.services.recurrence import generate_occurrences
    ev = _series()
    session.add(ev)
    await session.commit()
    late = datetime(2030, 6, 3, 19, 0, tzinfo=MSK).astimezone(timezone.utc)  # after Monday 18:30
    await generate_occurrences(session, ev, now=late)
    first = _aware((await _occs(session, ev))[0].starts_at).astimezone(MSK)
    assert first.date().isoformat() == "2030-06-08"


async def test_recurrence_until_stops_generation(session):
    from app.services.recurrence import generate_occurrences
    ev = _series(recurrence_until=datetime(2030, 6, 10, tzinfo=MSK).astimezone(timezone.utc))
    session.add(ev)
    await session.commit()
    await generate_occurrences(session, ev, now=NOW)
    dates = [_aware(o.starts_at).astimezone(MSK).date().isoformat() for o in await _occs(session, ev)]
    assert dates == ["2030-06-03", "2030-06-08", "2030-06-10"]


async def test_non_weekly_generates_nothing(session):
    from app.services.recurrence import generate_occurrences
    plain = _series(ext="p", recurrence_kind="none")
    manual = _series(ext="m", recurrence_kind="manual")
    session.add_all([plain, manual])
    await session.commit()
    assert await generate_occurrences(session, plain, now=NOW) == 0
    assert await generate_occurrences(session, manual, now=NOW) == 0


async def test_regenerate_keeps_cancelled_moved_manual_and_past(session):
    from app.services.recurrence import generate_occurrences, regenerate_future

    ev = _series()
    session.add(ev)
    await session.commit()
    await generate_occurrences(session, ev, now=NOW)
    occs = await _occs(session, ev)
    occs[0].status = OccurrenceStatus.cancelled          # Mon 06-03
    occs[1].manual_edits = True                          # Sat 06-08
    past = EventOccurrence(event_id=ev.id, starts_at=NOW - timedelta(days=2))
    session.add(past)
    await session.commit()
    keep_ids = {occs[0].id, occs[1].id, past.id}

    ev.recurrence_days = "thu"  # series edited: Mondays/Saturdays go away
    await session.commit()
    await regenerate_future(session, ev, now=NOW)

    rows = await _occs(session, ev)
    ids = {o.id for o in rows}
    assert keep_ids <= ids
    others = [o for o in rows if o.id not in keep_ids]
    assert others and all(_aware(o.starts_at).astimezone(MSK).weekday() == 3 for o in others)


async def test_regenerate_keeps_unchanged_rows(session):
    """Rows still matching the schedule are not deleted+recreated (their
    reminders survive)."""
    from app.services.recurrence import generate_occurrences, regenerate_future
    ev = _series()
    session.add(ev)
    await session.commit()
    await generate_occurrences(session, ev, now=NOW)
    before = {o.id for o in await _occs(session, ev)}
    await regenerate_future(session, ev, now=NOW)
    assert {o.id for o in await _occs(session, ev)} == before


async def test_regenerate_to_none_clears_future_generated(session):
    from app.services.recurrence import generate_occurrences, regenerate_future
    ev = _series()
    session.add(ev)
    await session.commit()
    await generate_occurrences(session, ev, now=NOW)
    occs = await _occs(session, ev)
    occs[2].status = OccurrenceStatus.cancelled
    await session.commit()
    ev.recurrence_kind = "none"
    await regenerate_future(session, ev, now=NOW)
    assert [o.id for o in await _occs(session, ev)] == [occs[2].id]


async def test_moved_slot_not_regenerated(session):
    from app.services.recurrence import generate_occurrences, move_occurrence, regenerate_future
    ev = _series()
    session.add(ev)
    await session.commit()
    await generate_occurrences(session, ev, now=NOW)
    first = (await _occs(session, ev))[0]
    await move_occurrence(session, first, first.starts_at + timedelta(hours=1), "зал занят", now=NOW)
    await regenerate_future(session, ev, now=NOW)
    rows = await _occs(session, ev)
    assert len(rows) == 16  # original Monday slot is not recreated next to the moved one


async def test_set_manual_dates(session):
    from app.services.recurrence import set_manual_dates
    ev = _series(recurrence_kind="manual", recurrence_days=None)
    session.add(ev)
    await session.commit()
    d1 = datetime(2030, 6, 5, 10, 0, tzinfo=MSK).astimezone(timezone.utc)
    d2 = datetime(2030, 6, 12, 11, 0, tzinfo=MSK).astimezone(timezone.utc)
    d3 = datetime(2030, 6, 20, 12, 0, tzinfo=MSK).astimezone(timezone.utc)
    assert await set_manual_dates(session, ev, [d1, d2], now=NOW) == 2
    rows = await _occs(session, ev)
    rows[0].status = OccurrenceStatus.cancelled
    await session.commit()
    await set_manual_dates(session, ev, [d3], now=NOW)
    got = sorted(_aware(o.starts_at) for o in await _occs(session, ev))
    assert got == [d1, d3]  # d2 dropped, cancelled d1 survives, d3 added
    rows = await _occs(session, ev)
    assert all(_aware(o.ends_at) - _aware(o.starts_at) == timedelta(minutes=90) for o in rows)


async def test_repair_manual_series(session):
    """A manual series with future starts_at but zero occurrence rows (the
    form-roundtrip data loss Anna hit) gets one row materialised at starts_at;
    series that already have rows or ran their course are untouched."""
    from app.services.recurrence import repair_manual_series
    future = datetime(2030, 6, 10, 10, 0, tzinfo=MSK).astimezone(timezone.utc)
    broken = _series(ext="broken", recurrence_kind="manual", recurrence_days=None, starts_at=future)
    ok = _series(ext="ok", recurrence_kind="manual", recurrence_days=None, starts_at=future)
    session.add_all([broken, ok])
    await session.commit()
    # ok series has its own future row; broken has none at all
    session.add(EventOccurrence(
        event_id=ok.id, starts_at=datetime(2030, 6, 5, 7, 0, tzinfo=timezone.utc)))
    await session.commit()
    assert await repair_manual_series(session, now=NOW) == 1
    rows = await _occs(session, broken)
    assert len(rows) == 1
    assert _aware(rows[0].starts_at) == _aware(broken.starts_at)
    # idempotent: the second pass repairs nothing
    assert await repair_manual_series(session, now=NOW) == 0


async def test_rolling_extend_and_start_sync(session):
    from app.services.recurrence import rolling_extend
    ev = _series()
    draft = _series(ext="dr", status="draft")
    gone = _series(ext="gone", deleted_at=NOW)
    session.add_all([ev, draft, gone])
    await session.commit()
    created = await rolling_extend(session, now=NOW)
    assert created == 32  # published + draft series; trash is skipped
    assert await _occs(session, gone) == []
    # a week later the horizon moves forward by one Monday + one Saturday
    later = NOW + timedelta(weeks=1)
    assert await rolling_extend(session, now=later) == 4
    await session.refresh(ev)
    # Event.starts_at tracks the next upcoming generated slot (keeps template time)
    nxt = _aware(ev.starts_at).astimezone(MSK)
    assert nxt.date().isoformat() == "2030-06-10" and (nxt.hour, nxt.minute) == (18, 30)
    assert _aware(ev.ends_at) - _aware(ev.starts_at) == timedelta(minutes=90)


async def test_auto_archive_spares_open_ended_series(session):
    from app.services.events import auto_archive
    from app.services.recurrence import rolling_extend
    ev = _series(starts_at=NOW - timedelta(days=30))
    session.add(ev)
    await session.commit()
    await rolling_extend(session, now=NOW)
    await auto_archive(session, now=NOW + timedelta(days=3))
    await session.refresh(ev)
    assert ev.status.value == "announced"


# ---------------- 3.3 cancel / move / restore ----------------

async def _series_with_reminders(session):
    from app.services.recurrence import generate_occurrences
    ev = _series()
    session.add(ev)
    await session.commit()
    await generate_occurrences(session, ev, now=NOW)
    occs = await _occs(session, ev)
    u = await _user(session, 101)
    for occ in occs[:2]:
        for lead in (1440, 120):
            session.add(Reminder(user_id=u.id, event_id=ev.id, occurrence_id=occ.id,
                                 fire_at=_aware(occ.starts_at) - timedelta(minutes=lead), lead_minutes=lead))
    await session.commit()
    return ev, occs, u


async def _reminders(session, occ):
    return list((await session.execute(
        select(Reminder).where(Reminder.occurrence_id == occ.id).order_by(Reminder.lead_minutes)
    )).scalars())


async def test_cancel_occurrence_cancels_only_its_reminders(session):
    from app.services.recurrence import cancel_occurrence
    ev, occs, u = await _series_with_reminders(session)
    await cancel_occurrence(session, occs[0], "ремонт площадки")
    await session.refresh(occs[0])
    assert occs[0].status == OccurrenceStatus.cancelled and occs[0].note == "ремонт площадки"
    assert occs[0].manual_edits is True
    assert {r.status for r in await _reminders(session, occs[0])} == {ReminderStatus.cancelled}
    assert {r.status for r in await _reminders(session, occs[1])} == {ReminderStatus.pending}


async def test_move_occurrence_recomputes_fire_at(session):
    from app.services.recurrence import move_occurrence
    ev, occs, u = await _series_with_reminders(session)
    old = _aware(occs[1].starts_at)
    new = old + timedelta(days=1, hours=2)
    await move_occurrence(session, occs[1], new, "перенос из-за погоды", now=NOW)
    await session.refresh(occs[1])
    assert occs[1].status == OccurrenceStatus.moved
    assert _aware(occs[1].moved_from) == old and _aware(occs[1].starts_at) == new
    assert _aware(occs[1].ends_at) == new + timedelta(minutes=90)
    assert occs[1].manual_edits is True and occs[1].note == "перенос из-за погоды"
    rems = await _reminders(session, occs[1])
    assert all(r.status == ReminderStatus.pending for r in rems)
    assert [_aware(r.fire_at) for r in rems] == [new - timedelta(minutes=120), new - timedelta(minutes=1440)]
    # the other date is untouched
    other = await _reminders(session, occs[0])
    assert [_aware(r.fire_at) for r in other] == [
        _aware(occs[0].starts_at) - timedelta(minutes=120), _aware(occs[0].starts_at) - timedelta(minutes=1440)]


async def test_move_twice_keeps_original_slot(session):
    from app.services.recurrence import move_occurrence
    ev, occs, u = await _series_with_reminders(session)
    orig = _aware(occs[0].starts_at)
    await move_occurrence(session, occs[0], orig + timedelta(hours=1), None, now=NOW)
    await move_occurrence(session, occs[0], orig + timedelta(hours=2), None, now=NOW)
    await session.refresh(occs[0])
    assert _aware(occs[0].moved_from) == orig


async def test_move_rejects_past_and_collisions(session):
    from app.services.recurrence import OccurrenceError, move_occurrence
    ev, occs, u = await _series_with_reminders(session)
    with pytest.raises(OccurrenceError):
        await move_occurrence(session, occs[0], NOW - timedelta(hours=1), None, now=NOW)
    with pytest.raises(OccurrenceError):
        await move_occurrence(session, occs[0], occs[1].starts_at, None, now=NOW)


async def test_restore_occurrence(session):
    from app.services.recurrence import cancel_occurrence, move_occurrence, restore_occurrence
    ev, occs, u = await _series_with_reminders(session)
    await cancel_occurrence(session, occs[0], "x")
    await restore_occurrence(session, occs[0], now=NOW)
    await session.refresh(occs[0])
    assert occs[0].status == OccurrenceStatus.scheduled and occs[0].note is None
    # 120-min reminder revived; the 24h one's fire time already passed -> stays off
    by_lead = {r.lead_minutes: r.status for r in await _reminders(session, occs[0])}
    assert by_lead == {120: ReminderStatus.pending, 1440: ReminderStatus.cancelled}
    assert {r.status for r in await _reminders(session, occs[1])} == {ReminderStatus.pending}
    # a moved date that got cancelled comes back as moved
    await move_occurrence(session, occs[1], _aware(occs[1].starts_at) + timedelta(hours=1), None, now=NOW)
    await cancel_occurrence(session, occs[1], None)
    await restore_occurrence(session, occs[1], now=NOW)
    await session.refresh(occs[1])
    assert occs[1].status == OccurrenceStatus.moved


# ---------------- occurrence-scoped notifications ----------------

class FakeClient:
    token = "t"

    def __init__(self):
        self.sent = []

    async def send_message(self, user_id, text, attachments=None, **kw):
        self.sent.append((user_id, text))


async def test_occurrence_audience_reminders_plus_series_trackers(session):
    from app.services.broadcast import event_audience
    from app.services.recurrence import cancel_occurrence
    ev, occs, u = await _series_with_reminders(session)  # u has reminders on occ0/occ1
    fan = await _user(session, 202)
    session.add(Favorite(user_id=fan.id, event_id=ev.id))
    other = await _user(session, 303)  # reminders only on another date
    session.add(Reminder(user_id=other.id, event_id=ev.id, occurrence_id=occs[5].id,
                         fire_at=_aware(occs[5].starts_at) - timedelta(hours=2), lead_minutes=120))
    await session.commit()
    await cancel_occurrence(session, occs[0], None)
    users = await event_audience(session, ev, kind="cancel", occurrence=occs[0])
    assert {x.max_user_id for x in users} == {101, 202}


async def test_dedup_distinguishes_occurrences(session):
    from app.services.broadcast import deliver
    ev, occs, u = await _series_with_reminders(session)
    client = FakeClient()
    assert await deliver(session, client, [u], ev, "cancel", "a", occurrence=occs[0]) == (1, 0)
    assert await deliver(session, client, [u], ev, "cancel", "b", occurrence=occs[1]) == (1, 0)
    # same event+user+kind+occurrence again -> skipped
    assert await deliver(session, client, [u], ev, "cancel", "a", occurrence=occs[0]) == (0, 0)
    # event-level notice is a separate key too
    assert await deliver(session, client, [u], ev, "cancel", "e") == (1, 0)
    assert await deliver(session, client, [u], ev, "cancel", "e") == (0, 0)
    assert len(client.sent) == 3
    logs = list((await session.execute(select(NotificationLog))).scalars())
    assert {l.occurrence_id for l in logs} == {occs[0].id, occs[1].id, None}


async def test_occurrence_texts_in_msk(session):
    from app.services.broadcast import occurrence_cancel_text, occurrence_move_text
    from app.services.recurrence import move_occurrence
    ev, occs, u = await _series_with_reminders(session)
    t = occurrence_cancel_text(ev, occs[0])
    assert "03.06.2030 в 18:30" in t and ev.title in t
    await move_occurrence(session, occs[1], datetime(2030, 6, 9, 11, 0, tzinfo=MSK), "погода", now=NOW)
    t = occurrence_move_text(ev, occs[1])
    assert "08.06.2030 в 18:30" in t and "09.06.2030 в 11:00" in t and "погода" in t


async def test_untrack_drops_occurrence_reminders_too(session):
    """Plain event-level untrack still cancels every pending reminder of the
    series, occurrence ones included (no orphan pings)."""
    from app.services.reminders import cancel_pending_reminders
    ev, occs, u = await _series_with_reminders(session)
    await cancel_pending_reminders(session, u, ev.id)
    rems = list((await session.execute(select(Reminder))).scalars())
    assert rems and all(r.status == ReminderStatus.cancelled for r in rems)


# ---------------- 3b: per-weekday times ----------------

def _times_series(**kw) -> Event:
    """mon/wed/fri at 11:00, tue/thu at 14:00; template 18:30."""
    fields = dict(
        recurrence_days="mon,tue,wed,thu,fri",
        recurrence_times='{"mon":"11:00","wed":"11:00","fri":"11:00","tue":"14:00","thu":"14:00"}',
    )
    fields.update(kw)
    return _series(**fields)


async def test_weekly_per_day_times(session):
    from app.services.recurrence import generate_occurrences
    ev = _times_series()
    session.add(ev)
    await session.commit()
    await generate_occurrences(session, ev, now=NOW)
    local = sorted(_aware(o.starts_at).astimezone(MSK) for o in await _occs(session, ev))
    assert local and {d.weekday() for d in local} == {0, 1, 2, 3, 4}
    for d in local:
        want = (11, 0) if d.weekday() in (0, 2, 4) else (14, 0)
        assert (d.hour, d.minute) == want, d
    assert all(_aware(o.ends_at) - _aware(o.starts_at) == timedelta(minutes=90) for o in await _occs(session, ev))


async def test_per_day_times_fallback_to_starts_at(session):
    """A weekday without an override uses the template time of starts_at;
    NULL recurrence_times is the fully legacy behaviour."""
    from app.services.recurrence import generate_occurrences
    ev = _series(recurrence_days="mon,sat",
                 recurrence_times='{"mon":"11:00"}')  # sat has no override
    session.add(ev)
    await session.commit()
    await generate_occurrences(session, ev, now=NOW)
    local = sorted(_aware(o.starts_at).astimezone(MSK) for o in await _occs(session, ev))
    for d in local:
        want = (11, 0) if d.weekday() == 0 else (18, 30)
        assert (d.hour, d.minute) == want, d


async def test_per_day_times_garbage_json_falls_back(session):
    from app.services.recurrence import generate_occurrences, parse_times
    assert parse_times(None) == {} and parse_times("") == {}
    assert parse_times("not json") == {} and parse_times('["mon"]') == {}
    assert parse_times('{"mon":"x","fri":"25:99","tue":"09:30"}') == {"tue": parse_times('{"tue":"09:30"}')["tue"]}
    ev = _series(recurrence_times="{oops")
    session.add(ev)
    await session.commit()
    await generate_occurrences(session, ev, now=NOW)
    local = [_aware(o.starts_at).astimezone(MSK) for o in await _occs(session, ev)]
    assert local and all((d.hour, d.minute) == (18, 30) for d in local)


async def test_change_day_time_regenerates_future(session):
    """Editing a day's time replaces untouched future rows of that day."""
    from app.services.recurrence import generate_occurrences, regenerate_future
    ev = _times_series()
    session.add(ev)
    await session.commit()
    await generate_occurrences(session, ev, now=NOW)
    before = await _occs(session, ev)
    mon_before = [o for o in before if _aware(o.starts_at).astimezone(MSK).weekday() == 0]
    assert mon_before and all(_aware(o.starts_at).astimezone(MSK).hour == 11 for o in mon_before)
    ev.recurrence_times = '{"mon":"16:00","wed":"11:00","fri":"11:00","tue":"14:00","thu":"14:00"}'
    await session.commit()
    await regenerate_future(session, ev, now=NOW)
    rows = await _occs(session, ev)
    local = {_aware(o.starts_at).astimezone(MSK) for o in rows}
    assert {d.hour for d in local if d.weekday() == 0} == {16}
    # other days unchanged and kept (same slots survive regeneration)
    tue_ids = {o.id for o in before if _aware(o.starts_at).astimezone(MSK).weekday() == 1}
    assert tue_ids <= {o.id for o in rows}
    assert {d.hour for d in local if d.weekday() == 1} == {14}


async def test_regenerate_with_times_keeps_manual_edits(session):
    from app.services.recurrence import cancel_occurrence, generate_occurrences, regenerate_future
    ev = _times_series()
    session.add(ev)
    await session.commit()
    await generate_occurrences(session, ev, now=NOW)
    occs = await _occs(session, ev)
    victim = next(o for o in occs if _aware(o.starts_at).astimezone(MSK).weekday() == 0)
    victim_start = _aware(victim.starts_at).astimezone(MSK)
    await cancel_occurrence(session, victim, "remont")
    ev.recurrence_times = '{"mon":"16:00","wed":"11:00","fri":"11:00","tue":"14:00","thu":"14:00"}'
    await session.commit()
    await regenerate_future(session, ev, now=NOW)
    rows = await _occs(session, ev)
    victim2 = next(o for o in rows if o.id == victim.id)
    assert victim2.status == OccurrenceStatus.cancelled and victim2.note == "remont"
    assert _aware(victim2.starts_at).astimezone(MSK) == victim_start  # old 11:00 slot kept


async def test_reminder_fire_at_uses_per_day_time(session):
    """fire_at of a reminder on a per-day-time occurrence is start - lead."""
    from app.services.recurrence import generate_occurrences
    ev = _times_series()
    session.add(ev)
    await session.commit()
    await generate_occurrences(session, ev, now=NOW)
    occs = await _occs(session, ev)
    mon = next(o for o in occs if _aware(o.starts_at).astimezone(MSK).weekday() == 0)
    tue = next(o for o in occs if _aware(o.starts_at).astimezone(MSK).weekday() == 1)
    u = await _user(session, 911)
    for occ in (mon, tue):
        session.add(Reminder(user_id=u.id, event_id=ev.id, occurrence_id=occ.id,
                             fire_at=_aware(occ.starts_at) - timedelta(minutes=120), lead_minutes=120))
    await session.commit()
    for occ, (hh, mm) in ((mon, (11, 0)), (tue, (14, 0))):
        rem = (await session.execute(select(Reminder).where(Reminder.occurrence_id == occ.id))).scalar_one()
        start_local = _aware(occ.starts_at).astimezone(MSK)
        assert (start_local.hour, start_local.minute) == (hh, mm)
        assert _aware(rem.fire_at) == _aware(occ.starts_at) - timedelta(minutes=120)


async def test_display_dates_picks_upcoming_per_day_time(session):
    from app.services.recurrence import display_dates_for, generate_occurrences
    ev = _times_series()
    session.add(ev)
    await session.commit()
    await generate_occurrences(session, ev, now=NOW)
    got = await display_dates_for(session, [ev], now=NOW)
    assert ev.id in got
    d = _aware(got[ev.id]).astimezone(MSK)
    # NOW is Monday 12:00 MSK — today's 11:00 slot already passed, so the
    # nearest date is Tuesday at 14:00.
    assert d.weekday() == 1 and (d.hour, d.minute) == (14, 0)


async def test_manual_mode_unaffected_by_recurrence_times(session):
    """Manual series never reads recurrence_times; dates are exactly as given."""
    from app.services.recurrence import set_manual_dates
    ev = _series(recurrence_kind="manual", recurrence_days=None,
                 recurrence_times='{"mon":"11:00"}')
    session.add(ev)
    await session.commit()
    d1 = datetime(2030, 6, 3, 18, 30, tzinfo=MSK).astimezone(timezone.utc)  # Monday 18:30
    assert await set_manual_dates(session, ev, [d1], now=NOW) == 1
    rows = await _occs(session, ev)
    assert len(rows) == 1 and _aware(rows[0].starts_at) == d1


async def test_rolling_extend_preserves_template_time_with_per_day_times(session):
    """sync_event_start must not copy an overridden occurrence's clock time
    into Event.starts_at, or the fallback time would drift."""
    from app.services.recurrence import rolling_extend
    ev = _times_series(recurrence_days="mon,sat",
                       recurrence_times='{"mon":"11:00"}')  # sat falls back to 18:30
    session.add(ev)
    await session.commit()
    # Sunday 2030-06-02 12:00 MSK: the next occurrence is Monday 11:00 — an
    # overridden time, exactly what must NOT leak into the template.
    sun = datetime(2030, 6, 2, 9, 0, tzinfo=timezone.utc)
    await rolling_extend(session, now=sun)
    await session.refresh(ev)
    tmpl = _aware(ev.starts_at).astimezone(MSK)
    assert (tmpl.hour, tmpl.minute) == (18, 30)  # template time preserved
    assert tmpl.date().isoformat() == "2030-06-03"  # but the date follows the next slot
    # extend one week later: Saturdays must still be generated at 18:30
    later = sun + timedelta(weeks=1)
    await rolling_extend(session, now=later)
    local = [_aware(o.starts_at).astimezone(MSK) for o in await _occs(session, ev)]
    assert {d.hour for d in local if d.weekday() == 5} == {18}
    assert {d.hour for d in local if d.weekday() == 0} == {11}
