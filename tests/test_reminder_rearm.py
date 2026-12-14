"""The production root cause behind the 2026-12-14 outage: unique indexes
on reminders don't include status, but both creation paths dedupe by
status=pending only. Re-arming a reminder after cancelling it therefore
INSERTs over the existing cancelled row -> IntegrityError -> the poisonous
inbox row that killed the drain.

Correct behavior: re-activate the existing row (any status) instead of
inserting a duplicate.
"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models import Event, EventOccurrence, OccurrenceStatus, Reminder, ReminderStatus, User
from app.services import reminders as rem_svc
from app.services import tracking


async def _user(session) -> User:
    u = User(max_user_id=990001, first_name="T")
    session.add(u)
    await session.commit()
    return u


async def _event(session) -> Event:
    ev = Event(
        source="admin", external_id=str(uuid.uuid4()), title="Спорт",
        starts_at=datetime.now(timezone.utc) + timedelta(days=3),
    )
    session.add(ev)
    await session.commit()
    return ev


@pytest.mark.asyncio
async def test_event_reminder_rearm_after_cancel_does_not_duplicate(session):
    user = await _user(session)
    ev = await _event(session)
    fire_at = ev.starts_at - timedelta(hours=24)

    r1 = await rem_svc.schedule_reminder(session, user, ev.id, fire_at, lead_minutes=1440)
    assert r1 is not None
    # cancel it (what untrack does)
    await rem_svc.cancel_pending_reminders(session, user, ev.id)
    cancelled = (await session.execute(select(Reminder).where(Reminder.user_id == user.id))).scalars().all()
    assert cancelled and all(r.status == ReminderStatus.cancelled for r in cancelled)

    # re-arm: must NOT raise IntegrityError, must revive the same row
    r2 = await rem_svc.schedule_reminder(session, user, ev.id, fire_at, lead_minutes=1440)
    assert r2 is not None
    rows = (await session.execute(select(Reminder).where(
        Reminder.user_id == user.id, Reminder.event_id == ev.id, Reminder.lead_minutes == 1440,
    ))).scalars().all()
    assert len(rows) == 1
    assert rows[0].status == ReminderStatus.pending


@pytest.mark.asyncio
async def test_occurrence_reminder_toggle_cycle_no_integrity_error(session):
    user = await _user(session)
    ev = await _event(session)
    ev.recurrence_kind = "weekly"
    ev.recurrence_days = "sat"
    occ = EventOccurrence(
        event_id=ev.id,
        starts_at=datetime.now(timezone.utc) + timedelta(days=3),
        status=OccurrenceStatus.scheduled,
    )
    session.add(occ)
    await session.commit()

    # arm, disarm, re-arm: the exact user flow that broke production
    assert await tracking.toggle_occurrence_reminder(session, user, occ) is True
    assert await tracking.toggle_occurrence_reminder(session, user, occ) is False
    assert await tracking.toggle_occurrence_reminder(session, user, occ) is True  # no IntegrityError

    rows = (await session.execute(select(Reminder).where(
        Reminder.user_id == user.id, Reminder.occurrence_id == occ.id,
    ))).scalars().all()
    # one row per lead max — no duplicates regardless of cycle count
    leads = [r.lead_minutes for r in rows]
    assert len(leads) == len(set(leads))
    assert any(r.status == ReminderStatus.pending for r in rows)
