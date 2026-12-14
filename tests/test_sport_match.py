"""Free-text sport recognition tests: typos, inflections, filler words."""

from app.services.sport_match import candidates, match_sport, normalize_text

# categories mirroring the real prod set (plus a compound one)
CATS = [
    "бег",
    "ГТО",
    "лыжные гонки",
    "мини-футбол",
    "мини-футбол, хоккей",
    "самбо",
    "скандинавская ходьба",
    "тхэквондо",
    "хоккей",
    "киокусинкай",
    "ОФП",
]


def test_normalize_strips_filler():
    assert normalize_text("Хочу посмотреть, какие есть мероприятия по самбо!") == "самбо"
    assert normalize_text("интересует хоккей") == "хоккей"


def test_exact_sport():
    m = match_sport("хоккей", CATS)
    assert m is not None and m.category == "хоккей"
    m = match_sport("самбо", CATS)
    assert m is not None and m.category == "самбо"


def test_inflection_and_filler():
    m = match_sport("хочу на хоккей", CATS)
    assert m is not None and m.category == "хоккей"
    m = match_sport("интересуют забеги", CATS)
    assert m is not None and m.category == "бег"


def test_typos():
    m = match_sport("само", CATS)  # missing letter
    assert m is not None and m.category == "самбо"
    m = match_sport("хокей", CATS)  # missing к
    assert m is not None and m.category == "хоккей"
    m = match_sport("сабо", CATS)
    assert m is not None and m.category == "самбо"


def test_colloquial_aliases():
    m = match_sport("нордическая ходьба", CATS)
    assert m is not None and m.category == "скандинавская ходьба"
    m = match_sport("лыжи", CATS)
    assert m is not None and m.category == "лыжные гонки"
    m = match_sport("тэквондо", CATS)
    assert m is not None and m.category == "тхэквондо"


def test_compound_category_matches_one_part():
    # DB has 'мини-футбол, хоккей' — asking about мини-футбол hits it or the plain one
    m = match_sport("футзал", CATS)
    assert m is not None and "мини-футбол" in m.category


def test_ambiguous_football_is_not_confident():
    # 'футбол' hits both мини-футбол targets similarly — no confident answer,
    # the user should get buttons instead
    cands = candidates("футбол", CATS)
    assert len(cands) >= 1
    # but a plainly unrelated text yields nothing
    assert candidates("привет как дела", CATS) == []


def test_garbage_no_match():
    assert match_sport("сколько времени", CATS) is None
    assert match_sport("ааааа", CATS) is None
    assert match_sport("", CATS) is None


def test_only_existing_categories_match():
    # плавание has aliases but no such category in DB — nothing should fire
    assert match_sport("плавание", CATS) is None
    assert candidates("плавание", CATS) == []



# ---------- handler-level integration ----------


async def test_free_text_routes_to_filtered_afisha(session, seed_event):
    from app.bot.handler import _handle_command
    from app import services
    from app.models import User

    user = User(max_user_id=42, first_name="Тест")
    session.add(user)
    await session.commit()
    # seed_event has category 'спорт' — irrelevant here; add a самбо event
    from app.schemas import EventIn
    from datetime import datetime, timedelta, timezone
    await services.upsert_events(session, [EventIn(
        external_id="sambo-1", title="Турнир по самбо", category="самбо",
        starts_at=(datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),
    )])

    text, att = await _handle_command(session, "хочу на самбо", user)
    assert "Понял: «самбо»" in text
    assert "Турнир по самбо" in text


async def test_free_text_unknown_falls_back_to_search(session, seed_event):
    from app.bot.handler import _handle_command
    from app.models import User

    user = User(max_user_id=43, first_name="Тест")
    session.add(user)
    await session.commit()

    # 'праздник' is part of the seeded title, not a sport — plain text search
    text, att = await _handle_command(session, "праздник", user)
    assert "поиск" in text or "Спортивный праздник" in text


async def test_slash_commands_not_treated_as_sport(session):
    from app.bot.handler import _handle_command
    from app.models import User

    user = User(max_user_id=44, first_name="Тест")
    session.add(user)
    await session.commit()
    text, att = await _handle_command(session, "/help", user)
    assert "Привет" in text or "афишу" in text or "Афиша" in text



async def test_ambiguous_reply_buttons_are_valid_keyboard(session, seed_event):
    """Regression: candidate buttons must be wrapped in the inline_keyboard
    attachment envelope — a raw row list makes the MAX API reject the whole
    message with a 400 and the user sees silence."""
    from app.bot.handler import _handle_free_text
    from app.models import User
    from app.schemas import EventIn
    from app import services
    from datetime import datetime, timedelta, timezone

    user = User(max_user_id=45, first_name="Тест")
    session.add(user)
    await session.commit()
    await services.upsert_events(session, [EventIn(
        external_id="mf-1", title="Мини-футбол на площадке", category="мини-футбол",
        starts_at=(datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),
    )])

    text, att = await _handle_free_text(session, "футбол", user)
    assert att is not None, "expected candidate buttons"
    assert att[0].get("type") == "inline_keyboard", f"bad attachment shape: {att}"
    buttons = att[0]["payload"]["buttons"]
    labels = [b["text"] for row in buttons for b in row]
    assert any("мини-футбол" in lbl for lbl in labels)



# ---------- missing-sport honesty flow ----------


def test_recognize_any_independent_of_db():
    from app.services.sport_match import recognize_any
    # футбол есть в словаре, даже если в афише его нет
    assert recognize_any("футбол") == "футбол"
    assert recognize_any("хочу на футбол") == "футбол"
    assert recognize_any("как дела") is None


async def test_missing_sport_offers_subscription_not_substitute(session, seed_event):
    """'футбол' with only мини-футбол in the DB must honestly say there are
    no football events, offer a football subscription — and only then show
    мини-футбол as a labelled alternative, never as 'the answer'."""
    from app.bot.handler import _handle_free_text
    from app.models import User
    from app.schemas import EventIn
    from app import services
    from datetime import datetime, timedelta, timezone

    user = User(max_user_id=46, first_name="Тест")
    session.add(user)
    await session.commit()
    await services.upsert_events(session, [EventIn(
        external_id="mf-1", title="Мини-футбол для всех", category="мини-футбол",
        starts_at=(datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),
    )])

    text, att = await _handle_free_text(session, "футбол", user)
    assert "пока нет" in text
    assert "футбол" in text
    buttons = att[0]["payload"]["buttons"]
    payloads = [b["payload"] for row in buttons for b in row]
    labels = [b["text"] for row in buttons for b in row]
    # subscribe-to-football button present
    assert any(p.startswith("sub:any:футбол") for p in payloads)
    # мини-футбол offered only as alternative, after the honest message
    assert any("мини-футбол" in lbl for lbl in labels)
    assert "Похожее" in text


async def test_subscribe_any_callback(session, seed_event):
    from app.bot.handler import _callback_reply
    from app.models import User
    from app import services

    user = User(max_user_id=47, first_name="Тест")
    session.add(user)
    await session.commit()

    note, msg, att, mode = await _callback_reply(session, {"payload": "sub:any:футбол"}, user)
    assert "футбол" in (note or "")
    subs = await services.list_subscriptions(session, user)
    assert any(s.category == "футбол" for s in subs)


async def test_already_subscribed_missing_sport_no_dup_button(session, seed_event):
    from app.bot.handler import _handle_free_text
    from app.models import User
    from app import services

    user = User(max_user_id=48, first_name="Тест")
    session.add(user)
    await session.commit()
    await services.add_subscription(session, user, "футбол")

    text, att = await _handle_free_text(session, "футбол", user)
    assert "уже подписан" in text
    buttons = att[0]["payload"]["buttons"]
    payloads = [b["payload"] for row in buttons for b in row]
    assert not any(p.startswith("sub:any:") for p in payloads)



async def test_compound_category_event_reaches_part_subscriber(session):
    """Subscriber of 'хоккей' must be notified about an event categorized
    'мини-футбол, хоккей' — comma-joined categories match by any part."""
    from app.models import User
    from app.schemas import EventIn
    from app import services
    from app.services.broadcast import new_event_audience
    from sqlalchemy import select
    from app.models import Event
    from datetime import datetime, timedelta, timezone

    user = User(max_user_id=49, first_name="Тест")
    session.add(user)
    await session.commit()
    await services.add_subscription(session, user, "хоккей")

    await services.upsert_events(session, [EventIn(
        external_id="combo-1", title="Спартакиада", category="мини-футбол, хоккей",
        starts_at=(datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),
    )])
    ev = (await session.execute(select(Event).where(Event.external_id == "combo-1"))).scalar_one()
    audience = await new_event_audience(session, ev)
    assert user.id in [u.id for u in audience]
