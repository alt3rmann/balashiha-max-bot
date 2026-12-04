"""Render helpers for the MAX inline-keyboard UX.

Pure functions: build message texts, inline_keyboard attachments and parse
callback payloads. No I/O — unit-testable without a client or DB.

Callback payload grammar (all short, <= 64 chars):
    menu                     main menu
    help                     help screen
    ev:list:<offset>         events list page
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

from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from .. import services

MSK = ZoneInfo("Europe/Moscow")
PAGE_SIZE = 5
FAV_PAGE_SIZE = 5
MAX_CATEGORIES = 8
TEXT_LIMIT = 3900  # keep margin under the 4000-char API limit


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
    "📅 «Афиша» — ближайшие события. Под каждым есть кнопки:\n"
    "⭐ — в избранное, ⏰ — напомнить за день до начала, ℹ️ — подробности.\n\n"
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


def events_list_view(
    events,
    offset: int,
    has_more: bool,
    *,
    title: str = "📅 Афиша",
    nav_prefix: str = "ev:list",
    page_size: int = PAGE_SIZE,
) -> tuple[str, list[dict[str, Any]]]:
    """Paginated list: numbered lines + one action row per event + nav row."""
    if not events:
        text = "Ближайших мероприятий нет." if offset == 0 else "Больше мероприятий нет."
        return text, keyboard([cb("🏠 Меню", "menu")])

    lines = [title]
    lines += _event_lines(events, offset + 1)
    lines.append("\n⭐ — в избранное · ⏰ — напомнить · ℹ️ — подробнее")

    rows = _event_rows(events, offset + 1)
    nav = []
    if offset > 0:
        nav.append(cb("◀️", f"{nav_prefix}:{max(0, offset - page_size)}"))
    nav.append(cb("🏠", "menu"))
    if has_more:
        nav.append(cb("▶️", f"{nav_prefix}:{offset + page_size}"))
    rows.append(nav)
    return "\n".join(lines), keyboard(*rows)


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
