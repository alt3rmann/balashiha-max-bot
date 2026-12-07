"""Sport category dictionary and normalization.

Single source of truth shared by the admin form and the Google Sheets
importer so that 'Футбол', 'ФУТБОЛ', 'футбол' end up as one category and
bot filters / subscriptions match regardless of who typed what.
"""
import re

# Canonical spellings of known sports: lower-case key -> display form.
SPORT_CANONICAL = {
    "футбол": "футбол",
    "мини-футбол": "мини-футбол",
    "мини футбол": "мини-футбол",
    "хоккей": "хоккей",
    "бег": "бег",
    "лыжи": "лыжи",
    "лыжные гонки": "лыжные гонки",
    "плавание": "плавание",
    "самбо": "самбо",
    "дзюдо": "дзюдо",
    "бокс": "бокс",
    "волейбол": "волейбол",
    "баскетбол": "баскетбол",
    "шахматы": "шахматы",
    "теннис": "теннис",
    "настольный теннис": "настольный теннис",
    "фигурное катание": "фигурное катание",
    "скандинавская ходьба": "скандинавская ходьба",
    "гто": "ГТО",
    "офп": "ОФП",
    "тхэквондо": "тхэквондо",
    "киокусинкай": "киокусинкай",
    "карате": "карате",
    "гимнастика": "гимнастика",
    "велосипед": "велосипед",
    "велоспорт": "велоспорт",
    "пулевая стрельба": "пулевая стрельба",
    "стрельба": "стрельба",
    "армрестлинг": "армрестлинг",
    "пауэрлифтинг": "пауэрлифтинг",
    "турнир по настольным играм": "настольные игры",
    "настольные игры": "настольные игры",
}

BASE_SPORT_SUGGESTIONS = sorted(set(SPORT_CANONICAL.values()))


def normalize_category(raw: str | None) -> str | None:
    """Normalize sport category: strip, collapse spaces, canonical spelling,
    lower-case for new values (consistent filter keys in the bot)."""
    if not raw:
        return None
    val = re.sub(r"\s+", " ", raw.strip())
    if not val:
        return None
    canon = SPORT_CANONICAL.get(val.lower())
    if canon:
        return canon
    # new sport: lower-case unless it looks like an acronym (all-caps abbr)
    if val.isupper() and len(val) <= 6:
        return val
    return val.lower()
