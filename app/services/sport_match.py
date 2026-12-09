"""Free-text sport recognition for the bot.

Users type things like "самбо", "хочу на хоккей", "футболл" (typo) and expect
the afisha filtered by that sport. The category set is small and closed
(~10-30 values), so instead of a heavy NLU we do three cheap layers:

1. normalize: lowercase, strip filler words, collapse whitespace/punctuation
2. synonym lookup: hand-written alias map onto known categories
   (inflections, colloquial names, compound categories split by comma)
3. fuzzy match: rapidfuzz ratio against synonyms+categories, catching
   1-2-char typos — the majority of real-world misspellings

Matching is always against categories that actually exist in the DB, so
synonyms pointing at absent sports simply never fire. Ambiguity is not an
error: the caller gets up to 3 candidates and offers them as buttons —
in a bot UI a tap beats any recognition confidence score.
"""

import re
from dataclasses import dataclass

from rapidfuzz import fuzz

from .sports import normalize_category

# filler words people wrap around the sport name; stripped before matching
FILLER = re.compile(
    r"\b(хочу|хотелось|хотим|интересует|интересуют|интересен|интересна|мне|нам|на|по|про|"
    r"какой|какие|есть|ли|что|где|когда|посмотреть|найди|найти|покажи|покажите|"
    r"подскажи|подскажите|вид|виды|спорта|спорт|спортивные|спортивный|мероприятия|"
    r"мероприятие|афиша|афишу|события|событие|сходить|пойти|записаться|заниматься|"
    r"пожалуйста|можно|а|и|в|во|для|бы)\b",
    re.IGNORECASE,
)

# alias -> canonical hint. Keys are normalized (lower, single spaces).
# Covers inflections, common misspellings of letters layout, colloquial forms.
SPORT_ALIASES: dict[str, str] = {
    # футбол / мини-футбол
    "футбол": "футбол",
    "футбик": "футбол",
    "футзал": "мини-футбол",
    "футзалка": "мини-футбол",
    "мини футбол": "мини-футбол",
    "мини-футбол": "мини-футбол",
    "минифутбол": "мини-футбол",
    # хоккей
    "хоккей": "хоккей",
    "хоккея": "хоккей",
    "хоккей с шайбой": "хоккей",
    "шайба": "хоккей",
    # бег
    "бег": "бег",
    "беговые": "бег",
    "бега": "бег",
    "забег": "бег",
    "забеги": "бег",
    "марафон": "бег",
    "марафоны": "бег",
    "полумарафон": "бег",
    "кросс": "бег",
    "кроссы": "бег",
    # лыжи
    "лыжи": "лыжные гонки",
    "лыжные": "лыжные гонки",
    "лыжные гонки": "лыжные гонки",
    "лыжня": "лыжные гонки",
    # плавание
    "плавание": "плавание",
    "плаванья": "плавание",
    "поплавать": "плавание",
    "бассейн": "плавание",
    # самбо
    "самбо": "самбо",
    "борьба самбо": "самбо",
    # дзюдо
    "дзюдо": "дзюдо",
    "dzyudo": "дзюдо",
    # единоборства общее
    "борьба": "самбо",
    "единоборства": "самбо",
    # бокс
    "бокс": "бокс",
    "бокса": "бокс",
    # тхэквондо
    "тхэквондо": "тхэквондо",
    "тхеквондо": "тхэквондо",
    "тэквондо": "тхэквондо",
    "taekwondo": "тхэквондо",
    # киокусинкай / карате
    "киокусинкай": "киокусинкай",
    "киокушинкай": "киокусинкай",
    "киокушин": "киокусинкай",
    "карате": "карате",
    "каратэ": "карате",
    # волейбол / баскетбол
    "волейбол": "волейбол",
    "волей": "волейбол",
    "баскетбол": "баскетбол",
    "баскет": "баскетбол",
    # шахматы
    "шахматы": "шахматы",
    "шахмат": "шахматы",
    # теннис
    "теннис": "теннис",
    "настольный теннис": "настольный теннис",
    "настолка": "настольный теннис",
    "пинг-понг": "настольный теннис",
    "пинг понг": "настольный теннис",
    "большой теннис": "теннис",
    # скандинавская ходьба
    "скандинавская ходьба": "скандинавская ходьба",
    "скандинавская": "скандинавская ходьба",
    "нордическая ходьба": "скандинавская ходьба",
    "нордическая": "скандинавская ходьба",
    "северная ходьба": "скандинавская ходьба",
    "ходьба": "скандинавская ходьба",
    "nordic walking": "скандинавская ходьба",
    # ГТО / ОФП
    "гто": "ГТО",
    "нормы гто": "ГТО",
    "офп": "ОФП",
    "физподготовка": "ОФП",
    # прочее
    "фигурное катание": "фигурное катание",
    "фигурка": "фигурное катание",
    "гимнастика": "гимнастика",
    "велосипед": "велосипед",
    "велоспорт": "велоспорт",
    "вело": "велоспорт",
    "стрельба": "стрельба",
    "пулевая стрельба": "пулевая стрельба",
    "армрестлинг": "армрестлинг",
    "армреслинг": "армрестлинг",
    "пауэрлифтинг": "пауэрлифтинг",
    "настольные игры": "настольные игры",
    "настолки": "настольные игры",
}

# fuzzy acceptance: score >= strong -> confident single match;
# score >= weak -> candidate for the "did you mean" buttons
FUZZY_STRONG = 86
FUZZY_WEAK = 72
MAX_CANDIDATES = 3


@dataclass(frozen=True)
class SportMatch:
    category: str  # canonical category as stored in DB
    score: float   # 100 = exact synonym hit


def normalize_text(text: str) -> str:
    """Lowercase, drop filler words and punctuation, collapse spaces."""
    val = text.lower().replace("ё", "е")
    val = re.sub(r"[^\w\s-]", " ", val, flags=re.UNICODE)
    val = FILLER.sub(" ", val)
    val = re.sub(r"[\s-]+", " ", val).strip()
    return val


def _category_variants(category: str) -> list[str]:
    """A DB category can be compound ('мини-футбол, хоккей') — its parts are
    independent match targets, since a person asks about one sport."""
    parts = [p.strip() for p in category.split(",") if p.strip()]
    return parts or [category]


def recognize_any(text: str) -> str | None:
    """Recognize a sport the user means even if it is absent from the DB.

    Uses the alias map + fuzzy against alias keys only (not DB categories),
    so 'футбол' is recognized as football even when the afisha only has
    мини-футбол. Returns the canonical alias target, or None."""
    norm = normalize_text(text)
    if not norm:
        return None
    best: tuple[str, float] | None = None
    for alias, canon in SPORT_ALIASES.items():
        anorm = alias.lower().replace("ё", "е")
        score = 0.0
        if norm == anorm:
            score = 100.0
        elif len(anorm) >= 3 and re.search(rf"(?<!\w){re.escape(anorm)}(?!\w)", norm):
            score = 97.0
        elif len(anorm) >= 3:
            score = max(
                fuzz.ratio(norm, anorm),
                max((fuzz.ratio(tok, anorm) for tok in norm.split() if len(tok) >= 3), default=0.0),
            )
        if score >= FUZZY_STRONG and (best is None or score > best[1]):
            best = (canon, score)
    return normalize_category(best[0]) if best else None


def match_sport(text: str, categories: list[str]) -> SportMatch | None:
    """Best confident match or None. Confident = exact/normalized hit or a
    fuzzy score >= FUZZY_STRONG with a clear margin."""
    cands = candidates(text, categories)
    if not cands:
        return None
    best = cands[0]
    if best.score < FUZZY_STRONG:
        return None
    # ambiguous tie at the top (e.g. 'футбол' hitting both футбол and
    # мини-футбол targets equally) is NOT confident — let the user tap
    if len(cands) > 1 and cands[1].score >= best.score - 3 and cands[1].category != best.category:
        if best.score < 100:
            return None
    return best


def candidates(text: str, categories: list[str]) -> list[SportMatch]:
    """Ranked candidate categories (deduped, up to MAX_CANDIDATES)."""
    norm = normalize_text(text)
    if not norm:
        return []

    # target phrase -> DB category it implies
    targets: dict[str, str] = {}
    for cat in categories:
        for variant in _category_variants(cat):
            targets[variant] = cat
    for alias, canon in SPORT_ALIASES.items():
        canon_norm = normalize_category(canon) or canon
        # alias fires only if some DB category contains the canonical form
        for cat in categories:
            variants = [v.lower() for v in _category_variants(cat)]
            if canon_norm.lower() in variants or cat.lower() == canon_norm.lower():
                targets.setdefault(alias, cat)
                break

    scored: dict[str, float] = {}

    # exact matches first (whole normalized text equals the target)
    for target, cat in targets.items():
        tnorm = target.lower().replace("ё", "е")
        if norm == tnorm:
            scored[cat] = max(scored.get(cat, 0), 100.0)

    # token-subset match: sport phrase fully contained in the text
    # ('интересует хоккей с детьми' -> 'хоккей'); requires the target to be
    # a standalone word sequence inside the normalized text
    for target, cat in targets.items():
        tnorm = target.lower().replace("ё", "е")
        if len(tnorm) >= 3 and re.search(rf"(?<!\w){re.escape(tnorm)}(?!\w)", norm):
            scored[cat] = max(scored.get(cat, 0), 97.0)

    # fuzzy against every target phrase
    for target, cat in targets.items():
        tnorm = target.lower().replace("ё", "е")
        if len(tnorm) < 3:
            continue
        score = max(
            fuzz.ratio(norm, tnorm),
            # compare just the sport-ish tail/head for longer inputs
            max((fuzz.ratio(tok, tnorm) for tok in norm.split() if len(tok) >= 3), default=0.0),
        )
        if score >= FUZZY_WEAK:
            scored[cat] = max(scored.get(cat, 0), float(score))

    ranked = sorted(scored.items(), key=lambda kv: -kv[1])
    return [SportMatch(category=c, score=s) for c, s in ranked[:MAX_CANDIDATES]]
