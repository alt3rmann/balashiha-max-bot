"""Phase 5: navigation tree, scoped afisha, recurring card schedule, occrem."""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.bot import handler, ui
from app.models import Event, EventOccurrence, OccurrenceStatus, Reminder, ReminderStatus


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


def _mk_event(session, *, title, event_type="competition", block=None, category=None,
              location=None, days=2, recurrence_kind="none", recurrence_days=None,
              status=None, duration_minutes=60):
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


async def _flush(session, *objs):
    for o in objs:
        session.add(o) if o not in session else None
    await session.commit()


# ---------- main menu ----------

def test_main_menu_four_buttons():
    text, att = ui.main_menu()
    assert "бот спортивных и физкультурно-массовых мероприятий Балашихи" in text
    rows = att[0]["payload"]["buttons"]
    texts = [b["text"] for row in rows for b in row]
    payloads = [b["payload"] for row in rows for b in row]
    assert payloads == ["comp", "mass", "fav:list:0", "help"]
    assert any("Соревнования" in t for t in texts)
    assert any("Физкультура" in t for t in texts)
    assert any("Отслеживаемое" in t for t in texts)
    assert any("Помощь" in t for t in texts)


# ---------- branch screens + back navigation ----------

async def test_comp_role_screen(session):
    client = FakeClient()
    await handler.handle_update(session, _cb_update("comp"), client)
    msg = client.screens[-1]
    assert "Отлично! Давай определимся что ты хочешь?" in msg["text"]
    rows = msg["attachments"][0]["payload"]["buttons"]
    payloads = _payloads(msg["attachments"])
    assert "comp:role:p" in payloads
    assert "comp:role:z" in payloads
    # back to fixed parent = main menu
    back_row = rows[-1]
    assert [b["payload"] for b in back_row] == ["menu", "menu"] or back_row[0]["payload"] == "menu"


async def test_mass_blocks_screen(session):
    client = FakeClient()
    await handler.handle_update(session, _cb_update("mass"), client)
    msg = client.screens[-1]
    payloads = _payloads(msg["attachments"])
    texts = [b["text"] for row in msg["attachments"][0]["payload"]["buttons"] for b in row]
    assert any("ГТО" in t for t in texts)
    assert any("Системное расписание" in t for t in texts)
    assert any("Массовые мероприятия" in t for t in texts)
    assert any("долголетие" in t.lower() for t in texts)
    assert "mass:sched" in payloads
    assert "mass:events" in payloads
    assert "mass:long" in payloads
    # ГТО opens the section hub (afisha + info), not the bare info page
    assert "mass:gto" in payloads
    assert not any(p.startswith("pg:gto") for p in payloads)


async def test_mass_sched_screen_back(session):
    client = FakeClient()
    await handler.handle_update(session, _cb_update("mass:sched"), client)
    msg = client.screens[-1]
    payloads = _payloads(msg["attachments"])
    assert "mass:sched:parks" in payloads
    assert "mass:sched:grounds" in payloads
    assert "mass:sched:ice" in payloads
    rows = msg["attachments"][0]["payload"]["buttons"]
    # back button to mass in the system row
    back = [b for b in rows[-1] if b["text"].startswith("◀️")]
    assert back and back[0]["payload"] == "mass"
    assert any(b["payload"] == "menu" for b in rows[-1])


async def test_back_targets_on_each_level(session):
    """Fixed parent per screen, not a stack."""
    client = FakeClient()
    # participant picker -> back comp
    await handler.handle_update(session, _cb_update("comp:role:p"), client)
    rows = client.screens[-1]["attachments"][0]["payload"]["buttons"]
    back = [b for b in rows[-1] if b["text"].startswith("◀️")]
    assert back and back[0]["payload"] == "comp"
    assert any(b["payload"] == "menu" for b in rows[-1])

    # ice screen -> back mass:sched
    await handler.handle_update(session, _cb_update("mass:sched:ice"), client)
    rows = client.screens[-1]["attachments"][0]["payload"]["buttons"]
    back = [b for b in rows[-1] if b["text"].startswith("◀️")]
    assert back and back[0]["payload"] == "mass:sched"

    # parks picker -> back mass:sched
    await handler.handle_update(session, _cb_update("mass:sched:parks"), client)
    rows = client.screens[-1]["attachments"][0]["payload"]["buttons"]
    back = [b for b in rows[-1] if b["text"].startswith("◀️")]
    assert back and back[0]["payload"] == "mass:sched"

    # longevity picker -> back mass
    await handler.handle_update(session, _cb_update("mass:long"), client)
    rows = client.screens[-1]["attachments"][0]["payload"]["buttons"]
    back = [b for b in rows[-1] if b["text"].startswith("◀️")]
    assert back and back[0]["payload"] == "mass"


# ---------- participant flow ----------

async def test_participant_picker_lists_only_competition_sports(session):
    _mk_event(session, title="Турнир по самбо", event_type="competition", category="самбо")
    _mk_event(session, title="Зарядка в парке", event_type="mass", block="parks", category="зарядка")
    await session.commit()
    client = FakeClient()
    await handler.handle_update(session, _cb_update("comp:role:p"), client)
    msg = client.screens[-1]
    texts = [b["text"] for row in msg["attachments"][0]["payload"]["buttons"] for b in row]
    assert any("самбо" in t for t in texts)
    assert not any("зарядка" in t for t in texts)


async def test_participant_afisha_shows_only_competition(session):
    comp = _mk_event(session, title="Турнир по самбо", event_type="competition", category="самбо")
    mass = _mk_event(session, title="Народный забег", event_type="mass", block="mass_events", category="бег")
    await session.commit()
    client = FakeClient()
    # viewer flow: afisha of ALL competitions
    await handler.handle_update(session, _cb_update("comp:role:z"), client)
    msg = client.screens[-1]
    assert "Турнир по самбо" in msg["text"]
    assert "Народный забег" not in msg["text"]


async def test_participant_sport_tap_opens_scoped_afisha(session):
    _mk_event(session, title="Турнир по самбо", event_type="competition", category="самбо")
    _mk_event(session, title="Турнир по хоккею", event_type="competition", category="хоккей")
    await session.commit()
    client = FakeClient()
    await handler.handle_update(session, _cb_update("comp:role:p"), client)
    msg = client.screens[-1]
    buttons = [b for row in msg["attachments"][0]["payload"]["buttons"] for b in row]
    sambo_btn = next(b for b in buttons if "самбо" in b["text"])
    assert sambo_btn["payload"].startswith("ev:fl:")
    await handler.handle_update(session, _cb_update(sambo_btn["payload"]), client)
    afisha = client.screens[-1]
    assert "Турнир по самбо" in afisha["text"]
    assert "Турнир по хоккею" not in afisha["text"]
    # back from participant afisha = participant picker
    rows = afisha["attachments"][0]["payload"]["buttons"]
    back = [b for b in rows[-1] if b["text"].startswith("◀️")]
    assert back and back[0]["payload"] == "comp:role:p"


async def test_viewer_afisha_back_to_comp(session):
    _mk_event(session, title="Турнир", event_type="competition", category="самбо")
    await session.commit()
    client = FakeClient()
    await handler.handle_update(session, _cb_update("comp:role:z"), client)
    rows = client.screens[-1]["attachments"][0]["payload"]["buttons"]
    back = [b for b in rows[-1] if b["text"].startswith("◀️")]
    assert back and back[0]["payload"] == "comp"


# ---------- mass events afisha ----------

async def test_mass_afisha_only_mass_events(session):
    _mk_event(session, title="Народный забег", event_type="mass", block="mass_events", category="бег", days=5)
    _mk_event(session, title="Турнир по самбо", event_type="competition", category="самбо", days=5)
    _mk_event(session, title="Зарядка в парке", event_type="mass", block="parks", category="зарядка", days=5)
    await session.commit()
    client = FakeClient()
    await handler.handle_update(session, _cb_update("mass:events"), client)
    msg = client.screens[-1]
    assert "Народный забег" in msg["text"]
    assert "Турнир по самбо" not in msg["text"]
    assert "Зарядка в парке" not in msg["text"]
    # default period is month
    assert "месяц" in msg["text"].lower()


async def test_mass_afisha_back_to_mass(session):
    client = FakeClient()
    await handler.handle_update(session, _cb_update("mass:events"), client)
    rows = client.screens[-1]["attachments"][0]["payload"]["buttons"]
    back = [b for b in rows[-1] if b["text"].startswith("◀️")]
    assert back and back[0]["payload"] == "mass"


# ---------- parks / grounds ----------

async def test_park_picker_lists_locations_then_schedule(session):
    _mk_event(session, title="Зарядка", event_type="mass", block="parks",
              category="зарядка", location="Парк Победы", recurrence_kind="weekly",
              recurrence_days="mon")
    _mk_event(session, title="Волейбол", event_type="mass", block="parks",
              category="волейбол", location="Парк Победы")
    _mk_event(session, title="Йога", event_type="mass", block="parks",
              category="йога", location="Сквер у фонтана")
    _mk_event(session, title="Футбол", event_type="mass", block="grounds",
              category="футбол", location="Площадка 5")
    await session.commit()
    client = FakeClient()
    await handler.handle_update(session, _cb_update("mass:sched:parks"), client)
    msg = client.screens[-1]
    texts = [b["text"] for row in msg["attachments"][0]["payload"]["buttons"] for b in row]
    assert any("Парк Победы" in t for t in texts)
    assert any("Сквер у фонтана" in t for t in texts)
    assert not any("Площадка 5" in t for t in texts)  # grounds not parks

    # tap the park -> its schedule
    buttons = [b for row in msg["attachments"][0]["payload"]["buttons"] for b in row]
    park_btn = next(b for b in buttons if "Парк Победы" in b["text"])
    await handler.handle_update(session, _cb_update(park_btn["payload"]), client)
    sched = client.screens[-1]
    assert "Парк Победы" in sched["text"]
    assert "Зарядка" in sched["text"]
    assert "Волейбол" in sched["text"]
    assert "Йога" not in sched["text"]  # other location
    # back to the parks picker
    rows = sched["attachments"][0]["payload"]["buttons"]
    back = [b for b in rows[-1] if b["text"].startswith("◀️")]
    assert back and back[0]["payload"] == "mass:sched:parks"


async def test_grounds_picker_uses_grounds_block(session):
    _mk_event(session, title="Футбол", event_type="mass", block="grounds",
              category="футбол", location="Площадка 5")
    _mk_event(session, title="Зарядка", event_type="mass", block="parks",
              category="зарядка", location="Парк Победы")
    await session.commit()
    client = FakeClient()
    await handler.handle_update(session, _cb_update("mass:sched:grounds"), client)
    texts = [b["text"] for row in client.screens[-1]["attachments"][0]["payload"]["buttons"] for b in row]
    assert any("Площадка 5" in t for t in texts)
    assert not any("Парк Победы" in t for t in texts)


# ---------- ice screen ----------

async def test_ice_screen_three_pages(session):
    from app.services.pages import seed_info_pages
    await seed_info_pages(session)
    client = FakeClient()
    await handler.handle_update(session, _cb_update("mass:sched:ice"), client)
    msg = client.screens[-1]
    payloads = _payloads(msg["attachments"])
    assert any(p.startswith("pg:ice-red-machine") for p in payloads)
    assert any(p.startswith("pg:ice-pestovo-booking") for p in payloads)
    assert any(p.startswith("pg:ice-arena") for p in payloads)


async def test_info_page_back_to_parent(session):
    from app.services.pages import seed_info_pages
    await seed_info_pages(session)
    client = FakeClient()
    await handler.handle_update(session, _cb_update("pg:ice-arena:ice"), client)
    msg = client.screens[-1]
    rows = msg["attachments"][0]["payload"]["buttons"]
    back = [b for b in rows[-1] if b["text"].startswith("◀️")]
    assert back and back[0]["payload"] == "mass:sched:ice"


async def test_gto_page_back_to_mass(session):
    from app.services.pages import seed_info_pages
    await seed_info_pages(session)
    client = FakeClient()
    await handler.handle_update(session, _cb_update("pg:gto:mass"), client)
    msg = client.screens[-1]
    rows = msg["attachments"][0]["payload"]["buttons"]
    back = [b for b in rows[-1] if b["text"].startswith("◀️")]
    assert back and back[0]["payload"] == "mass"


# ---------- longevity ----------

async def test_longevity_flow(session):
    ev = _mk_event(session, title="Скандинавская ходьба 55+", event_type="mass", block="longevity",
              category="скандинавская ходьба", recurrence_kind="weekly", recurrence_days="tue")
    _mk_event(session, title="Зарядка в парке", event_type="mass", block="parks", category="зарядка")
    await session.commit()
    await session.refresh(ev)
    from app.services.recurrence import generate_occurrences
    await generate_occurrences(session, ev)
    client = FakeClient()
    await handler.handle_update(session, _cb_update("mass:long"), client)
    msg = client.screens[-1]
    texts = [b["text"] for row in msg["attachments"][0]["payload"]["buttons"] for b in row]
    assert any("скандинавская ходьба" in t for t in texts)
    assert not any("зарядка" in t.lower() for t in texts)
    buttons = [b for row in msg["attachments"][0]["payload"]["buttons"] for b in row]
    sport_btn = next(b for b in buttons if "скандинавская" in b["text"])
    await handler.handle_update(session, _cb_update(sport_btn["payload"]), client)
    afisha = client.screens[-1]
    assert "Скандинавская ходьба 55+" in afisha["text"]
    rows = afisha["attachments"][0]["payload"]["buttons"]
    back = [b for b in rows[-1] if b["text"].startswith("◀️")]
    assert back and back[0]["payload"] == "mass:long"


# ---------- recurring card ----------

async def _make_weekly(session, title="Зарядка", block="parks", location="Парк Победы"):
    ev = _mk_event(session, title=title, event_type="mass", block=block,
                   category="зарядка", location=location,
                   recurrence_kind="weekly", recurrence_days="mon,thu", days=1)
    await session.commit()
    await session.refresh(ev)
    from app.services.recurrence import generate_occurrences
    await generate_occurrences(session, ev)
    await session.refresh(ev)
    return ev


async def test_recurring_card_shows_schedule(session):
    ev = await _make_weekly(session)
    from app.services import event_ref
    client = FakeClient()
    await handler.handle_update(session, _cb_update(f"ev:view:{event_ref(ev)}"), client)
    msg = client.screens[-1]
    assert "Расписание" in msg["text"]
    # occurrences rendered as lines with dates
    assert msg["text"].count("🕐") >= 1
    # occrem buttons present for scheduled dates
    payloads = _payloads(msg["attachments"])
    assert any(p.startswith("occrem:") for p in payloads)
    for p in payloads:
        assert len(p) <= 64


async def test_recurring_card_cancelled_occurrence_marked(session):
    ev = await _make_weekly(session)
    occs = (await session.execute(
        select(EventOccurrence).where(EventOccurrence.event_id == ev.id)
        .order_by(EventOccurrence.starts_at)
    )).scalars().all()
    from app.services.recurrence import cancel_occurrence
    await cancel_occurrence(session, occs[0], "плохая погода")
    from app.services import event_ref
    client = FakeClient()
    await handler.handle_update(session, _cb_update(f"ev:view:{event_ref(ev)}"), client)
    text = client.screens[-1]["text"]
    assert "❌" in text


async def test_card_status_and_format_lines(session):
    from app.models import EventStatus
    ev = _mk_event(session, title="Турнир", event_type="competition", category="самбо")
    ev.status = EventStatus.registration
    ev.format = "командный"
    session.add(ev)
    await session.commit()
    from app.services import event_ref
    client = FakeClient()
    await handler.handle_update(session, _cb_update(f"ev:view:{event_ref(ev)}"), client)
    text = client.screens[-1]["text"]
    assert "🟢 Регистрация открыта" in text
    assert "командный" in text


async def test_recurring_track_note_mentions_schedule_changes(session):
    ev = await _make_weekly(session)
    from app.services import event_ref
    client = FakeClient()
    await handler.handle_update(session, _cb_update(f"ev:fav:{event_ref(ev)}"), client)
    note = client.answered[-1]["notification"]
    assert "изменения" in note.lower() or "расписания" in note.lower()


# ---------- occrem toggle ----------

async def test_occrem_toggle_creates_and_removes(session):
    ev = await _make_weekly(session)
    occ = (await session.execute(
        select(EventOccurrence).where(EventOccurrence.event_id == ev.id)
        .order_by(EventOccurrence.starts_at)
    )).scalars().first()
    client = FakeClient()
    payload = f"occrem:{occ.id.hex}"
    await handler.handle_update(session, _cb_update(payload), client)
    assert client.answered[-1]["notification"]
    rems = (await session.execute(
        select(Reminder).where(Reminder.occurrence_id == occ.id, Reminder.status == ReminderStatus.pending)
    )).scalars().all()
    assert len(rems) >= 1
    # fire_at derived from the occurrence time, not the event
    assert all(r.fire_at < occ.starts_at for r in rems)
    # toggle off
    client2 = FakeClient()
    upd = _cb_update(payload)
    await handler.handle_update(session, upd, client2)
    rems2 = (await session.execute(
        select(Reminder).where(Reminder.occurrence_id == occ.id, Reminder.status == ReminderStatus.pending)
    )).scalars().all()
    assert rems2 == []


async def test_occrem_payload_in_card_roundtrip(session):
    ev = await _make_weekly(session)
    from app.services import event_ref
    client = FakeClient()
    await handler.handle_update(session, _cb_update(f"ev:view:{event_ref(ev)}"), client)
    msg = client.screens[-1]
    payloads = _payloads(msg["attachments"])
    occrem = next(p for p in payloads if p.startswith("occrem:"))
    # pressing it re-renders the card
    await handler.handle_update(session, _cb_update(occrem), client)
    assert client.screens[-1] is not None
    assert ev.title in client.screens[-1]["text"]


# ---------- recurring afisha display ----------

async def test_afisha_recurring_shows_next_occurrence_date(session):
    ev = await _make_weekly(session)
    from app.services.recurrence import next_occurrence
    occ = await next_occurrence(session, ev)
    assert occ is not None
    client = FakeClient()
    await handler.handle_update(session, _cb_update("mass:events"), client)  # wrong scope; use parks schedule instead
    # use global list to check display date
    await handler.handle_update(session, _cb_update("ev:list:0"), client)
    msg = client.screens[-1]
    assert ev.title in msg["text"]
    # line shows the occurrence weekday/date
    occ_local = occ.starts_at.astimezone(ui.MSK) if occ.starts_at.tzinfo else occ.starts_at.replace(tzinfo=timezone.utc).astimezone(ui.MSK)
    assert occ_local.strftime("%d.%m") in msg["text"]


# ---------- worker occurrence delivery ----------

async def test_worker_occurrence_reminder_uses_occ_time_and_skips_cancelled(session):
    from worker import resolve_reminder_delivery
    ev = await _make_weekly(session)
    occs = (await session.execute(
        select(EventOccurrence).where(EventOccurrence.event_id == ev.id)
        .order_by(EventOccurrence.starts_at)
    )).scalars().all()
    occ = occs[0]
    from app.models import User
    user = User(max_user_id=999)
    session.add(user)
    await session.commit()
    rem = Reminder(user_id=user.id, event_id=ev.id, occurrence_id=occ.id,
                   fire_at=datetime.now(timezone.utc), lead_minutes=120)
    session.add(rem)
    await session.commit()

    starts, skip = await resolve_reminder_delivery(session, rem)
    assert not skip
    assert abs((starts - occ.starts_at.replace(tzinfo=timezone.utc)).total_seconds()) < 60

    from app.services.recurrence import cancel_occurrence
    await cancel_occurrence(session, occ, "storm")
    await session.refresh(rem)
    starts, skip = await resolve_reminder_delivery(session, rem)
    assert skip


# ---------- free text still works ----------

async def test_free_text_sport_still_works(session):
    _mk_event(session, title="Турнир по самбо", event_type="competition", category="самбо")
    await session.commit()
    client = FakeClient()
    upd = {"update_type": "message_created",
           "message": {"sender": {"user_id": 42}, "body": {"text": "самбо"}}}
    await handler.handle_update(session, upd, client)
    assert client.sent
    assert "самбо" in client.sent[0]["text"].lower()


# ---------- gto / ice afisha branches (Анна 2026-12: block events hidden) ----------

async def test_gto_section_hub_two_entries(session):
    client = FakeClient()
    await handler.handle_update(session, _cb_update("mass:gto"), client)
    msg = client.screens[-1]
    payloads = _payloads(msg["attachments"])
    assert "mass:gto:events" in payloads
    assert "pg:gto:gto" in payloads
    rows = msg["attachments"][0]["payload"]["buttons"]
    back = [b for b in rows[-1] if b["text"].startswith("◀️")]
    assert back and back[0]["payload"] == "mass"


async def test_gto_afisha_shows_only_gto_block(session):
    _mk_event(session, title="Сдача нормативов ГТО", event_type="mass", block="gto",
              category="гто", days=5)
    _mk_event(session, title="Народный забег", event_type="mass", block="mass_events",
              category="бег", days=5)
    _mk_event(session, title="Зарядка в парке", event_type="mass", block="parks",
              category="зарядка", days=5)
    _mk_event(session, title="Турнир по самбо", event_type="competition",
              category="самбо", days=5)
    await session.commit()
    client = FakeClient()
    await handler.handle_update(session, _cb_update("mass:gto:events"), client)
    msg = client.screens[-1]
    assert "Сдача нормативов ГТО" in msg["text"]
    assert "Народный забег" not in msg["text"]
    assert "Зарядка в парке" not in msg["text"]
    assert "Турнир по самбо" not in msg["text"]
    # default period month, like mass:events
    assert "месяц" in msg["text"].lower()
    # back from the gto afisha = the ГТО section hub
    rows = msg["attachments"][0]["payload"]["buttons"]
    back = [b for b in rows[-1] if b["text"].startswith("◀️")]
    assert back and back[0]["payload"] == "mass:gto"


async def test_gto_afisha_scope_in_filter_buttons(session):
    """Paging/filter buttons of the gto feed must carry scope 'g' so edit-mode
    ev:fl navigation stays inside the block."""
    _mk_event(session, title="Сдача нормативов ГТО", event_type="mass", block="gto",
              category="гто", days=5)
    await session.commit()
    client = FakeClient()
    await handler.handle_update(session, _cb_update("mass:gto:events"), client)
    payloads = _payloads(client.screens[-1]["attachments"])
    ev_fl = [p for p in payloads if p.startswith(("ev:fl:", "ev:fcat:", "ev:fper:", "ev:fage:"))]
    assert ev_fl, payloads
    # filter-bar payloads derive from the state: the list payload carries :g scope
    state = ui.FilterState(per="m", scope="g")
    assert state.list_payload(0) in payloads or any(p.endswith(":g") for p in ev_fl)


async def test_gto_info_page_still_reachable_and_backs_to_hub(session):
    from app.services.pages import seed_info_pages
    await seed_info_pages(session)
    client = FakeClient()
    await handler.handle_update(session, _cb_update("pg:gto:gto"), client)
    msg = client.screens[-1]
    assert "ГТО" in msg["text"]
    rows = msg["attachments"][0]["payload"]["buttons"]
    back = [b for b in rows[-1] if b["text"].startswith("◀️")]
    assert back and back[0]["payload"] == "mass:gto"


async def test_legacy_pg_gto_mass_still_works(session):
    """Old pg:gto:mass buttons already posted in chats must keep answering."""
    from app.services.pages import seed_info_pages
    await seed_info_pages(session)
    client = FakeClient()
    await handler.handle_update(session, _cb_update("pg:gto:mass"), client)
    msg = client.screens[-1]
    assert "ГТО" in msg["text"]
    rows = msg["attachments"][0]["payload"]["buttons"]
    back = [b for b in rows[-1] if b["text"].startswith("◀️")]
    assert back and back[0]["payload"] == "mass"


async def test_ice_view_has_afisha_entry(session):
    from app.services.pages import seed_info_pages
    await seed_info_pages(session)
    client = FakeClient()
    await handler.handle_update(session, _cb_update("mass:sched:ice"), client)
    msg = client.screens[-1]
    payloads = _payloads(msg["attachments"])
    assert "mass:sched:ice:events" in payloads
    # rink info pages are still there
    assert any(p.startswith("pg:ice-red-machine") for p in payloads)


async def test_ice_afisha_shows_only_ice_block(session):
    _mk_event(session, title="Красная машина: занятие", event_type="mass", block="ice",
              category="хоккей", days=5)
    _mk_event(session, title="Зарядка в парке", event_type="mass", block="parks",
              category="зарядка", days=5)
    _mk_event(session, title="Сдача нормативов ГТО", event_type="mass", block="gto",
              category="гто", days=5)
    await session.commit()
    client = FakeClient()
    await handler.handle_update(session, _cb_update("mass:sched:ice:events"), client)
    msg = client.screens[-1]
    assert "Красная машина: занятие" in msg["text"]
    assert "Зарядка в парке" not in msg["text"]
    assert "Сдача нормативов ГТО" not in msg["text"]
    # back from the ice afisha = the rink picker
    rows = msg["attachments"][0]["payload"]["buttons"]
    back = [b for b in rows[-1] if b["text"].startswith("◀️")]
    assert back and back[0]["payload"] == "mass:sched:ice"


async def test_scoped_afisha_entries_are_append(session):
    """Section entries to gto/ice feeds append a new message, like mass:events;
    inside the feed ev:fl paging stays edit-in-place."""
    from app.bot.handler import _callback_reply
    from app.models import User
    user = User(max_user_id=77, first_name="Тест")
    session.add(user)
    await session.commit()
    for payload in ("mass:gto", "mass:gto:events", "mass:sched:ice:events"):
        *_, mode = await _callback_reply(session, {"payload": payload}, user)
        assert mode == "append", payload
    *_, mode = await _callback_reply(session, {"payload": "ev:fl:-1:m:x:0:g"}, user)
    assert mode == "edit"
    *_, mode = await _callback_reply(session, {"payload": "ev:fl:-1:m:x:0:i"}, user)
    assert mode == "edit"


async def test_evfl_scoped_gto_feed_roundtrip(session):
    """A legacy/new ev:fl payload with scope g paginates inside block gto only."""
    _mk_event(session, title="Сдача нормативов ГТО", event_type="mass", block="gto",
              category="гто", days=5)
    _mk_event(session, title="Народный забег", event_type="mass", block="mass_events",
              category="бег", days=5)
    await session.commit()
    client = FakeClient()
    await handler.handle_update(session, _cb_update("ev:fl:-1:m:x:0:g"), client)
    msg = client.screens[-1]
    assert "Сдача нормативов ГТО" in msg["text"]
    assert "Народный забег" not in msg["text"]


async def test_pg_sub_red_machine_not_broken(session):
    """The red-machine update subscription toggle still re-renders the page."""
    from app.services.pages import seed_info_pages
    await seed_info_pages(session)
    client = FakeClient()
    await handler.handle_update(session, _cb_update("pg:sub:ice-red-machine:ice"), client)
    assert client.answered[-1]["notification"]
    assert client.screens[-1] is not None
    rows = client.screens[-1]["attachments"][0]["payload"]["buttons"]
    back = [b for b in rows[-1] if b["text"].startswith("◀️")]
    assert back and back[0]["payload"] == "mass:sched:ice"
