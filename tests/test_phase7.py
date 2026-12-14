"""Phase 7: final integration — TZ card-status markers + end-to-end smoke.

The smoke flow mirrors the acceptance scenario: a recurring event created
through the services layer, occurrences generated, one date cancelled,
bot renders checked end to end.
"""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.bot import handler, ui
from app.models import (
    Event, EventOccurrence, EventStatus, OccurrenceStatus,
    Reminder, ReminderStatus,
)


class FakeClient:
    def __init__(self):
        self.token = "fake"
        self.sent = []
        self.answered = []
        self.screens = []

    async def send_message(self, user_id=None, chat_id=None, text="", **extra):
        self.sent.append({"user_id": user_id, "text": text, **extra})
        self.screens.append({"text": text, "attachments": extra.get("attachments")})
        return {"ok": True}

    async def answer_callback(self, callback_id, text=None, message=None):
        self.answered.append({"callback_id": callback_id, "notification": text, "message": message})
        if message is not None:
            self.screens.append({"text": message.get("text"), "attachments": message.get("attachments")})
        return {"ok": True}


def _cb_update(payload, user_id=42, callback_id="cb-1"):
    return {
        "update_type": "message_callback",
        "callback": {"callback_id": callback_id, "payload": payload,
                     "user": {"user_id": user_id, "first_name": "Тест"}},
        "message": {"body": {"text": "старый текст"}},
    }


def _payloads(att):
    return [b["payload"] for row in att[0]["payload"]["buttons"] for b in row]


def _mk_event(session, *, title, days=2, recurrence_kind="none", recurrence_days=None,
              status=None, duration_minutes=60, event_type="mass", block="parks",
              category="скандинавская ходьба", location="Пестовский парк"):
    ev = Event(
        external_id=f"ext-{uuid.uuid4().hex[:8]}", source="admin", title=title,
        event_type=event_type, block=block, category=category, location=location,
        starts_at=datetime.now(timezone.utc) + timedelta(days=days),
        recurrence_kind=recurrence_kind, recurrence_days=recurrence_days,
        duration_minutes=duration_minutes,
    )
    if status is not None:
        ev.status = status
    session.add(ev)
    return ev


# ---------- TZ: card carries a marker for cancelled / results / archive ----------

async def test_cancelled_event_card_marked_cancelled(session):
    """TZ 4: старый анонс помечается 'отменено', а не удаляется — the card
    reachable by direct link must say the event is cancelled."""
    ev = _mk_event(session, title="Спринт на 100 метров", days=3)
    ev.status = EventStatus.cancelled
    await session.commit()
    text, att = ui.event_card(ev)
    assert "отмен" in text.lower(), text


async def test_results_event_card_marked(session):
    """Status transitions change the card: results/ongoing states are visible."""
    ev = _mk_event(session, title="Прошедший старт", days=-1)
    ev.status = EventStatus.results
    await session.commit()
    text, att = ui.event_card(ev)
    assert "итог" in text.lower() or "заверш" in text.lower(), text


async def test_archive_event_card_marked(session):
    ev = _mk_event(session, title="Архивный старт", days=-30)
    ev.status = EventStatus.archive
    await session.commit()
    text, att = ui.event_card(ev)
    assert "архив" in text.lower() or "заверш" in text.lower(), text


async def test_announced_event_card_has_no_negative_marker(session):
    ev = _mk_event(session, title="Обычный старт", days=3)
    await session.commit()
    text, att = ui.event_card(ev)
    assert "отмен" not in text.lower()
    assert "архив" not in text.lower()


# ---------- end-to-end smoke: recurring series through services ----------

async def test_smoke_recurring_series_end_to_end(session):
    """Create a weekly recurring event via services, generate dates, cancel
    one, then verify the bot surfaces: afisha line, card schedule with the
    cancel mark, occrem toggle, and reminder delivery skipping the cancelled
    date."""
    from app.services.recurrence import (
        cancel_occurrence, generate_occurrences, upcoming_occurrences,
    )

    # 1. create weekly recurring event (Sat+Sun) through the service layer
    now = datetime.now(timezone.utc)
    start = now + timedelta(days=1)
    # align to a time of day in MSK for predictable generation
    ev = Event(
        external_id=f"ext-{uuid.uuid4().hex[:8]}", source="admin",
        title="Скандинавская ходьба в парке", event_type="mass", block="parks",
        category="скандинавская ходьба", location="Пестовский парк",
        starts_at=start, recurrence_kind="weekly", recurrence_days="sat,sun",
        duration_minutes=90, age="55+", organizer="Спорткомитет",
        contact="+7 900 000-00-00", is_free=True,
    )
    session.add(ev)
    await session.commit()

    # 2. generate occurrences
    created = await generate_occurrences(session, ev, now=now)
    assert created > 0
    occs = await upcoming_occurrences(session, ev, limit=30, now=now)
    assert len(occs) == created
    weekdays = {o.starts_at.replace(tzinfo=timezone.utc).astimezone(ui.MSK).weekday() for o in occs}
    assert weekdays <= {5, 6}

    # 3. park picker → location → schedule shows the series once with next date
    locations = await handler.services.list_block_locations(session, "parks")
    assert "Пестовский парк" in locations
    idx = locations.index("Пестовский парк")
    events = await handler.services.list_location_events(session, "parks", "Пестовский парк")
    assert len(events) == 1

    # 4. user tracks the series, then sets a reminder on the second date
    user = await handler.services.get_or_create_user(session, max_user_id=42, first_name="Тест")
    occ_rem_target = occs[1]
    reminding = await handler.services.toggle_occurrence_reminder(session, user, occ_rem_target)
    assert reminding is True
    rems = (await session.execute(
        select(Reminder).where(Reminder.occurrence_id == occ_rem_target.id)
    )).scalars().all()
    assert rems and all(r.status == ReminderStatus.pending for r in rems)

    # 5. admin cancels THAT date — reminders of the date die, others survive
    cancelled_count = await cancel_occurrence(session, occ_rem_target, "плохая погода")
    assert cancelled_count == len(rems)
    await session.refresh(occ_rem_target)
    assert occ_rem_target.status == OccurrenceStatus.cancelled
    assert occ_rem_target.note == "плохая погода"

    # 6. bot card: schedule block shows the ❌ mark with the note, and the
    # cancelled date carries no reminder button
    occurrences = await upcoming_occurrences(session, ev, limit=ui.OCCURRENCE_SCHEDULE_ROWS)
    occ_reminded = await handler.services.list_occ_reminded(session, user, ev.id)
    text, att = ui.event_card(
        ev, None, is_favorite=True, occurrences=occurrences, occ_reminded=occ_reminded)
    assert "Расписание" in text
    assert "❌" in text and "отменено" in text
    assert "плохая погода" in text
    payloads = _payloads(att)
    assert not any(occ_rem_target.id.hex in p for p in payloads if p.startswith("occrem"))
    # other dates still offer reminder buttons
    assert any(p.startswith("occrem") for p in payloads)

    # 7. the cancelled occurrence is excluded from afisha display dates:
    # the nearest upcoming date is now the THIRD one (first two: occs[0] is
    # still live — check afisha shows occs[0] actually)
    from app.services.recurrence import display_dates_for
    display = await display_dates_for(session, [ev])
    assert ev.id in display
    assert display[ev.id].replace(tzinfo=timezone.utc) == occs[0].starts_at.replace(tzinfo=timezone.utc)

    # 8. full callback roundtrip: tapping occrem on a live date renders the card
    client = FakeClient()
    live_occ = occs[0] if occs[0].id != occ_rem_target.id else occs[2]
    update = _cb_update(f"occrem:{live_occ.id.hex}")
    await handler.handle_update(session, update, client)
    assert client.answered, "callback was not answered"
    msg = client.answered[-1]["message"]
    assert msg and "Скандинавская ходьба" in msg["text"]

    # 9. cancelled date refuses a reminder toggle
    update = _cb_update(f"occrem:{occ_rem_target.id.hex}")
    await handler.handle_update(session, update, client)
    note = client.answered[-1]["notification"]
    assert note and "отменена" in note.lower()

    # 10. series survives in the afisha once (not once per occurrence)
    state = ui.FilterState(scope="l")  # longevity scope does not match parks; use global
    state = ui.FilterState()
    rtext, ratt = await handler._events_screen(session, state, user=user)
    assert rtext.count("Скандинавская ходьба в парке") == 1


# ---------- pg:sub keeps the back-button context ----------

async def test_pg_sub_toggle_keeps_back_button(session):
    """Tapping 🔔 on the red-machine page must re-render with the SAME «Назад»
    target (ice screen) — TZ requires назад/меню on every screen."""
    from app.services.pages import seed_info_pages
    await seed_info_pages(session)
    user = await handler.services.get_or_create_user(session, max_user_id=42, first_name="Тест")

    class FC:
        token = "fake"
        def __init__(self): self.answered = []; self.screens = []
        async def send_message(self, user_id=None, text="", **kw):
            self.screens.append({"text": text, "attachments": kw.get("attachments")})
            return {"ok": True}
        async def answer_callback(self, callback_id, text=None, message=None):
            self.answered.append((text, message))
            if message is not None:
                self.screens.append({"text": message.get("text"), "attachments": message.get("attachments")})
            return {"ok": True}

    # enter the page from the ice screen so back=ice
    upd = {"update_type": "message_callback",
           "callback": {"callback_id": "x", "payload": "pg:ice-red-machine:ice",
                        "user": {"user_id": 42}},
           "message": {"body": {"text": "old"}}}
    c = FC()
    await handler.handle_update(session, upd, c)
    msg = c.screens[-1]  # pg navigation is append: the page arrives as a new message
    sub_payloads = [b["payload"] for row in msg["attachments"][0]["payload"]["buttons"] for b in row]
    sub_pl = [p for p in sub_payloads if p.startswith("pg:sub")]
    assert sub_pl, "no subscribe button on red machine page"
    # the toggle payload must carry the back context so the re-rendered page
    # keeps «Назад» to the ice screen
    assert "ice" in sub_pl[0], sub_pl[0]

    # tap the toggle: re-rendered card must still have «Назад» → mass:sched:ice
    upd["callback"]["payload"] = sub_pl[0]
    c2 = FC()
    await handler.handle_update(session, upd, c2)
    msg2 = c2.answered[-1][1]
    pls2 = [b["payload"] for row in msg2["attachments"][0]["payload"]["buttons"] for b in row]
    assert "mass:sched:ice" in pls2, pls2
