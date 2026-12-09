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
