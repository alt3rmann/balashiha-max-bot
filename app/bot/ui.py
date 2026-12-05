"""Render helpers for the MAX inline-keyboard UX.

Pure functions: build message texts, inline_keyboard attachments and parse
callback payloads. No I/O — unit-testable without a client or DB.

Callback payload grammar (all short, <= 64 chars):
    menu                     main menu
    help                     help screen
    ev:list:<offset>         events list page (no filters; legacy)
    ev:fl:<cat>:<per>:<age>:<off>
                             events list page with a filter state:
                               cat = category index into list_categories
                                     ('-' = any)
                               per = t today | d tomorrow | w week |
                                     m month | a all
                               age = k kids 0-12 | t teens 13-17 |
                                     a adults 18-54 | s seniors 55+ |
                                     x any
                               off = pagination offset
    ev:fcat:<cat>:<per>:<age>
                             category picker for the given filter state
    ev:fper:<cat>:<per>:<age>
                             period picker for the given filter state
    ev:fage:<cat>:<per>:<age>
                             age picker for the given filter state
    ev:view:<ref>            event card
    ev:fav:<ref>             add to favorites
    ev:rem:<ref>             schedule reminder
    fav:list:<offset>        favorites list page
    sub:menu                 subscriptions menu
    sub:cat:<index>          subscribe to category by index (names may
                             contain ':', so we pass an index into the
                             categories list rendered on the sub:menu screen)
    sub:all                  subscribe to everything
    sub:list                 my subscriptions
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

# per codes: t today, d tomorrow, w week, m month, a all
PERIOD_CODES = ("t", "d", "w", "m", "a")
PERIOD_LABELS = {"t": "сегодня", "d": "завтра", "w": "неделя", "m": "месяц", "a": "всё"}
PERIOD_BUTTONS = [
    ("Сегодня", "t"), ("Завтра", "d"), ("Неделя", "w"), ("Месяц", "m"), ("Всё", "a"),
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
    """
    cat: int = -1
    per: str = "a"
    age: str = "x"
    offset: int = 0

    def list_payload(self, offset: int | None = None) -> str:
        off = self.offset if offset is None else offset
        return f"ev:fl:{self.cat}:{self.per}:{self.age}:{off}"

    def picker_payload(self, kind: str) -> str:
        """kind: 'fcat' | 'fper' | 'fage' — open picker keeping this state."""
        return f"ev:{kind}:{self.cat}:{self.per}:{self.age}"

    def is_empty(self) -> bool:
        return self.cat < 0 and self.per == "a" and self.age == "x"


DEFAULT_FILTER = FilterState()


def parse_filter_code(code: str) -> FilterState:
    """Parse '<cat>:<per>:<age>' (offset optional) — silent defaults on garbage."""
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
    return FilterState(cat=cat, per=per, age=age, offset=offset)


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
    "Привет! Я бот мероприятий Балашихи 🎉\n"
    "Выбирай раздел кнопками ниже — никаких команд запоминать не нужно."
)

HELP_TEXT = (
    "Я показываю афишу мероприятий Балашихи.\n\n"
    "📅 «Афиша» — ближайшие события. Над списком есть фильтры:\n"
    "🏷 вид спорта, 📆 период (сегодня/завтра/неделя/месяц), 🎂 возраст —\n"
    "их можно комбинировать, ❌ сбрасывает все. Под каждым событием кнопки:\n"
    "⭐ — в избранное, ⏰ — напомнить за день до начала, ℹ️ — подробности.\n\n"
    "Команда /events <текст> ищет по виду спорта и названию.\n\n"
    "⭐ «Избранное» — всё, что ты отметил.\n"
    "🔔 «Подписки» — пришлю новые события выбранной категории.\n\n"
    "Заметил ошибку в описании? Напиши сообщение вида:\n"
    "/report <что не так>"
)


def main_menu() -> tuple[str, list[dict[str, Any]]]:
    return MAIN_MENU_TEXT, keyboard(
        [cb("📅 Афиша", "ev:list:0"), cb("⭐ Избранное", "fav:list:0")],
        [cb("🔔 Подписки", "sub:menu"), cb("❓ Помощь", "help")],
    )


def help_screen() -> tuple[str, list[dict[str, Any]]]:
    return HELP_TEXT, keyboard([cb("🏠 Меню", "menu")])


def _event_rows(events, start_index: int) -> list[list[dict[str, Any]]]:
    rows = []
    for i, ev in enumerate(events, start=start_index):
        ref = services.event_ref(ev)
        rows.append([
            cb(f"⭐ {i}", f"ev:fav:{ref}"),
            cb(f"⏰ {i}", f"ev:rem:{ref}"),
            cb(f"ℹ️ {i}", f"ev:view:{ref}"),
        ])
    return rows


def _event_lines(events, start_index: int) -> list[str]:
    lines = []
    for i, ev in enumerate(events, start=start_index):
        line = f"{i}. {fmt_dt(ev.starts_at)} — {ev.title}"
        if ev.location:
            line += f"\n   📍 {ev.location}"
        lines.append(line)
    return lines


def _filter_rows(state: FilterState) -> list[list[dict[str, Any]]]:
    """Filter bar: pickers + reset. Choosing a value always resets offset."""
    return [[
        cb("🏷 Вид спорта", state.picker_payload("fcat")),
        cb("📆 Период", state.picker_payload("fper")),
        cb("🎂 Возраст", state.picker_payload("fage")),
        cb("❌", DEFAULT_FILTER.list_payload(0)),
    ]]


def events_list_view(
    events,
    offset: int,
    has_more: bool,
    *,
    title: str = "📅 Афиша",
    nav_prefix: str = "ev:list",
    page_size: int = PAGE_SIZE,
    filter_state: FilterState | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Paginated list: optional filter bar + numbered lines + nav row.

    When filter_state is given, paging payloads are built from it so the
    filter survives page flips.
    """
    filter_rows = _filter_rows(filter_state) if filter_state is not None else []

    if not events:
        text = (
            "По этому фильтру ничего не нашлось — попробуй ослабить условия."
            if offset == 0 and filter_state and not filter_state.is_empty()
            else "Ближайших мероприятий нет." if offset == 0 else "Больше мероприятий нет."
        )
        header = f"{title}\n{text}" if filter_state else text
        return header, keyboard(*filter_rows, [cb("🏠 Меню", "menu")])

    lines = [title]
    lines += _event_lines(events, offset + 1)
    lines.append("\n⭐ — в избранное · ⏰ — напомнить · ℹ️ — подробнее")

    rows = filter_rows + _event_rows(events, offset + 1)
    nav = []
    if filter_state is not None:
        back_payload = filter_state.list_payload(max(0, offset - page_size))
        fwd_payload = filter_state.list_payload(offset + page_size)
    else:
        back_payload = f"{nav_prefix}:{max(0, offset - page_size)}"
        fwd_payload = f"{nav_prefix}:{offset + page_size}"
    if offset > 0:
        nav.append(cb("◀️", back_payload))
    nav.append(cb("🏠", "menu"))
    if has_more:
        nav.append(cb("▶️", fwd_payload))
    rows.append(nav)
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


def favorites_list_view(events, offset: int, has_more: bool) -> tuple[str, list[dict[str, Any]]]:
    if not events and offset == 0:
        return (
            "В избранном пока пусто.\nОткрой «Афишу» и нажми ⭐ под понравившимся событием.",
            keyboard([cb("📅 Афиша", "ev:list:0"), cb("🏠 Меню", "menu")]),
        )
    return events_list_view(
        events, offset, has_more,
        title="⭐ Избранное", nav_prefix="fav:list", page_size=FAV_PAGE_SIZE,
    )


def event_card(ev) -> tuple[str, list[dict[str, Any]]]:
    ref = services.event_ref(ev)
    lines = [f"🎫 {ev.title}", ""]

    when = fmt_dt(ev.starts_at, "%d.%m.%Y %H:%M")
    if ev.ends_at:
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

    return "\n".join(lines), keyboard(
        [cb("⭐ В избранное", f"ev:fav:{ref}"), cb("⏰ Напомнить", f"ev:rem:{ref}")],
        [cb("◀️ К списку", "ev:list:0"), cb("🏠 Меню", "menu")],
    )


def subscriptions_menu(categories: list[str], my_subs) -> tuple[str, list[dict[str, Any]]]:
    lines = ["🔔 Подписки на новые события."]
    if my_subs:
        names = [s.category or "все события" for s in my_subs]
        lines.append("У тебя уже есть: " + ", ".join(names) + ".")
    lines.append("Нажми на категорию, чтобы подписаться:")

    rows = [
        [cb(f"🔔 {cat}", f"sub:cat:{i}")]
        for i, cat in enumerate(categories[:MAX_CATEGORIES])
    ]
    rows.append([cb("🔔 Все события", "sub:all"), cb("📋 Мои подписки", "sub:list")])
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
