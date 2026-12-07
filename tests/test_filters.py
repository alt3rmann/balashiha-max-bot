"""Event filters: payload (de)serialization, service filtering, filter-aware UI."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import services
from app.bot import ui
from app.models import Event
from tests.test_ui import FakeClient, _callback_update
from app.bot import handler


def _mk(session, i, *, title=None, category=None, starts=None, ends=None, age=None):
    ev = Event(
        external_id=f"flt-{i}",
        title=title or f"Событие {i}",
        category=category,
        starts_at=starts or (datetime.now(timezone.utc) + timedelta(days=i + 1)),
        ends_at=ends,
        age=age,
    )
    session.add(ev)
    return ev


# ---------- filter state serialization ----------

def test_filter_state_roundtrip():
    st = ui.FilterState(cat=3, per="w", age="k", offset=10)
    assert st.list_payload() == "ev:fl:3:w:k:10"
    parsed = ui.parse_filter_code("3:w:k:10")
    assert parsed == st


def test_filter_state_defaults_and_garbage():
    assert ui.parse_filter_code("") == ui.DEFAULT_FILTER
    assert ui.parse_filter_code("x:q:q:q") == ui.DEFAULT_FILTER
    assert ui.parse_filter_code("-1:a:x") == ui.DEFAULT_FILTER
    assert ui.parse_filter_code("2:m:s:bad") == ui.FilterState(cat=2, per="m", age="s")
    # negative offset clamped
    assert ui.parse_filter_code("-:a:x:-5").offset == 0


def test_picker_payload():
    st = ui.FilterState(cat=1, per="m", age="s")
    assert st.picker_payload("fcat") == "ev:fcat:1:m:s"
    assert len(st.list_payload(99)) <= 64


def test_parse_payload_routes_filter_actions():
    assert ui.parse_payload("ev:fl:3:w:k:10") == ("ev:fl", "3:w:k:10")
    assert ui.parse_payload("ev:fcat:1:a:x") == ("ev:fcat", "1:a:x")


# ---------- period bounds ----------

def test_period_bounds_msk():
    # 2026-06-05 20:00 UTC == 23:00 MSK
    now = datetime(2026, 6, 5, 20, 0, tzinfo=timezone.utc)
    start, end = ui.period_bounds("t", now)
    assert start == now
    assert end.astimezone(ui.MSK).date() == now.astimezone(ui.MSK).date()

    start, end = ui.period_bounds("d", now)
    assert start.astimezone(ui.MSK).date() == now.astimezone(ui.MSK).date() + timedelta(days=1)
    assert end.astimezone(ui.MSK).hour == 23

    _, end_w = ui.period_bounds("w", now)
    assert (end_w.astimezone(ui.MSK).date() - now.astimezone(ui.MSK).date()).days == 7
    _, end_m = ui.period_bounds("m", now)
    assert (end_m.astimezone(ui.MSK).date() - now.astimezone(ui.MSK).date()).days == 30
    _, end_a = ui.period_bounds("a", now)
    assert end_a is None


# ---------- age parsing / service filtering ----------

def test_parse_age_range():
    assert services.parse_age_range("6-12") == (6, 12)
    assert services.parse_age_range(" 18 - 54 ") == (18, 54)
    assert services.parse_age_range(None) is None
    assert services.parse_age_range("") is None
    assert services.parse_age_range("6+") is None
    assert services.parse_age_range("взрослые") is None
    # swapped bounds normalize
    assert services.parse_age_range("12-6") == (6, 12)


async def test_filtered_by_age(session):
    _mk(session, 1, title="kids", age="6-12")
    _mk(session, 2, title="teens", age="13-17")
    _mk(session, 3, title="adults", age="18-54")
    _mk(session, 4, title="seniors", age="55-70")
    _mk(session, 5, title="any", age=None)
    _mk(session, 6, title="weird", age="6+")
    await session.commit()

    kids = await services.list_events_filtered(session, age_max=12)
    assert {e.title for e in kids} == {"kids", "any", "weird"}

    adults = await services.list_events_filtered(session, age_min=18, age_max=54)
    # 'teens' 13-17 does NOT overlap 18-54; 'seniors' 55-70 does not either
    assert {e.title for e in adults} == {"adults", "any", "weird"}

    seniors = await services.list_events_filtered(session, age_min=55)
    assert {e.title for e in seniors} == {"seniors", "any", "weird"}


async def test_filtered_by_text(session):
    _mk(session, 1, title="Турнир по шахматам", category="спорт")
    _mk(session, 2, title="Мастер-класс", category="шахматы")
    _mk(session, 3, title="Балет", category="культура")
    await session.commit()

    by_title = await services.list_events_filtered(session, text="турнир")
    assert [e.title for e in by_title] == ["Турнир по шахматам"]
    by_cat = await services.list_events_filtered(session, text="ШАХМАТ")
    assert {e.title for e in by_cat} == {"Турнир по шахматам", "Мастер-класс"}


async def test_filtered_by_period_window(session):
    now = datetime.now(timezone.utc)
    _mk(session, 1, title="soon", starts=now + timedelta(hours=2))
    _mk(session, 2, title="in3d", starts=now + timedelta(days=3))
    _mk(session, 3, title="in20d", starts=now + timedelta(days=20))
    _mk(session, 4, title="long", starts=now + timedelta(days=20),
        ends=now + timedelta(days=40))
    await session.commit()

    week_end = now + timedelta(days=7)
    week = await services.list_events_filtered(session, end=week_end)
    assert {e.title for e in week} == {"soon", "in3d"}

    month_end = now + timedelta(days=30)
    month = await services.list_events_filtered(session, end=month_end)
    assert {e.title for e in month} == {"soon", "in3d", "in20d", "long"}

    # window after start but before end: event 'long' overlaps it
    late = await services.list_events_filtered(
        session, start=now + timedelta(days=25), end=now + timedelta(days=26))
    assert {e.title for e in late} == {"long"}


async def test_filtered_pagination(session):
    for i in range(8):
        _mk(session, i, age="18-99")
    _mk(session, 20, title="other", age="0-3")
    await session.commit()

    page1 = await services.list_events_filtered(session, age_min=18, limit=5, offset=0)
    page2 = await services.list_events_filtered(session, age_min=18, limit=5, offset=5)
    assert len(page1) == 5 and len(page2) == 3
    assert page1[0].title != "other" and "other" not in [e.title for e in page2]


# ---------- UI with filter ----------

async def test_events_list_shows_filter_bar(session):
    for i in range(6):
        _mk(session, i)
    await session.commit()
    events = (await session.execute(select(Event).order_by(Event.starts_at))).scalars().all()

    st = ui.FilterState(cat=-1, per="w", age="x")
    text, att = ui.events_list_view(
        list(events)[:5], 0, has_more=True, filter_state=st,
        title="📅 Афиша: неделя")
    rows = att[0]["payload"]["buttons"]
    # two-row filter bar: [sport, period] / [age, reset?]
    assert [b["payload"] for b in rows[0]] == ["ev:fcat:-1:w:x", "ev:fper:-1:w:x"]
    assert rows[1][0]["payload"] == "ev:fage:-1:w:x"
    # active filter (per=w) -> reset button present
    assert "ev:fl:-1:a:x:0" in [b["payload"] for b in rows[1]]
    nav = att[0]["payload"]["buttons"][-1]
    assert "ev:fl:-1:w:x:5" in [b["payload"] for b in nav]
    assert "неделя" in text


async def test_picker_views():
    st = ui.FilterState(cat=0, per="a", age="x")
    text, att = ui.category_picker_view(["спорт", "танцы"], st)
    rows = att[0]["payload"]["buttons"]
    assert rows[0][0]["text"].startswith("✓")
    assert rows[0][0]["payload"] == "ev:fl:0:a:x:0"
    assert rows[1][0]["payload"] == "ev:fl:1:a:x:0"
    assert rows[2][0]["payload"] == "ev:fl:-1:a:x:0"  # «Все»

    _, att = ui.period_picker_view(st)
    payloads = [b["payload"] for row in att[0]["payload"]["buttons"] for b in row]
    assert "ev:fl:0:t:x:0" in payloads and "ev:fl:0:m:x:0" in payloads

    _, att = ui.age_picker_view(st)
    payloads = [b["payload"] for row in att[0]["payload"]["buttons"] for b in row]
    assert "ev:fl:0:a:k:0" in payloads and "ev:fl:0:a:s:0" in payloads


async def test_filter_label():
    cats = ["скандинавская ходьба", "шахматы"]
    st = ui.FilterState(cat=0, per="w", age="k")
    assert ui.filter_label(st, cats) == "скандинавская ходьба · неделя · дети (до 12)"
    assert ui.filter_label(ui.DEFAULT_FILTER, cats) == ""


# ---------- handler dispatch ----------

async def test_callback_filtered_list(session, seed_event):
    client = FakeClient()
    await handler.handle_update(session, _callback_update("ev:fl:-1:a:x:0"), client)
    msg = client.answered[0]["message"]
    assert msg["text"].startswith("📅 Афиша")
    bar = msg["attachments"][0]["payload"]["buttons"][0]
    assert bar[0]["payload"].startswith("ev:fcat:")
    assert seed_event.title in msg["text"]


async def test_callback_age_filter_excludes(session):
    _mk(session, 1, title="Детский праздник", age="4-8")
    _mk(session, 2, title="Взрослая лига", age="18-54")
    await session.commit()
    client = FakeClient()
    await handler.handle_update(session, _callback_update("ev:fl:-1:a:k:0"), client)
    msg = client.answered[0]["message"]
    assert "Детский праздник" in msg["text"]
    assert "Взрослая лига" not in msg["text"]
    assert "дети" in msg["text"]


async def test_callback_picker_and_reset(session, seed_event):
    client = FakeClient()
    await handler.handle_update(session, _callback_update("ev:fper:-1:a:x"), client)
    msg = client.answered[0]["message"]
    assert "период" in msg["text"].lower()
    payloads = [b["payload"] for row in msg["attachments"][0]["payload"]["buttons"] for b in row]
    assert "ev:fl:-1:w:x:0" in payloads

    await handler.handle_update(session, _callback_update("ev:fl:-1:w:x:0"), client)
    rows = client.answered[-1]["message"]["attachments"][0]["payload"]["buttons"]
    reset_payloads = [b["payload"] for row in rows for b in row if "Сбросить" in b["text"]]
    assert "ev:fl:-1:a:x:0" in reset_payloads  # ❌ reset


async def test_events_command_text_search(session):
    _mk(session, 1, title="Скандинавская ходьба", category="спорт")
    _mk(session, 2, title="Балет", category="культура")
    await session.commit()
    client = FakeClient()
    upd = {
        "update_type": "message_created",
        "message": {"sender": {"user_id": 8}, "body": {"text": "/events балет"}},
    }
    await handler.handle_update(session, upd, client)
    text = client.sent[0]["text"]
    assert "Балет" in text and "Скандинавская" not in text
