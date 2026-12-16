"""Render helpers for the MAX inline-keyboard UX.

Pure functions: build message texts, inline_keyboard attachments and parse
callback payloads. No I/O — unit-testable without a client or DB.

Callback payload grammar (all short, <= 64 chars):
    menu                     main menu
    help                     help screen
    ev:list:<offset>         events list page (no filters; legacy)
    ev:fl:<cat>:<per>:<age>:<off>[:<scope>]
                             events list page with a filter state:
                               cat = category index into list_categories
                                     ('-' = any)
                               per = t today | d tomorrow | w week |
                                     m month | a all
                               age = k kids 0-12 | t teens 13-17 |
                                     a adults 18-54 | s seniors 55+ |
                                     x any
                               off = pagination offset
                               scope = '' global | c competitions |
                                       m mass_events block | l longevity block |
                                       g gto block | i ice block
    comp                     competitions branch: participant/viewer question
    comp:role:p              participant: competition-sport picker
    comp:role:z              viewer: afisha of all competitions
    mass                     fizkultura branch: 4 blocks
    mass:sched               system schedule: parks/grounds/ice
    mass:sched:parks         park-zone picker (distinct block=parks locations)
    mass:sched:grounds       ground picker (distinct block=grounds locations)
    mass:sched:ice           ice-rink info-page links
    mass:loc:<blk>:<idx>     schedule of one park/ground (index into its
                             distinct-location list; blk p=parks g=grounds)
    mass:events              afisha of mass_events (default period month)
    mass:gto                 ГТО section hub: afisha entry + info page
    mass:gto:events          afisha of the gto block (default period month)
    mass:sched:ice:events    afisha of the ice block (system rink events)
    mass:long                longevity-sport picker
    occrem:<occ-hex>         toggle a reminder on one occurrence date
    pg:<slug>[:<back>]       info page; back codes: mass, ice (default menu)
    ev:fcat:<cat>:<per>:<age>
                             category picker for the given filter state
    ev:fper:<cat>:<per>:<age>
                             period picker for the given filter state
    ev:fage:<cat>:<per>:<age>
                             age picker for the given filter state
    ev:view:<ref>:<back>       event card. <back> is the list-tail to return
                               to: '<cat>:<per>:<age>:<off>' for a filtered
                               list, 'fav:<off>' for favorites, '<off>' for
                               the legacy plain list. Absent <back> falls
                               back to 'ev:list:0'.
    ev:fav:<ref>:<back>        add to favorites, then re-show the card
    ev:unfav:<ref>:<back>      remove from favorites, then re-show the card
    ev:rem:<ref>:<back>        schedule reminder (notification only)
    fav:list:<offset>          favorites list page
    sub:menu                 subscriptions menu
    sub:cat:<index>          subscribe to category by index (names may
                             contain ':', so we pass an index into the
                             categories list rendered on the sub:menu screen)
    sub:all                  subscribe to everything
    sub:list                 my subscriptions
    pg:<slug>                  show info page (ГТО, катки, Красная машина)
    pg:sub:<slug>              toggle update-subscription of the info page
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from .. import services

MSK = ZoneInfo("Europe/Moscow")
PAGE_SIZE = 5
FAV_PAGE_SIZE = 5
MAX_CATEGORIES = 8
MAX_FILTER_CATEGORIES = 12
TEXT_LIMIT = 3900  # keep margin under the 4000-char API limit


# ---------- event filter state ----------

# per codes: t today, d tomorrow, w week, m month, we weekend (nearest Sat+Sun), a all
PERIOD_CODES = ("t", "d", "w", "we", "m", "a")
PERIOD_LABELS = {
    "t": "сегодня", "d": "завтра", "w": "неделя",
    "we": "выходные", "m": "месяц", "a": "всё",
}
PERIOD_BUTTONS = [
    ("Сегодня", "t"), ("Завтра", "d"), ("Выходные", "we"),
    ("Неделя", "w"), ("Месяц", "m"), ("Всё", "a"),
]
# age codes: k kids, t teens, a adults, s seniors, x any
AGE_CODES = ("k", "t", "a", "s", "x")
AGE_LABELS = {
    "k": "дети (до 12)", "t": "подростки (13-17)",
    "a": "взрослые (18-54)", "s": "55+", "x": "любой",
}
AGE_BUTTONS = [
    ("Дети (до 12)", "k"), ("Подростки (13-17)", "t"),
    ("Взрослые (18-54)", "a"), ("55+", "s"), ("Любой", "x"),
]
AGE_BOUNDS: dict[str, tuple[int | None, int | None]] = {
    "k": (None, 12), "t": (13, 17), "a": (18, 54), "s": (55, None), "x": (None, None),
}


@dataclass(frozen=True)
class FilterState:
    """Compact serializable state of the events-list filter.

    cat: index into services.list_categories or -1 for "any category".
    per/age: one-letter codes, see PERIOD_CODES / AGE_CODES ('a'/'x' = unset).
    scope: '' global | 'c' competition branch | 'm' mass_events | 'l' longevity
           | 'g' gto block | 'i' ice block.
           The category index is into the scope-filtered category list.
    """
    cat: int = -1
    per: str = "a"
    age: str = "x"
    offset: int = 0
    scope: str = ""

    def list_payload(self, offset: int | None = None) -> str:
        off = self.offset if offset is None else offset
        base = f"ev:fl:{self.cat}:{self.per}:{self.age}:{off}"
        return f"{base}:{self.scope}" if self.scope else base

    def picker_payload(self, kind: str) -> str:
        """kind: 'fcat' | 'fper' | 'fage' — open picker keeping this state.
        Scoped feeds must carry the scope through the picker roundtrip —
        otherwise choosing a sport/period/age silently drops the user into
        the GLOBAL afisha (scope parsed as ''); the trailing :<off>:<scope>
        is appended only when scoped so legacy 3-part payloads are unchanged."""
        base = f"ev:{kind}:{self.cat}:{self.per}:{self.age}"
        if self.scope:
            return f"{base}:{self.offset}:{self.scope}"
        return base

    def view_payload(self, ref: str, offset: int | None = None) -> str:
        """Event-card payload that can navigate back to this filtered page."""
        off = self.offset if offset is None else offset
        base = f"ev:view:{ref}:{self.cat}:{self.per}:{self.age}:{off}"
        return f"{base}:{self.scope}" if self.scope else base

    def is_empty(self) -> bool:
        return self.cat < 0 and self.per == "a" and self.age == "x"


DEFAULT_FILTER = FilterState()

# scope code -> (event_type, block) narrowing for list/count queries and
# the category list. '' is the legacy global afisha (no narrowing).
SCOPE_FILTERS: dict[str, tuple[str | None, str | None]] = {
    "": (None, None),
    "c": ("competition", None),
    "m": ("mass", "mass_events"),
    "l": ("mass", "longevity"),
    "g": ("mass", "gto"),
    "i": ("mass", "ice"),
}


def scope_filter(scope: str) -> tuple[str | None, str | None]:
    return SCOPE_FILTERS.get(scope or "", (None, None))


def scoped_back_payload(state: "FilterState") -> str | None:
    """Fixed parent screen of a scoped afisha (deterministic, no nav stack):
    participant afisha (competition + chosen sport) -> the sport picker;
    viewer afisha -> the role question; mass/longevity -> their branch screens.
    Returns None for the legacy global afisha (it keeps the old layout)."""
    if state.scope == "c":
        return "comp:role:p" if state.cat >= 0 else "comp"
    if state.scope == "m":
        return "mass"
    if state.scope == "l":
        return "mass:long"
    # gto afisha -> the ГТО section screen; ice afisha -> the rink picker
    if state.scope == "g":
        return "mass:gto"
    if state.scope == "i":
        return "mass:sched:ice"
    return None


def parse_filter_code(code: str) -> FilterState:
    """Parse '<cat>:<per>:<age>[:<off>[:<scope>]]' — silent defaults on garbage."""
    parts = (code or "").split(":")
    try:
        cat = int(parts[0]) if parts else -1
    except ValueError:
        cat = -1
    per = parts[1] if len(parts) > 1 and parts[1] in PERIOD_CODES else "a"
    age = parts[2] if len(parts) > 2 and parts[2] in AGE_CODES else "x"
    try:
        offset = max(0, int(parts[3])) if len(parts) > 3 else 0
    except ValueError:
        offset = 0
    scope = parts[4] if len(parts) > 4 and parts[4] in SCOPE_FILTERS and parts[4] else ""
    return FilterState(cat=cat, per=per, age=age, offset=offset, scope=scope)


def period_bounds(per: str, now: datetime | None = None) -> tuple[datetime, datetime | None]:
    """[start, end) window in UTC for a period code, days counted in Europe/Moscow.

    start = beginning of the period's first day (MSK) — or `now` for today,
    so already-finished events don't linger. end = end of last day (MSK);
    None means unbounded.
    """
    now = now or datetime.now(timezone.utc)
    now_msk = now.astimezone(MSK)
    if per == "t":
        start = now
        end = datetime.combine(now_msk.date(), time.max, MSK)
    elif per == "d":
        day = now_msk.date() + timedelta(days=1)
        start = datetime.combine(day, time.min, MSK)
        end = datetime.combine(day, time.max, MSK)
    elif per == "w":
        start = now
        end = datetime.combine(now_msk.date() + timedelta(days=7), time.max, MSK)
    elif per == "we":
        # Nearest weekend Sat+Sun. On Sat/Sun itself it's the CURRENT weekend
        # (start = now so running events don't drop out); otherwise the
        # upcoming Saturday 00:00 MSK. End is always that Sunday's end-of-day.
        wd = now_msk.weekday()
        if wd in (5, 6):
            saturday = now_msk.date() - timedelta(days=wd - 5)
            start = now
        else:
            saturday = now_msk.date() + timedelta(days=5 - wd)
            start = datetime.combine(saturday, time.min, MSK)
        end = datetime.combine(saturday + timedelta(days=1), time.max, MSK)
    elif per == "m":
        start = now
        end = datetime.combine(now_msk.date() + timedelta(days=30), time.max, MSK)
    else:  # 'a' — everything upcoming
        start = now
        end = None
    return start, end


def filter_label(state: FilterState, categories: list[str]) -> str:
    """Human summary like 'спорт · неделя · 6-12' for the screen title."""
    bits: list[str] = []
    if 0 <= state.cat < len(categories):
        bits.append(categories[state.cat])
    if state.per != "a":
        bits.append(PERIOD_LABELS[state.per])
    if state.age != "x":
        bits.append(AGE_LABELS[state.age])
    return " · ".join(bits)


# ---------- primitives ----------

def cb(text: str, payload: str) -> dict[str, Any]:
    """A callback button."""
    return {"type": "callback", "text": text, "payload": payload}


def event_ref(event: Any) -> str:
    """The short user-facing ref used in ev:view payloads: first 8 hex chars."""
    return str(event.id).replace("-", "")[:8]


def notify_keyboard(event: Any | None = None) -> list[dict[str, Any]]:
    """Inline keyboard for every proactive (non-reply) message: reminders,
    new-event notices, change/cancel broadcasts, feedback asks.

    Root cause of the 2026-12 customer complaint: proactive messages arrived
    bare, so the only way back to navigation was scrolling up to the last
    menu message. Every outgoing message must carry its own way home.
    MAX has no persistent reply-keyboard (unlike Telegram) — a per-message
    button is the only available pattern."""
    rows: list[list[dict[str, Any]]] = []
    if event is not None:
        rows.append([cb("🎫 К событию", f"ev:view:{event_ref(event)}")])
    rows.append([cb("🏠 Главное меню", "menu")])
    return keyboard(*rows)


def keyboard(*rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Wrap button rows into the attachments list for a message body."""
    return [{"type": "inline_keyboard", "payload": {"buttons": [r for r in rows if r]}}]


def fmt_dt(dt: datetime | None, fmt: str = "%d.%m %H:%M") -> str:
    """Format a datetime in Europe/Moscow; naive values are assumed UTC."""
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(MSK).strftime(fmt)


# ---------- screens ----------

MAIN_MENU_TEXT = (
    "Привет! Я бот спортивных и физкультурно-массовых мероприятий Балашихи 🎉\n"
    "Выбирай раздел кнопками ниже — или просто напиши текстом, какой вид спорта "
    "тебя интересует: «хоккей», «самбо», «бег»..."
)

HELP_TEXT = (
    "Я показываю спортивные и физкультурно-массовые мероприятия Балашихи.\n\n"
    "🏆 «Соревнования» — турниры и старты: для участников и зрителей.\n"
    "🤸 «Физкультура для всех» — ГТО, занятия в парках и на площадках, катки,\n"
    "массовые мероприятия и активное долголетие.\n\n"
    "В афише над списком есть фильтры: 🏷 вид спорта, 📆 период, 🎂 возраст —\n"
    "их можно комбинировать, ❌ сбрасывает все. Нажми на событие в списке,\n"
    "чтобы открыть карточку: там кнопка 🔔 «Отслеживать».\n\n"
    "🔔 «Отслеживаемое» — конкретные события, за которыми ты следишь:\n"
    "пришлю напоминание перед началом, а если событие отменят или изменят —\n"
    "сразу сообщу. У регулярных занятий «Отслеживать» присылает изменения\n"
    "расписания, а напоминание ставится кнопкой 🔔 на конкретную дату.\n\n"
    "А ещё меня понимают слова: просто напиши текстом, какой спорт интересует\n"
    "(«хоккей», «скандинавская ходьба», даже с опечаткой) — покажу афишу по нему.\n\n"
    "Заметил ошибку в описании? Напиши сообщение вида:\n"
    "/report <что не так>"
)


def main_menu() -> tuple[str, list[dict[str, Any]]]:
    return MAIN_MENU_TEXT, keyboard(
        [cb("🏆 Соревнования", "comp"), cb("🤸 Физкультура для всех", "mass")],
        [cb("🔔 Отслеживаемое", "fav:list:0"), cb("❓ Помощь", "help")],
    )


def help_screen() -> tuple[str, list[dict[str, Any]]]:
    return HELP_TEXT, keyboard(
        [cb("❓ Вопрос организаторам", "ask"), cb("🆔 Мой id", "myid")],
        [cb("🏠 Меню", "menu")],
    )


# ---------- service scenarios (Phase 6) ----------


def question_prompt() -> tuple[str, list[dict[str, Any]]]:
    """Shown after the «❓ Вопрос организаторам» tap: the next text message
    is saved as the question (state awaiting_question, TTL in services)."""
    return (
        "Напиши свой вопрос одним сообщением — передам организаторам. ✍️\n"
        "Если передумал, просто ничего не отправляй: через 10 минут режим вопроса выключится сам.",
        keyboard([cb("🏠 Меню", "menu")]),
    )


def feedback_comment_prompt() -> tuple[str, list[dict[str, Any]]]:
    """After a 👍/👎 rating: optional free-text comment, skippable."""
    return (
        "Спасибо за оценку! 🙌\n"
        "Хочешь добавить пару слов — что понравилось или что улучшить? "
        "Напиши одним сообщением, или жми «Пропустить».",
        keyboard([cb("Пропустить", "fb:skip")]),
    )


def _system_row(back_payload: str | None) -> list[dict[str, Any]]:
    """«◀️ Назад» to the fixed parent + «🏠 Меню». Back omitted only when the
    parent IS the menu (the menu button already does that)."""
    row: list[dict[str, Any]] = []
    if back_payload and back_payload != "menu":
        row.append(cb("◀️ Назад", back_payload))
    row.append(cb("🏠 Меню", "menu"))
    return row


# ---------- navigation tree (Phase 5) ----------

def competition_role_view() -> tuple[str, list[dict[str, Any]]]:
    return (
        "Отлично! Давай определимся что ты хочешь?",
        keyboard(
            [cb("🏅 Участник соревнований", "comp:role:p")],
            [cb("📣 Зритель и группа поддержки", "comp:role:z")],
            _system_row("menu"),
        ),
    )


def mass_blocks_view() -> tuple[str, list[dict[str, Any]]]:
    # «🎖 ГТО» opens the ГТО section screen (afisha + info page), NOT the
    # bare info page — Анна 2026-12: block-gto events exist in the DB but
    # residents never saw them because the only entry was the static page.
    # Legacy pg:gto:mass buttons in old chats still work (pg handler intact).
    return (
        "🤸 Физкультура для всех — выбери раздел:",
        keyboard(
            [cb("🎖 ГТО", "mass:gto")],
            [cb("📋 Системное расписание", "mass:sched")],
            [cb("🎉 Массовые мероприятия", "mass:events")],
            [cb("🌿 Активное долголетие", "mass:long")],
            _system_row("menu"),
        ),
    )


def gto_section_view() -> tuple[str, list[dict[str, Any]]]:
    """ГТО section hub. Design decision (vs. an afisha with an extra «ℹ»
    button on top): the feed grammar owns every row of events_list_view —
    filter bar, numbered events, nav — so bolting a section button into it
    would special-case one scope inside a generic renderer. A two-tap hub
    instead composes two UNMODIFIED screens: the scoped afisha (edit-in-place
    afterwards, same as mass:events) and the info page; both entries are
    append-mode section transitions, consistent with comp/mass branches."""
    return (
        "🎖 ГТО — Готов к труду и обороне.\n"
        "Здесь мероприятия блока и информация о нормативах:",
        keyboard(
            [cb("📅 Афиша событий ГТО", "mass:gto:events")],
            [cb("ℹ️ О нормативах ГТО", "pg:gto:gto")],
            _system_row("mass"),
        ),
    )


def mass_sched_view() -> tuple[str, list[dict[str, Any]]]:
    return (
        "📋 Системное расписание — что тебя интересует?",
        keyboard(
            [cb("🌳 Занятия в парках", "mass:sched:parks")],
            [cb("🏟 Занятия на спортивных площадках", "mass:sched:grounds")],
            [cb("⛸ КАТКИ", "mass:sched:ice")],
            _system_row("mass"),
        ),
    )


ICE_PAGE_SLUGS: tuple[tuple[str, str], ...] = (
    ("ice-red-machine", "🥇 Красная машина ДВОР"),
    ("ice-pestovo-booking", "⛸ Каток в Пестово"),
    ("ice-arena", "🏟 Ледовая арена"),
)


def ice_view(titles: dict[str, str] | None = None) -> tuple[str, list[dict[str, Any]]]:
    """The three ice-rink info pages. `titles` maps slug -> live page title
    when the page exists in the DB; fallback labels are static."""
    titles = titles or {}
    rows = []
    for slug, fallback in ICE_PAGE_SLUGS:
        rows.append([cb(titles.get(slug) or fallback, f"pg:{slug}:ice")])
    # Лента системных событий льда (block=ice) — red-machine sessions and
    # other rink events are entered in the admin but were reachable nowhere
    # in the bot (Анна 2026-12). mass:sched:ice:events is a dedicated entry
    # action, not an ev:fl payload: entries are append-mode section
    # transitions, while ev:fl is reserved for edit-in-place feed paging.
    rows.append([cb("📅 Афиша ледовых событий", "mass:sched:ice:events")])
    rows.append(_system_row("mass:sched"))
    return "⛸ Катки Балашихи — выбери, что интересует:", keyboard(*rows)


def nav_sport_picker_view(
    categories: list[str], scope: str, *, back_payload: str, title: str,
) -> tuple[str, list[dict[str, Any]]]:
    """Branch-entry sport picker (participant flow, longevity): a tap opens
    the scoped afisha pre-filtered by that sport. Unlike the filter-bar picker
    the back button goes to the fixed parent screen, not the list."""
    rows: list[list[dict[str, Any]]] = []
    for i, cat in enumerate(categories[:MAX_FILTER_CATEGORIES]):
        rows.append([cb(cat, FilterState(cat=i, scope=scope).list_payload(0))])
    rows.append(_system_row(back_payload))
    if not categories:
        return f"{title}\n\nПока ничего нет — загляни позже.", keyboard(*rows)
    return title, keyboard(*rows)


LOC_BLOCK_CODES = {"parks": "p", "grounds": "g"}
LOC_BLOCK_NAMES = {"parks", "grounds"}


def loc_payload(block: str, idx: int) -> str:
    return f"mass:loc:{LOC_BLOCK_CODES[block]}:{idx}"


def parse_loc_payload(arg: str) -> tuple[str, int] | None:
    """'<blk-code>:<idx>' -> (block, idx); None on garbage."""
    parts = (arg or "").split(":")
    inv = {v: k for k, v in LOC_BLOCK_CODES.items()}
    if len(parts) != 2 or parts[0] not in inv:
        return None
    try:
        return inv[parts[0]], int(parts[1])
    except ValueError:
        return None


def location_picker_view(locations: list[str], block: str) -> tuple[str, list[dict[str, Any]]]:
    label = "парк" if block == "parks" else "площадку"
    rows: list[list[dict[str, Any]]] = []
    for i, loc in enumerate(locations[:MAX_FILTER_CATEGORIES]):
        rows.append([cb(loc[:38], loc_payload(block, i))])
    rows.append(_system_row("mass:sched"))
    if not locations:
        return "Пока нет занятий в этом разделе — загляни позже.", keyboard(*rows)
    return f"Где тебе удобнее? Выбери {label}:", keyboard(*rows)


def location_schedule_view(
    events, location: str, block: str, idx: int, display_dates: dict | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Schedule of one park/ground: every visible event there, recurring ones
    dated by the nearest upcoming session, numbered buttons open the card."""
    display_dates = display_dates or {}
    lines = [f"📍 {location}", ""]
    rows: list[list[dict[str, Any]]] = []
    back_tail = f"p:mass:loc:{LOC_BLOCK_CODES[block]}:{idx}"
    if events:
        lines += _event_lines(events, 1, display_dates)
        lines.append("\nОткрыть карточку — кнопка с номером ниже 👇")
        rows += _event_rows(events, 1, lambda ref: f"ev:view:{ref}:{back_tail}")
    else:
        lines.append("Ближайших занятий здесь нет.")
    rows.append(_system_row(f"mass:sched:{block}"))
    return "\n".join(lines), keyboard(*rows)


BUTTON_TITLE_LEN = 30


def _event_rows(events, start_index: int, view_payload) -> list[list[dict[str, Any]]]:
    """One compact row of numbered buttons (1..5); details live in the text
    above, so mobile buttons stay short and never truncate."""
    row = []
    for i, ev in enumerate(events, start=start_index):
        row.append(cb(str(i), view_payload(services.event_ref(ev))))
    return [row] if row else []


def _weekday(dt: datetime | None) -> str:
    """'чт 18.12' style short date with weekday in Russian."""
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local = dt.astimezone(MSK)
    wd = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"][local.weekday()]
    return f"{wd} {local.strftime('%d.%m')}"


def _event_lines(events, start_index: int, display_dates: dict | None = None) -> list[str]:
    """Mini-card text lines per event. display_dates[event.id] overrides the
    shown date — used for recurring events, whose truth is the nearest
    upcoming occurrence rather than Event.starts_at."""
    lines = []
    for i, ev in enumerate(events, start=start_index):
        if i > start_index:
            lines.append("")  # visual separator between events
        lines.append(f"{i}️⃣ {ev.title}")
        start = (display_dates or {}).get(ev.id, ev.starts_at)
        when = _weekday(start)
        t = fmt_dt(start, "%H:%M")
        lines.append(f"🕐 {when} в {t}")
        place = ev.location or ev.district
        if place:
            lines.append(f"📍 {place}")
    return lines


def _filter_rows(
    state: FilterState,
    categories: list[str] | None = None,
    subscribed_categories: set[str] | None = None,
) -> list[list[dict[str, Any]]]:
    """Filter bar in two short rows so labels fit on mobile. Buttons carry
    the current choice; reset appears only when a filter is active."""
    cat_lbl = "🏷 Вид спорта"
    if categories and 0 <= state.cat < len(categories):
        name = categories[state.cat]
        cat_lbl = f"🏷 {name[:12]}" + ("…" if len(name) > 12 else "")
    per_lbl = "📆 Период" if state.per == "a" else f"📆 {PERIOD_LABELS[state.per]}"
    age_lbl = "🎂 Возраст" if state.age == "x" else f"🎂 {AGE_LABELS[state.age]}"
    rows = [
        [cb(cat_lbl, state.picker_payload("fcat")), cb(per_lbl, state.picker_payload("fper"))],
        [cb(age_lbl, state.picker_payload("fage"))],
    ]
    if categories and 0 <= state.cat < len(categories):
        category = categories[state.cat]
        active = category in (subscribed_categories or set())
        sub_payload = f"ev:sub:{state.cat}:{state.cat}:{state.per}:{state.age}:{state.offset}"
        if state.scope:
            # carry the scope so re-rendering after the toggle stays in the block
            sub_payload += f":{state.scope}"
        rows.append([cb(
            ("🔕 Отписаться от «" if active else "🔔 Подписаться на «") + category[:24] + "»",
            sub_payload,
        )])
    if not state.is_empty():
        # reset clears cat/per/age but keeps the scope — dropping it would
        # teleport the user from a block afisha into the global feed
        rows[1].append(cb("❌ Сбросить фильтры", FilterState(scope=state.scope).list_payload(0)))
    return rows


def events_list_view(
    events,
    offset: int,
    has_more: bool,
    *,
    title: str = "📅 Афиша",
    nav_prefix: str = "ev:list",
    page_size: int = PAGE_SIZE,
    filter_state: FilterState | None = None,
    total: int | None = None,
    categories: list[str] | None = None,
    subscribed_categories: set[str] | None = None,
    display_dates: dict | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Paginated list: optional filter bar + numbered lines + one button per
    event (opens the card) + nav row.

    Each event button's payload carries the "back" state so the card can
    return to this exact page/filter. `total` (matches overall, not just this
    page) drives the 'стр. x/y' indicator. For scoped afishas (filter_state
    with a scope) a fixed-parent «◀️ Назад» + «🏠 Меню» system row is appended.
    """
    filter_rows = _filter_rows(filter_state, categories, subscribed_categories) if filter_state is not None else []
    back_parent = scoped_back_payload(filter_state) if filter_state is not None else None

    if not events:
        text = (
            "По этому фильтру ничего не нашлось — попробуй ослабить условия."
            if offset == 0 and filter_state and not filter_state.is_empty()
            else "Ближайших мероприятий нет." if offset == 0 else "Больше мероприятий нет."
        )
        header = f"{title}\n{text}" if filter_state else text
        rows = list(filter_rows)
        rows.append(_system_row(back_parent) if back_parent else [cb("🏠 Меню", "menu")])
        return header, keyboard(*rows)

    # back-code appended to ev:view payloads → the card's "Назад" returns here
    if filter_state is not None:
        back_code = f"{filter_state.cat}:{filter_state.per}:{filter_state.age}:{offset}"
        if filter_state.scope:
            back_code += f":{filter_state.scope}"
    elif nav_prefix == "fav:list":
        back_code = f"fav:{offset}"
    else:
        back_code = str(offset)

    lines = [title]
    lines += _event_lines(events, offset + 1, display_dates)
    lines.append("\nОткрыть карточку — кнопка с номером ниже 👇")
    if offset == 0:
        lines.append("Или напиши текстом, какой спорт интересует ✍️")

    rows = filter_rows + _event_rows(
        events, offset + 1, lambda ref: f"ev:view:{ref}:{back_code}")
    nav = []
    if filter_state is not None:
        back_payload = filter_state.list_payload(max(0, offset - page_size))
        fwd_payload = filter_state.list_payload(offset + page_size)
    else:
        back_payload = f"{nav_prefix}:{max(0, offset - page_size)}"
        fwd_payload = f"{nav_prefix}:{offset + page_size}"
    if offset > 0:
        nav.append(cb("◀️", back_payload))
    if not back_parent:
        nav.append(cb("🏠", "menu"))
    if total is None:
        total = offset + len(events) + (page_size if has_more else 0)
    pages = max(1, (total + page_size - 1) // page_size)
    if pages > 1:
        nav.append(cb(f"{offset // page_size + 1}/{pages}", "noop"))
    if has_more:
        nav.append(cb("▶️", fwd_payload))
    if nav:
        rows.append(nav)
    if back_parent:
        rows.append(_system_row(back_parent))
    return "\n".join(lines), keyboard(*rows)


def category_picker_view(
    categories: list[str], state: FilterState,
) -> tuple[str, list[dict[str, Any]]]:
    """Sport-type picker. Each choice jumps back to the list at offset 0."""
    rows: list[list[dict[str, Any]]] = []
    for i, cat in enumerate(categories[:MAX_FILTER_CATEGORIES]):
        mark = "✓ " if i == state.cat else ""
        rows.append([cb(f"{mark}{cat}", replace(state, cat=i).list_payload(0))])
    rows.append([cb("Все", replace(state, cat=-1).list_payload(0))])
    rows.append([cb("◀️ Назад", state.list_payload(0)), cb("🏠", "menu")])
    return "🏷 Выбери вид спорта:", keyboard(*rows)


def period_picker_view(state: FilterState) -> tuple[str, list[dict[str, Any]]]:
    rows = [
        [cb(("✓ " if code == state.per else "") + label,
            replace(state, per=code).list_payload(0))]
        for label, code in PERIOD_BUTTONS
    ]
    rows.append([cb("◀️ Назад", state.list_payload(0)), cb("🏠", "menu")])
    return "📆 За какой период показать события?", keyboard(*rows)


def age_picker_view(state: FilterState) -> tuple[str, list[dict[str, Any]]]:
    rows = [
        [cb(("✓ " if code == state.age else "") + label,
            replace(state, age=code).list_payload(0))]
        for label, code in AGE_BUTTONS
    ]
    rows.append([cb("◀️ Назад", state.list_payload(0)), cb("🏠", "menu")])
    return "🎂 Для какого возраста?", keyboard(*rows)


def favorites_list_view(events, offset: int, has_more: bool, *, total: int | None = None) -> tuple[str, list[dict[str, Any]]]:
    if not events and offset == 0:
        return (
            "Ты пока ничего не отслеживаешь.\nОткрой «Афишу», выбери событие и нажми 🔔 «Отслеживать».",
            keyboard([cb("📅 Афиша", "ev:list:0"), cb("🏠 Меню", "menu")]),
        )
    return events_list_view(
        events, offset, has_more,
        title="🔔 Отслеживаемое", nav_prefix="fav:list", page_size=FAV_PAGE_SIZE,
        total=total,
    )


def _back_payload(back: str | None) -> str:
    """Map a view/fav/rem tail to the list payload it should return to.
    'p:<payload>' is a literal screen payload (navigation-tree screens whose
    parent is fixed, e.g. a park schedule)."""
    if not back:
        return "ev:list:0"
    if back.startswith("p:"):
        return back[2:]
    if back.startswith("fav:"):
        off = back[4:] if back[4:].isdigit() else "0"
        return f"fav:list:{off}"
    if ":" in back:
        return f"ev:fl:{back}"
    return f"ev:list:{back if back.isdigit() else '0'}"


def _state_payload(action: str, ref: str, back: str | None) -> str:
    """e.g. ev:fav:<ref>:<back> — carries the card's back-state through actions."""
    return f"{action}:{ref}:{back}" if back else f"{action}:{ref}"


OCCURRENCE_SCHEDULE_ROWS = 5

STATUS_LINES = {
    "registration": "🟢 Регистрация открыта",
    "ongoing": "▶️ Идёт",
    # Terminal states: the TZ requires the OLD анонс to stay readable with a
    # marker (not vanish) when the event is cancelled or wrapped up — direct
    # links and the «Отслеживаемое» list keep opening the card.
    "cancelled": "❌ Событие отменено",
    "results": "🏁 Событие завершено — итоги",
    "archive": "🗂 Событие завершено (архив)",
}


def _occ_line(occ) -> str:
    """One schedule line: date/time + per-date status mark."""
    start = occ.starts_at
    label = f"{_weekday(start)} {fmt_dt(start, '%H:%M')}"
    status = getattr(occ.status, "value", occ.status)
    if status == "cancelled":
        note = f" — {occ.note}" if occ.note else ""
        return f"❌ {label} — отменено{note}"
    if status == "moved" and occ.moved_from is not None:
        note = f" — {occ.note}" if occ.note else ""
        return f"🔁 {label} — перенесено с {fmt_dt(occ.moved_from, '%d.%m %H:%M')}{note}"
    return f"🕐 {label}"


def event_card(
    ev, back: str | None = None, *, is_favorite: bool = False, is_reminding: bool = False,
    occurrences: list | None = None, occ_reminded: set | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Event card. For recurring events `occurrences` (nearest upcoming rows)
    adds a «Расписание» block with per-date status marks and 🔔 reminder
    buttons on scheduled dates; `occ_reminded` holds occurrence ids the user
    already tracks (rendered as 🔕 toggles)."""
    ref = services.event_ref(ev)
    lines = [f"🎫 {ev.title}", ""]

    status_value = getattr(ev.status, "value", ev.status)
    if status_value in STATUS_LINES:
        lines.append(STATUS_LINES[status_value])
    if ev.format:
        lines.append(f"👥 Формат: {ev.format}")

    display_start = ev.starts_at
    if occurrences:
        live = [o for o in occurrences
                if getattr(o.status, "value", o.status) != "cancelled"]
        if live:
            display_start = live[0].starts_at

    when = fmt_dt(display_start, "%d.%m.%Y %H:%M")
    if ev.ends_at and not occurrences:
        when += f" — {fmt_dt(ev.ends_at)}"
    lines.append(f"🕐 {when}")

    if ev.location:
        lines.append(f"📍 {ev.location}")
    if ev.district:
        lines.append(f"🏘 Район: {ev.district}")

    if ev.is_free:
        lines.append("💰 Бесплатно")
    elif ev.price:
        lines.append(f"💰 {ev.price}")
    if ev.participation:
        lines.append(f"📝 Участие: {ev.participation}")
    if ev.age:
        lines.append(f"👤 Возраст: {ev.age}")
    if ev.audience:
        lines.append(f"👥 {ev.audience}")
    if ev.organizer:
        lines.append(f"🏛 {ev.organizer}")
    if ev.contact:
        lines.append(f"☎️ {ev.contact}")
    link = ev.registration or ev.url
    if link:
        lines.append(f"🔗 {link}")

    if ev.description:
        desc = ev.description.strip()
        budget = TEXT_LIMIT - sum(len(x) + 1 for x in lines) - 10
        if len(desc) > budget:
            desc = desc[: max(0, budget)].rstrip() + "…"
        if desc:
            lines += ["", desc]

    track_btn = (
        cb("🔕 Не отслеживать", _state_payload("ev:unfav", ref, back))
        if is_favorite else
        cb("🔔 Отслеживать", _state_payload("ev:fav", ref, back))
    )
    rows: list[list[dict[str, Any]]] = [[track_btn]]

    if occurrences:
        occ_reminded = occ_reminded or set()
        lines += ["", "📋 Расписание (ближайшие даты):"]
        for occ in occurrences[:OCCURRENCE_SCHEDULE_ROWS]:
            lines.append(_occ_line(occ))
        rem_row = []
        for occ in occurrences[:OCCURRENCE_SCHEDULE_ROWS]:
            status = getattr(occ.status, "value", occ.status)
            if status == "cancelled":
                continue
            day = fmt_dt(occ.starts_at, "%d.%m %H:%M")
            active = occ.id in occ_reminded
            payload = f"occrem:{occ.id.hex}"
            if back:
                payload += f":{back}"
            rem_row.append(cb(("🔕 " if active else "🔔 ") + day, payload))
            if len(rem_row) == 5:
                break
        if rem_row:
            rows.append(rem_row)
        lines.append("\n🔔 — напомнить про конкретную дату (кнопки в том же порядке, что и даты выше)")

    rows.append([cb("◀️ К списку", _back_payload(back)), cb("🏠 Меню", "menu")])
    return "\n".join(lines), keyboard(*rows)


def subscriptions_menu(categories: list[str], my_subs) -> tuple[str, list[dict[str, Any]]]:
    """Manage sport subscriptions: toggle off existing, add new categories."""
    lines = ["🔔 Подписки на новые события.", ""]
    rows: list[list[dict[str, Any]]] = []
    active = {s.category for s in my_subs}

    if my_subs:
        lines.append("Твои подписки — нажми, чтобы отписаться:")
        for i, s in enumerate(my_subs):
            rows.append([cb(f"🔕 {s.category or 'все события'}", f"sub:unsub:{i}")])
        lines.append("")
    else:
        lines.append("Активных подписок пока нет.")
        lines.append("")

    available = [c for c in categories[:MAX_CATEGORIES] if c not in active]
    if available:
        lines.append("Подписаться ещё:")
        for i, cat in enumerate(categories[:MAX_CATEGORIES]):
            if cat in active:
                continue
            rows.append([cb(f"🔔 {cat}", f"sub:cat:{i}")])
    if None not in active and all(s.category is not None for s in my_subs):
        rows.append([cb("🔔 Все события подряд", "sub:all")])
    rows.append([cb("🏠 Меню", "menu")])
    return "\n".join(lines), keyboard(*rows)


def my_subscriptions_view(my_subs) -> tuple[str, list[dict[str, Any]]]:
    if not my_subs:
        text = "Активных подписок нет."
    else:
        names = [f"• {s.category or 'все события'}" for s in my_subs]
        text = "Твои подписки:\n" + "\n".join(names)
    return text, keyboard(
        [cb("🔔 К категориям", "sub:menu"), cb("🏠 Меню", "menu")],
    )


# ---------- info pages (Phase 4) ----------

TRACKABLE_PAGE_SLUGS = ("ice-red-machine",)


INFO_PAGE_BACK_TARGETS = {
    "mass": "mass",
    "ice": "mass:sched:ice",
    # 'gto' = reached from the ГТО section screen (pg:gto:gto); legacy
    # pg:gto:mass buttons still use 'mass' and land in mass_blocks_view.
    "gto": "mass:gto",
}


def info_page_view(page, *, subscribed: bool = False, back: str | None = None,
                   events: list | None = None) -> tuple[str, list[dict[str, Any]]]:
    """Content page screen: title, body trimmed to TEXT_LIMIT, links as text
    lines (MAX has no link buttons in this codebase), plus the tracking
    toggle on the red-machine page only. «Назад» goes to the fixed parent of
    the entry point (`back` code: mass / ice), defaulting to the menu for
    legacy links."""
    lines = [page.title, ""]
    page_links = services.published_page_links(page)
    schedule = []
    if events is not None:
        schedule = ["", "📅 Актуальное расписание:"]
        for starts_at, event in events:
            entry = f"• {fmt_dt(starts_at, '%d.%m %H:%M')} · {event.title[:120]}"
            link = event.registration or event.url
            if link:
                entry += f"\n  🔗 {link}"
            if sum(len(line) + 1 for line in lines + schedule) + len(entry) + 1 > TEXT_LIMIT:
                if link:
                    schedule.append(entry.split("\n", 1)[0])
                break
            schedule.append(entry)
        if not events:
            schedule.append("Ближайших тренировок в афише пока нет.")
    body = (page.body or "").strip()
    link_lines = [f"🔗 {link.get('label') or 'Ссылка'}: {link['url']}" for link in page_links]
    budget = TEXT_LIMIT - sum(len(x) + 1 for x in lines + link_lines + schedule) - 10
    if len(body) > budget:
        body = body[: max(0, budget)].rstrip() + "…"
    if body:
        lines.append(body)
    if link_lines:
        lines.append("")
        lines.extend(link_lines)
    lines.extend(schedule)

    rows: list[list[dict[str, Any]]] = []
    if page.slug in TRACKABLE_PAGE_SLUGS:
        label = "🔕 Не отслеживать" if subscribed else "🔔 Отслеживать"
        sub_payload = f"pg:sub:{page.slug}"
        if back:
            sub_payload += f":{back}"
        rows.append([cb(label, sub_payload)])
    rows.append(_system_row(INFO_PAGE_BACK_TARGETS.get(back or "", "menu")))
    text = "\n".join(lines)
    if len(text) > TEXT_LIMIT:
        text = text[:TEXT_LIMIT - 1].rstrip() + "…"
    return text, keyboard(*rows)


# ---------- payload parsing ----------

def parse_payload(payload: str | None) -> tuple[str, str | None]:
    """Split 'ev:view:1a2b' -> ('ev:view', '1a2b'); 'menu' -> ('menu', None)."""
    if not payload:
        return "", None
    parts = payload.split(":", 2)
    if len(parts) == 1:
        return parts[0], None
    if len(parts) == 2:
        return payload, None
    return f"{parts[0]}:{parts[1]}", parts[2]
