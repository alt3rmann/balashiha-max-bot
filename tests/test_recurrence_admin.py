"""Phase 3.4: admin UI for recurring events and per-date actions."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app.config import settings
from app.models import (
    Event, EventOccurrence, Favorite, NotificationLog, OccurrenceStatus, Reminder, ReminderStatus, User,
)

MSK = ZoneInfo("Europe/Moscow")


@pytest.fixture
def admin_creds():
    old = (settings.admin_username, settings.admin_password)
    settings.admin_username = "admin"
    settings.admin_password = "secret123"
    yield
    settings.admin_username, settings.admin_password = old


async def _login(client):
    return await client.post(
        "/admin/login", data={"username": "admin", "password": "secret123"}, follow_redirects=False,
    )


def _aware(dt):
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _future_local(days: int, hour: int = 18, minute: int = 30) -> datetime:
    d = datetime.now(MSK).date() + timedelta(days=days)
    return datetime(d.year, d.month, d.day, hour, minute, tzinfo=MSK)


BASE = {"title": "Скандинавская ходьба", "category": "ходьба", "status": "announced",
        "event_type": "mass", "block": "longevity"}


async def _occs(session, ev):
    return list((await session.execute(
        select(EventOccurrence).where(EventOccurrence.event_id == ev.id)
        .order_by(EventOccurrence.starts_at)
        .execution_options(populate_existing=True)
    )).scalars())


async def _create_weekly(client, session, days=("mon", "sat")):
    start = _future_local(1)
    data = {**BASE, "starts_at": start.strftime("%Y-%m-%dT%H:%M"),
            "recurrence_kind": "weekly", "duration_minutes": "90", "recurrence_days": list(days)}
    r = await client.post("/admin/events/new", data=data, follow_redirects=False)
    assert r.status_code == 303, r.text[:2000]
    return (await session.execute(select(Event))).scalar_one()


async def test_form_has_recurrence_fields(client, admin_creds):
    await _login(client)
    r = await client.get("/admin/events/new")
    for name in ('name="recurrence_kind"', 'name="recurrence_days"', 'name="recurrence_until"',
                 'name="duration_minutes"', 'data-manual-dates'):
        assert name in r.text
    for code in ("mon", "tue", "wed", "thu", "fri", "sat", "sun"):
        assert f'value="{code}"' in r.text


async def test_create_weekly_generates_occurrences(client, session, admin_creds):
    await _login(client)
    ev = await _create_weekly(client, session)
    assert ev.recurrence_kind == "weekly" and ev.recurrence_days == "mon,sat"
    assert ev.duration_minutes == 90
    occs = await _occs(session, ev)
    assert 14 <= len(occs) <= 17
    assert {_aware(o.starts_at).astimezone(MSK).weekday() for o in occs} == {0, 5}
    assert all(_aware(o.starts_at).astimezone(MSK).strftime("%H:%M") == "18:30" for o in occs)
    r = await client.get(f"/admin/events/{ev.id}/edit")
    assert 'id="occurrences"' in r.text
    assert f"/admin/events/{ev.id}/occurrences/{occs[0].id}/cancel" in r.text
    assert f"/admin/events/{ev.id}/occurrences/{occs[0].id}/move" in r.text
    assert 'value="mon" checked' in r.text


async def test_weekly_requires_days(client, session, admin_creds):
    await _login(client)
    r = await client.post("/admin/events/new", data={
        **BASE, "starts_at": _future_local(1).strftime("%Y-%m-%dT%H:%M"), "recurrence_kind": "weekly",
    })
    assert r.status_code == 422
    assert "день недели" in r.text
    assert (await session.execute(select(Event))).scalars().first() is None


async def test_bad_recurrence_inputs_rejected(client, session, admin_creds):
    await _login(client)
    start = _future_local(1).strftime("%Y-%m-%dT%H:%M")
    for extra in ({"recurrence_kind": "daily"},
                  {"recurrence_kind": "weekly", "recurrence_days": "mon", "duration_minutes": "-5"},
                  {"recurrence_kind": "weekly", "recurrence_days": "mon", "recurrence_until": "nope"},
                  {"recurrence_kind": "manual"}):
        r = await client.post("/admin/events/new", data={**BASE, "starts_at": start, **extra})
        assert r.status_code == 422, extra
    assert (await session.execute(select(Event))).scalars().first() is None


async def test_create_manual_dates(client, session, admin_creds):
    await _login(client)
    d1, d2 = _future_local(3, 10, 0), _future_local(10, 11, 15)
    data = {**BASE, "starts_at": d1.strftime("%Y-%m-%dT%H:%M"), "recurrence_kind": "manual",
            "manual_dates": [d1.strftime("%Y-%m-%dT%H:%M"), d2.strftime("%Y-%m-%dT%H:%M"), ""]}
    r = await client.post("/admin/events/new", data=data, follow_redirects=False)
    assert r.status_code == 303
    ev = (await session.execute(select(Event))).scalar_one()
    got = [_aware(o.starts_at) for o in await _occs(session, ev)]
    assert got == [d1.astimezone(timezone.utc), d2.astimezone(timezone.utc)]
    r = await client.get(f"/admin/events/{ev.id}/edit")
    assert f'value="{d2.strftime("%Y-%m-%dT%H:%M")}"' in r.text  # prefilled manual date


async def test_edit_manual_without_dates_keeps_series(client, session, admin_creds):
    """Regression for the longevity incident: re-saving a manual event whose
    date input is empty must NOT wipe the occurrences (the edit form does not
    round-trip existing dates, so empty input means 'unchanged')."""
    await _login(client)
    d1, d2 = _future_local(3, 10, 0), _future_local(10, 11, 15)
    data = {**BASE, "starts_at": d1.strftime("%Y-%m-%dT%H:%M"), "recurrence_kind": "manual",
            "manual_dates": [d1.strftime("%Y-%m-%dT%H:%M"), d2.strftime("%Y-%m-%dT%H:%M")]}
    r = await client.post("/admin/events/new", data=data, follow_redirects=False)
    assert r.status_code == 303
    ev = (await session.execute(select(Event))).scalar_one()
    assert len(await _occs(session, ev)) == 2
    # re-save with NO manual_dates input at all — the edit-form shape
    r = await client.post(f"/admin/events/{ev.id}/edit", data={
        **BASE, "starts_at": d1.strftime("%Y-%m-%dT%H:%M"), "recurrence_kind": "manual"},
        follow_redirects=False)
    assert r.status_code == 303
    assert len(await _occs(session, ev)) == 2
    # adding one new date on the next edit keeps the existing two
    d3 = _future_local(15, 9, 0)
    r = await client.post(f"/admin/events/{ev.id}/edit", data={
        **BASE, "starts_at": d1.strftime("%Y-%m-%dT%H:%M"), "recurrence_kind": "manual",
        "manual_dates": [d3.strftime("%Y-%m-%dT%H:%M")]}, follow_redirects=False)
    assert r.status_code == 303
    assert len(await _occs(session, ev)) == 3


async def test_edit_series_days_regenerates_keeping_cancelled(client, session, admin_creds):
    await _login(client)
    ev = await _create_weekly(client, session)
    occs = await _occs(session, ev)
    r = await client.post(f"/admin/events/{ev.id}/occurrences/{occs[0].id}/cancel",
                          data={"note": "ремонт"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith(f"#occ-{occs[0].id}")
    form = {**BASE, "starts_at": _future_local(1).strftime("%Y-%m-%dT%H:%M"),
            "recurrence_kind": "weekly", "duration_minutes": "60", "recurrence_days": ["thu"]}
    r = await client.post(f"/admin/events/{ev.id}/edit", data=form, follow_redirects=False)
    assert r.status_code == 303
    rows = await _occs(session, ev)
    assert occs[0].id in {o.id for o in rows}
    others = [o for o in rows if o.id != occs[0].id]
    assert others and all(_aware(o.starts_at).astimezone(MSK).weekday() == 3 for o in others)


async def test_edit_without_recurrence_fields_keeps_series(client, session, admin_creds):
    await _login(client)
    ev = await _create_weekly(client, session)
    n = len(await _occs(session, ev))
    r = await client.post(f"/admin/events/{ev.id}/edit", data={
        **BASE, "starts_at": _future_local(1).strftime("%Y-%m-%dT%H:%M")}, follow_redirects=False)
    assert r.status_code == 303
    await session.refresh(ev)
    assert ev.recurrence_kind == "weekly" and len(await _occs(session, ev)) == n


async def _with_watchers(session, ev, occ):
    u = User(max_user_id=501, first_name="a")
    fan = User(max_user_id=502, first_name="b")
    session.add_all([u, fan])
    await session.commit()
    session.add(Favorite(user_id=fan.id, event_id=ev.id))
    session.add(Reminder(user_id=u.id, event_id=ev.id, occurrence_id=occ.id,
                         fire_at=_aware(occ.starts_at) - timedelta(hours=2), lead_minutes=120))
    await session.commit()
    return u, fan


class FakeClient:
    token = "t"
    sent: list = []

    def __init__(self):
        pass

    async def send_message(self, user_id, text, attachments=None, **kw):
        FakeClient.sent.append((user_id, text))


@pytest.fixture
def fake_max(monkeypatch):
    import app.bot as bot
    FakeClient.sent = []
    monkeypatch.setattr(bot, "MaxApiClient", FakeClient)
    return FakeClient


async def test_cancel_restore_and_notify(client, session, admin_creds, fake_max):
    await _login(client)
    ev = await _create_weekly(client, session)
    occ = (await _occs(session, ev))[1]
    u, fan = await _with_watchers(session, ev, occ)
    base = f"/admin/events/{ev.id}/occurrences/{occ.id}"

    r = await client.post(f"{base}/cancel", data={"note": "лёд"}, follow_redirects=False)
    assert r.status_code == 303
    await session.refresh(occ)
    assert occ.status == OccurrenceStatus.cancelled and occ.note == "лёд"
    rem = (await session.execute(select(Reminder).where(Reminder.occurrence_id == occ.id))).scalar_one()
    assert rem.status == ReminderStatus.cancelled
    assert fake_max.sent == []  # cancel itself never broadcasts

    r = await client.get(f"/admin/events/{ev.id}/edit")
    assert f"{base}/notify" in r.text and f"{base}/restore" in r.text

    r = await client.post(f"{base}/notify", follow_redirects=False)
    assert r.status_code == 303
    assert {uid for uid, _ in fake_max.sent} == {501, 502}
    assert all("отменено" in t for _, t in fake_max.sent)
    await client.post(f"{base}/notify", follow_redirects=False)  # dedup
    assert len(fake_max.sent) == 2
    logs = list((await session.execute(select(NotificationLog))).scalars())
    assert {l.occurrence_id for l in logs} == {occ.id}

    r = await client.post(f"{base}/restore", follow_redirects=False)
    assert r.status_code == 303
    await session.refresh(occ)
    await session.refresh(rem)
    assert occ.status == OccurrenceStatus.scheduled and rem.status == ReminderStatus.pending


async def test_move_endpoint_and_validation(client, session, admin_creds, fake_max):
    await _login(client)
    ev = await _create_weekly(client, session)
    occ = (await _occs(session, ev))[1]
    u, fan = await _with_watchers(session, ev, occ)
    base = f"/admin/events/{ev.id}/occurrences/{occ.id}"
    old = _aware(occ.starts_at)

    past = (datetime.now(MSK) - timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M")
    r = await client.post(f"{base}/move", data={"starts_at": past, "note": "x"}, follow_redirects=False)
    assert r.status_code == 303
    await session.refresh(occ)
    assert occ.status == OccurrenceStatus.scheduled  # rejected, flash error

    new = (old + timedelta(days=1)).astimezone(MSK).replace(hour=11, minute=0)
    r = await client.post(f"{base}/move", data={"starts_at": new.strftime("%Y-%m-%dT%H:%M"), "note": "погода"},
                          follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith(f"#occ-{occ.id}")
    await session.refresh(occ)
    rem = (await session.execute(select(Reminder).where(Reminder.occurrence_id == occ.id))).scalar_one()
    assert occ.status == OccurrenceStatus.moved and _aware(occ.moved_from) == old
    assert _aware(rem.fire_at) == new.astimezone(timezone.utc) - timedelta(hours=2)
    assert rem.status == ReminderStatus.pending

    await client.post(f"{base}/notify", follow_redirects=False)
    assert len(fake_max.sent) == 2 and all("перенесено" in t for _, t in fake_max.sent)
    # a second move to another time is news again
    newer = new + timedelta(hours=2)
    await client.post(f"{base}/move", data={"starts_at": newer.strftime("%Y-%m-%dT%H:%M")}, follow_redirects=False)
    await client.post(f"{base}/notify", follow_redirects=False)
    await client.post(f"{base}/notify", follow_redirects=False)
    assert len(fake_max.sent) == 4


async def test_occurrence_of_other_event_is_404(client, session, admin_creds):
    await _login(client)
    ev = await _create_weekly(client, session)
    occ = (await _occs(session, ev))[0]
    other = Event(source="admin", external_id="o", title="o", starts_at=datetime.now(timezone.utc))
    session.add(other)
    await session.commit()
    r = await client.post(f"/admin/events/{other.id}/occurrences/{occ.id}/cancel", data={})
    assert r.status_code == 404
    r = await client.post(f"/admin/events/{ev.id}/occurrences/not-a-uuid/cancel", data={})
    assert r.status_code == 404


async def test_occurrence_forms_have_confirm(client, session, admin_creds):
    await _login(client)
    ev = await _create_weekly(client, session)
    r = await client.get(f"/admin/events/{ev.id}/edit")
    import re
    forms = re.findall(r"<form[^>]*occurrences/[^>]*>", r.text)
    assert forms
    assert all("data-confirm-title" in f and "data-confirm-ok" in f for f in forms)


# ---------------- 3b: per-weekday times in the admin ----------------

async def test_form_has_per_day_time_inputs(client, admin_creds):
    await _login(client)
    r = await client.get("/admin/events/new")
    for code in ("mon", "tue", "wed", "thu", "fri", "sat", "sun"):
        assert f'name="rtime_{code}"' in r.text


async def test_create_weekly_with_per_day_times(client, session, admin_creds):
    await _login(client)
    start = _future_local(1)
    data = {**BASE, "starts_at": start.strftime("%Y-%m-%dT%H:%M"),
            "recurrence_kind": "weekly", "duration_minutes": "90",
            "recurrence_days": ["mon", "tue", "wed", "thu", "fri"],
            "rtime_mon": "11:00", "rtime_wed": "11:00", "rtime_fri": "11:00",
            "rtime_tue": "14:00", "rtime_thu": "14:00"}
    r = await client.post("/admin/events/new", data=data, follow_redirects=False)
    assert r.status_code == 303, r.text[:2000]
    ev = (await session.execute(select(Event))).scalar_one()
    import json as _j
    assert _j.loads(ev.recurrence_times) == {"mon": "11:00", "wed": "11:00", "fri": "11:00",
                                             "tue": "14:00", "thu": "14:00"}
    occs = await _occs(session, ev)
    assert occs
    for o in occs:
        d = _aware(o.starts_at).astimezone(MSK)
        want = "11:00" if d.weekday() in (0, 2, 4) else "14:00"
        assert d.strftime("%H:%M") == want, d
    # the edit form shows the saved per-day times
    r = await client.get(f"/admin/events/{ev.id}/edit")
    assert 'name="rtime_mon" value="11:00"' in r.text
    assert 'name="rtime_tue" value="14:00"' in r.text


async def test_per_day_time_without_override_falls_back(client, session, admin_creds):
    await _login(client)
    start = _future_local(1)  # 18:30
    data = {**BASE, "starts_at": start.strftime("%Y-%m-%dT%H:%M"),
            "recurrence_kind": "weekly", "duration_minutes": "90",
            "recurrence_days": ["mon", "sat"], "rtime_mon": "11:00"}
    r = await client.post("/admin/events/new", data=data, follow_redirects=False)
    assert r.status_code == 303
    ev = (await session.execute(select(Event))).scalar_one()
    occs = await _occs(session, ev)
    assert occs
    for o in occs:
        d = _aware(o.starts_at).astimezone(MSK)
        want = "11:00" if d.weekday() == 0 else "18:30"
        assert d.strftime("%H:%M") == want, d


async def test_bad_per_day_time_rejected(client, session, admin_creds):
    await _login(client)
    start = _future_local(1).strftime("%Y-%m-%dT%H:%M")
    for bad in ("25:00", "abc", "9:99"):
        r = await client.post("/admin/events/new", data={
            **BASE, "starts_at": start, "recurrence_kind": "weekly",
            "recurrence_days": ["mon"], "rtime_mon": bad})
        assert r.status_code == 422, bad
    assert (await session.execute(select(Event))).scalars().first() is None
    # the echo keeps the typed value
    r = await client.post("/admin/events/new", data={
        **BASE, "starts_at": start, "recurrence_kind": "weekly",
        "recurrence_days": ["mon"], "rtime_mon": "25:00"})
    assert 'name="rtime_mon" value="25:00"' in r.text


async def test_edit_day_time_regenerates_occurrences(client, session, admin_creds):
    await _login(client)
    ev = await _create_weekly(client, session, days=("mon", "sat"))
    occs_before = await _occs(session, ev)
    assert all(_aware(o.starts_at).astimezone(MSK).strftime("%H:%M") == "18:30" for o in occs_before)
    form = {**BASE, "starts_at": _future_local(1).strftime("%Y-%m-%dT%H:%M"),
            "recurrence_kind": "weekly", "duration_minutes": "90",
            "recurrence_days": ["mon", "sat"], "rtime_mon": "11:00"}
    r = await client.post(f"/admin/events/{ev.id}/edit", data=form, follow_redirects=False)
    assert r.status_code == 303, r.text[:2000]
    rows = await _occs(session, ev)
    mons = [o for o in rows if _aware(o.starts_at).astimezone(MSK).weekday() == 0]
    sats = [o for o in rows if _aware(o.starts_at).astimezone(MSK).weekday() == 5]
    assert mons and all(_aware(o.starts_at).astimezone(MSK).strftime("%H:%M") == "11:00" for o in mons)
    assert sats and all(_aware(o.starts_at).astimezone(MSK).strftime("%H:%M") == "18:30" for o in sats)
    # Saturday rows were not regenerated (reminders/ids survive)
    sat_before = {o.id for o in occs_before if _aware(o.starts_at).astimezone(MSK).weekday() == 5}
    assert sat_before == {o.id for o in sats}
