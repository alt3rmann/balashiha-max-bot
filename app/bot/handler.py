"""Webhook update handler for the events bot.

Parses MAX update payloads defensively (the upstream schema may evolve),
dispatches text commands and message_callback button taps. All screens are
built by app.bot.ui; this module only does I/O + dispatch.
"""

import logging
from datetime import timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from .. import services
from ..config import settings
from ..models import EventStatus
from . import ui
from .client import MaxApiClient

logger = logging.getLogger(__name__)


# ---------- update parsing ----------

def _sender(update: dict[str, Any]) -> tuple[int | None, dict[str, Any]]:
    """Resolve the acting user from message.sender / update.user / callback.user.

    In message_callback the embedded message.sender is the bot that posted the
    original keyboard message, while callback.user is the human who pressed it.
    Prefer callback.user so bot-identity filtering does not kill all buttons.
    """
    msg = update.get("message") or {}
    cb = update.get("callback") or {}
    sender = cb.get("user") or update.get("user") or msg.get("sender") or {}
    uid = sender.get("user_id") or sender.get("id")
    try:
        return (int(uid) if uid is not None else None), sender
    except (TypeError, ValueError):
        return None, sender


def _text(update: dict[str, Any]) -> str:
    msg = update.get("message") or {}
    body = msg.get("body") or {}
    return (body.get("text") or msg.get("text") or "").strip()


# ---------- reply builders (pure logic, side effects in caller) ----------

def _category_for(state: ui.FilterState, categories: list[str]) -> str | None:
    return categories[state.cat] if 0 <= state.cat < len(categories) else None


async def _events_screen(
    session: AsyncSession,
    state: ui.FilterState | None = None,
    *,
    user=None,
    text_query: str | None = None,
):
    state = state or ui.DEFAULT_FILTER
    event_type, block = ui.scope_filter(state.scope)
    categories = await services.list_categories(
        session, limit=ui.MAX_FILTER_CATEGORIES, event_type=event_type, block=block)
    subs = await services.list_subscriptions(session, user) if user is not None else []
    subscribed_categories = {s.category for s in subs if s.category}
    start, end = ui.period_bounds(state.per)
    age_min, age_max = ui.AGE_BOUNDS[state.age]
    events = await services.list_events_filtered(
        session,
        category=_category_for(state, categories),
        text=text_query,
        start=start,
        end=end,
        age_min=age_min,
        age_max=age_max,
        event_type=event_type,
        block=block,
        limit=ui.PAGE_SIZE + 1,
        offset=state.offset,
    )
    total = await services.count_events_filtered(
        session,
        category=_category_for(state, categories),
        text=text_query,
        start=start,
        end=end,
        age_min=age_min,
        age_max=age_max,
        event_type=event_type,
        block=block,
    )
    has_more = len(events) > ui.PAGE_SIZE
    page = events[: ui.PAGE_SIZE]

    # recurring events show once with the nearest upcoming occurrence date;
    # series with no future sessions left are dropped from the afisha.
    from ..services.recurrence import display_dates_for, is_recurring
    display_dates = await display_dates_for(session, page)
    page = [ev for ev in page if not is_recurring(ev) or ev.id in display_dates]

    title = "📅 Афиша"
    if text_query:
        title += f": поиск «{text_query[:40]}»"
    else:
        label = ui.filter_label(state, categories)
        if label:
            title += f": {label}"
    return ui.events_list_view(
        page, state.offset, has_more,
        title=title, filter_state=state, total=total, categories=categories,
        subscribed_categories=subscribed_categories, display_dates=display_dates,
    )


async def _category_picker(session: AsyncSession, state: ui.FilterState):
    event_type, block = ui.scope_filter(state.scope)
    categories = await services.list_categories(
        session, limit=ui.MAX_FILTER_CATEGORIES, event_type=event_type, block=block)
    return ui.category_picker_view(categories, state)


async def _favorites_screen(session: AsyncSession, user, offset: int):
    events = await services.list_favorites(session, user)
    page = events[offset : offset + ui.FAV_PAGE_SIZE]
    return ui.favorites_list_view(
        page, offset, offset + ui.FAV_PAGE_SIZE < len(events), total=len(events))


def _split_ref_back(arg: str | None) -> tuple[str, str | None]:
    """'<ref>:<back...>' -> (ref, back); back is None when absent."""
    parts = (arg or "").split(":", 1)
    return parts[0], (parts[1] or None) if len(parts) > 1 else None


async def _event_card_reply(session: AsyncSession, user, arg: str | None):
    """Render the event card for '<ref>[:<back>]'; used by view/fav/unfav."""
    ref, back = _split_ref_back(arg)
    event = await services.get_event_by_user_ref(session, ref)
    if event is None or event.deleted_at is not None or event.status == EventStatus.draft:
        # drafts were never published: a stale link must not leak them
        return "Событие не найдено.", None, None
    is_fav = await services.is_tracked(session, user, event.id)
    occurrences = None
    occ_reminded = None
    from ..services.recurrence import is_recurring, upcoming_occurrences
    if is_recurring(event):
        occurrences = await upcoming_occurrences(session, event, limit=ui.OCCURRENCE_SCHEDULE_ROWS)
        occ_reminded = await services.list_occ_reminded(session, user, event.id)
    text, att = ui.event_card(
        event, back, is_favorite=is_fav, occurrences=occurrences, occ_reminded=occ_reminded)
    return None, text, att


async def _do_favorite(session: AsyncSession, user, arg: str):
    """'ev:fav' is the tracking toggle-on: favorite + reminders in one action.
    Recurring series track schedule CHANGES only — the note says so."""
    ref, _ = _split_ref_back(arg)
    event = await services.get_event_by_user_ref(session, ref)
    if event is None:
        return "Событие не найдено.", None, None
    ok = await services.track_event(session, user, event)
    from ..services.recurrence import is_recurring
    if is_recurring(event):
        note = (
            "Отслеживаю — пришлю изменения расписания 🔔" if ok
            else "Уже отслеживается 🔔"
        )
    else:
        note = "Отслеживаю — напомню перед началом 🔔" if ok else "Уже отслеживается 🔔"
    _, text, att = await _event_card_reply(session, user, arg)
    return note, text, att


async def _do_unfavorite(session: AsyncSession, user, arg: str):
    ref, _ = _split_ref_back(arg)
    event = await services.get_event_by_user_ref(session, ref)
    if event is None:
        return "Событие не найдено.", None, None
    ok = await services.untrack_event(session, user, event)
    note = "Больше не отслеживается 🔕" if ok else "Оно и не отслеживалось."
    _, text, att = await _event_card_reply(session, user, arg)
    return note, text, att


async def _subs_screen(session: AsyncSession, user):
    categories = await services.list_categories(session)
    subs = await services.list_subscriptions(session, user)
    return ui.subscriptions_menu(categories, subs)


def _cat_index(categories: list[str], category: str) -> int:
    """FilterState works with indexes into the filter categories list."""
    try:
        return categories.index(category)
    except ValueError:
        return -1


async def _handle_free_text(session: AsyncSession, text: str, user) -> tuple[str, list | None]:
    """Free-form user text: recognize the intended sport (even when the
    afisha has no such category), or fall back to plain title search.

    Key UX rule: never pretend a neighbouring sport IS what the user asked
    for. 'футбол' with only мини-футбол in the DB means an honest
    'football events: none yet' + a subscribe button for football itself
    + мини-футбол as a clearly-labelled alternative."""
    from ..services.sport_match import candidates, match_sport, recognize_any

    categories_all = await services.list_categories(session)
    filter_cats = categories_all[: ui.MAX_FILTER_CATEGORIES]

    # 1. confident hit on an existing category -> filtered afisha at once
    match = match_sport(text, categories_all)
    if match is not None and match.category in filter_cats:
        state = ui.FilterState(cat=filter_cats.index(match.category))
        rtext, att = await _events_screen(session, state, user=user)
        return f"Понял: «{match.category}» 🏷\n\n" + rtext, att

    # 2. recognized sport with no exact category in the DB -> honest answer
    known = recognize_any(text)
    subs = await services.list_subscriptions(session, user)
    subbed = {s.category for s in subs}
    if known and known not in categories_all:
        btn_rows = []
        if known in subbed:
            lines = [
                f"Событий по «{known}» пока нет в афише — но ты уже подписан,",
                "как только появятся, сразу пришлю сообщение 🔔",
            ]
        else:
            lines = [
                f"Событий по «{known}» пока нет в афише.",
                "Могу прислать сообщение, как только появятся:",
            ]
            btn_rows.append([ui.cb(f"🔔 Сообщить, когда появится «{known[:20]}»", f"sub:any:{known[:40]}")])
        neighbours = [c for c in candidates(text, categories_all) if c.category in filter_cats and c.category != known]
        if neighbours:
            lines.append("\nПохожее из того, что есть:")
            for c in neighbours[:2]:
                idx = filter_cats.index(c.category)
                btn_rows.append([ui.cb(f"🏷 {c.category[:28]}", ui.FilterState(cat=idx).list_payload(0))])
        btn_rows.append([ui.cb("🏠 Меню", "menu")])
        return "\n".join(lines), ui.keyboard(*btn_rows)

    # 3. unsure between existing categories -> candidate buttons
    cands = [c for c in candidates(text, categories_all) if c.category in filter_cats]
    if cands:
        btn_rows = []
        for c in cands:
            idx = filter_cats.index(c.category)
            btn_rows.append([ui.cb(f"🏷 {c.category[:28]}", ui.FilterState(cat=idx).list_payload(0))])
        btn_rows.append([ui.cb("🏠 Меню", "menu")])
        names = " или ".join(f"«{c.category}»" for c in cands)
        return (
            f"Не совсем понял 🤔 Ты про {names}? Тогда жми кнопку. Если нет — просто уточни текстом.",
            ui.keyboard(*btn_rows),
        )

    # 4. no sport detected: plain title/location search
    rtext, att = await _events_screen(session, user=user, text_query=text)
    return rtext, att


async def _handle_pending_state(session: AsyncSession, text: str, user, client=None) -> tuple[str, list | None] | None:
    """Stateful input intercept (Phase 6): runs BEFORE sport_match — a pending
    prompt owns the next plain-text message no matter how sport-like it looks.
    Returns None when there is no active state (normal handling continues).
    Slash-commands bypass the state on purpose."""
    if text.strip().startswith("/"):
        return None
    state = await services.get_user_state(session, user)
    if state is None:
        return None
    if state.state == "awaiting_question":
        await services.add_organizer_question(session, user, text)
        await services.clear_user_state(session, user)
        # admins get a MAX ping with a link to the admin inbox; failures
        # inside never reach the user-facing reply
        try:
            await services.notify_admins_new_question(session, client, text)
        except Exception:
            logger.exception("admin question notify failed")
        return (
            "Принял, передал организаторам ✅ Спасибо!\n"
            "Ответим в меру возможностей — а пока можно посмотреть афишу.",
            ui.main_menu()[1],
        )
    if state.state == "awaiting_feedback_comment":
        feedback_id = state.payload or ""
        saved = feedback_id.isdigit() and await services.save_feedback_comment(session, int(feedback_id), text)
        await services.clear_user_state(session, user)
        if saved:
            return "Спасибо, записал! Это очень помогает организаторам 🙌", None
        return "Спасибо! 🙌", None
    # unknown stale state: drop it, treat the message normally
    await services.clear_user_state(session, user)
    return None


async def _handle_command(session: AsyncSession, text: str, user, client=None) -> tuple[str, list | None]:
    """Text commands — kept working, now returning (text, attachments)."""
    # pending multi-step input owns the next plain-text message; this check
    # must precede sport_match so a question like «хоккей» isn't misread
    # as a sport search while the bot waits for the question text
    pending = await _handle_pending_state(session, text, user, client)
    if pending is not None:
        return pending
    parts = text.split(maxsplit=1)
    cmd = parts[0].lower().lstrip("/")
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in ("start", "help"):
        return ui.main_menu()
    if cmd == "events":
        return await _events_screen(session, user=user, text_query=arg or None)
    if cmd == "fav" and arg:
        note, _, _ = await _do_favorite(session, user, arg)
        return note, None
    if cmd == "favorites":
        return await _favorites_screen(session, user, 0)
    if cmd == "subscribe":
        await services.add_subscription(session, user, arg or None)
        return f"Подписка оформлена{': ' + arg if arg else ' на все события'} 🔔", None
    if cmd == "subscriptions":
        return await _subs_screen(session, user)
    if cmd == "remind" and arg:
        note, text, att = await _do_favorite(session, user, arg)
        return (text or note or "Готово"), att
    if cmd == "report":
        if arg:
            await services.add_error_report(session, user, arg)
            return "Спасибо, отчёт отправлен ✅", None
        return "Напиши сообщение вида: /report <что не так>", None
    if not text.strip().startswith("/"):
        return await _handle_free_text(session, text, user)
    return "Не понял команду. Кнопка «❓ Помощь» в меню подскажет, что я умею.", ui.main_menu()[1]


# Reply modes: 'edit' replaces the tapped message in place (legacy default),
# 'append' leaves it untouched and posts the screen as a NEW message at the
# bottom of the chat. Section navigation (menu/comp/mass/pg/sub/ev:view, both
# forward and «Назад» — back is also a tree transition) uses append so the
# user never gets stuck inside a stale menu message high up in the history.
# Feeds (ev:list/ev:fl + pagination, filter pickers) and state toggles stay
# edit-in-place. fav:list is ALWAYS edit even though it is a menu entry:
# its payload cannot distinguish first entry from pagination, and append-mode
# paging would spam the chat — accepted trade-off, do not "fix" without
# changing the payload grammar first.
def _edit(note: str | None, text: str | None = None, att: list | None = None):
    return (note, text, att, "edit")


def _append(note: str | None, text: str | None = None, att: list | None = None):
    return (note, text, att, "append")


def _note(note: str | None):
    return (note, None, None, "edit")


async def _callback_reply(session: AsyncSession, callback: dict[str, Any], user) -> tuple[str | None, str | None, list | None, str]:
    """Resolve a callback payload.

    Returns (notification, message_or_None, attachments_or_None, mode).
    mode='edit': the tapped message is edited in place when message is set.
    mode='append': the screen is sent as a new message; the tapped message
    keeps its content. notification-only actions leave message None.
    """
    action, arg = ui.parse_payload(callback.get("payload"))

    if action == "menu":
        text, att = ui.main_menu()
        return _append(None, text, att)
    if action == "help":
        text, att = ui.help_screen()
        return _append(None, text, att)
    if action == "myid":
        # Organizers need their max_user_id for the admin_notify_users
        # setting; asking them to dig it out of MAX internals doesn't work.
        return _edit(
            None,
            f"Твой id в MAX: `{user.max_user_id}`\n\nПерешли его администратору афиши — нужен для уведомлений и настроек.",
            ui.keyboard([ui.cb("🏠 Меню", "menu")]),
        )

    # ---------- service scenarios (Phase 6) ----------
    if action == "ask":
        await services.set_user_state(session, user, "awaiting_question")
        text, att = ui.question_prompt()
        return _edit(None, text, att)
    if action == "fb:skip":
        # «пропустить» on the optional-comment prompt: just drop the state
        await services.clear_user_state(session, user)
        return _edit("Спасибо за оценку! 🙌", "Понял, без комментария.", None)
    if action.startswith("fb:"):
        # fb:<ref>:up|down — post-event rating from the «Как прошло?» message
        # (parse_payload folds the first two segments into the action)
        ref = action[3:]
        rating = (arg or "").strip()
        if rating not in ("up", "down"):
            return _note("Кнопка устарела — открой меню заново.")
        event = await services.get_event_by_user_ref(session, ref)
        if event is None:
            return _note("Событие не найдено.")
        fb = await services.save_rating(session, user, event.id, rating)
        if fb is None:
            return _note("Не понял оценку.")
        await services.set_user_state(session, user, "awaiting_feedback_comment", payload=str(fb.id))
        text, att = ui.feedback_comment_prompt()
        note = "👍 Записал!" if rating == "up" else "👎 Записал."
        return _edit(note, text, att)

    # ---------- navigation tree (Phase 5) ----------
    if action == "comp":
        text, att = ui.competition_role_view()
        return _append(None, text, att)
    if action == "comp:role":
        role = (arg or "").strip()
        if role == "p":
            categories = await services.list_categories(
                session, limit=ui.MAX_FILTER_CATEGORIES, event_type="competition")
            text, att = ui.nav_sport_picker_view(
                categories, "c", back_payload="comp",
                title="🏅 Выбери вид спорта — покажу соревнования по нему:")
            return _append(None, text, att)
        if role == "z":
            state = ui.FilterState(scope="c")
            text, att = await _events_screen(session, state, user=user)
            return _append(None, text, att)
    if action == "mass":
        if arg is None:
            text, att = ui.mass_blocks_view()
            return _append(None, text, att)
        # mass:<something> fell through to the branches below
    if action == "mass:sched":
        if arg is None:
            text, att = ui.mass_sched_view()
            return _append(None, text, att)
        sub = arg.strip()
        if sub in ("parks", "grounds"):
            locations = await services.list_block_locations(session, sub)
            text, att = ui.location_picker_view(locations, sub)
            return _append(None, text, att)
        if sub == "ice:events":
            # afisha of the ice block (parse_payload folds 'mass:sched:ice:events'
            # into action 'mass:sched' + arg 'ice:events'). Append-mode entry
            # like mass:events; further paging/filtering rides ev:fl edit mode
            # with scope 'i'.
            state = ui.FilterState(per="m", scope="i")
            text, att = await _events_screen(session, state, user=user)
            return _append(None, text, att)
        if sub == "ice":
            titles = {}
            for slug, _fallback in ui.ICE_PAGE_SLUGS:
                page = await services.get_page_by_slug(session, slug)
                if page is not None:
                    titles[slug] = page.title
            text, att = ui.ice_view(titles)
            return _append(None, text, att)
    if action == "mass:loc":
        parsed = ui.parse_loc_payload(arg or "")
        if parsed is not None:
            block, idx = parsed
            locations = await services.list_block_locations(session, block)
            if 0 <= idx < len(locations):
                location = locations[idx]
                events = await services.list_location_events(session, block, location)
                from ..services.recurrence import display_dates_for
                display_dates = await display_dates_for(session, events)
                text, att = ui.location_schedule_view(events, location, block, idx, display_dates)
                return _append(None, text, att)
        return _note("Место не найдено — возможно, расписание изменилось.")
    if action == "mass:events":
        state = ui.FilterState(per="m", scope="m")
        text, att = await _events_screen(session, state, user=user)
        return _append(None, text, att)
    if action == "mass:long":
        categories = await services.list_categories(
            session, limit=ui.MAX_FILTER_CATEGORIES, event_type="mass", block="longevity")
        text, att = ui.nav_sport_picker_view(
            categories, "l", back_payload="mass",
            title="🌿 Активное долголетие — выбери вид активности:")
        return _append(None, text, att)
    if action == "mass:gto":
        # ГТО branch: 'mass:gto' is the section hub (afisha + info entries),
        # 'mass:gto:events' the afisha of block gto. The bare info page used
        # to be the whole branch — it hid every block-gto event (Анна 2026-12).
        if (arg or "").strip() == "events":
            state = ui.FilterState(per="m", scope="g")
            text, att = await _events_screen(session, state, user=user)
            return _append(None, text, att)
        text, att = ui.gto_section_view()
        return _append(None, text, att)

    if action.startswith("occrem"):
        # occrem:<occ-hex>[:<back>] — per-date reminder toggle
        occ_hex = action[len("occrem:"):] if action.startswith("occrem:") else ""
        from ..services.recurrence import get_occurrence_by_hex, is_recurring, upcoming_occurrences
        occ = await get_occurrence_by_hex(session, occ_hex)
        if occ is None:
            return _note("Дата не найдена — расписание могло измениться.")
        if getattr(occ.status, "value", occ.status) == "cancelled":
            return _note("Эта дата отменена — напоминание не ставится.")
        reminding = await services.toggle_occurrence_reminder(session, user, occ)
        day = ui.fmt_dt(occ.starts_at, "%d.%m")
        note = (
            f"Напомню про {day} 🔔" if reminding
            else f"Напоминание на {day} снято 🔕"
        )
        event = await services.get_event(session, occ.event_id)
        if event is None:
            return _note(note)
        is_fav = await services.is_tracked(session, user, event.id)
        occurrences = await upcoming_occurrences(session, event, limit=ui.OCCURRENCE_SCHEDULE_ROWS)
        occ_reminded = await services.list_occ_reminded(session, user, event.id)
        text, att = ui.event_card(
            event, arg, is_favorite=is_fav, occurrences=occurrences, occ_reminded=occ_reminded)
        return _edit(note, text, att)

    if action == "ev:list":
        try:
            offset = int(arg or 0)
        except ValueError:
            offset = 0
        state = ui.DEFAULT_FILTER if offset == 0 else ui.FilterState(offset=offset)
        text, att = await _events_screen(session, state, user=user)
        return _edit(None, text, att)
    if action == "ev:fl":
        state = ui.parse_filter_code(arg or "")
        text, att = await _events_screen(session, state, user=user)
        return _edit(None, text, att)
    if action == "ev:fcat":
        state = ui.parse_filter_code(arg or "")
        text, att = await _category_picker(session, state)
        return _edit(None, text, att)
    if action == "ev:fper":
        state = ui.parse_filter_code(arg or "")
        text, att = ui.period_picker_view(state)
        return _edit(None, text, att)
    if action == "ev:fage":
        state = ui.parse_filter_code(arg or "")
        text, att = ui.age_picker_view(state)
        return _edit(None, text, att)
    if action == "fav:list":
        # Always edit-in-place: the payload cannot tell first entry from
        # pagination, and append-mode paging would flood the chat. Entering
        # «Отслеживаемые» from the menu therefore also edits — documented
        # exception to the append-navigation rule.
        try:
            offset = int(arg or 0)
        except ValueError:
            offset = 0
        text, att = await _favorites_screen(session, user, max(0, offset))
        return _edit(None, text, att)
    if action == "ev:view":
        note, text, att = await _event_card_reply(session, user, arg)
        if text is None:
            return _edit(note, text, att)
        return _append(note, text, att)
    if action == "ev:fav":
        note, text, att = await _do_favorite(session, user, arg or "")
        return _edit(note, text, att)
    if action == "ev:unfav":
        note, text, att = await _do_unfavorite(session, user, arg or "")
        return _edit(note, text, att)
    if action == "ev:rem":
        note, text, att = await _do_favorite(session, user, arg or "")
        return _edit(note, text, att)
    if action == "ev:sub":
        parts = (arg or "").split(":", 1)
        try:
            idx = int(parts[0])
        except ValueError:
            return _note("Вид спорта не найден.")
        # the index is into the SAME scoped list the afisha rendered, so
        # resolve scope from the carried filter state before loading categories
        state = ui.parse_filter_code(parts[1]) if len(parts) > 1 else ui.FilterState(cat=idx)
        event_type, block = ui.scope_filter(state.scope)
        categories = await services.list_categories(
            session, limit=ui.MAX_FILTER_CATEGORIES, event_type=event_type, block=block)
        if not (0 <= idx < len(categories)):
            return _note("Вид спорта не найден.")
        category = categories[idx]
        existing = {s.category for s in await services.list_subscriptions(session, user)}
        if category in existing:
            await services.remove_subscription_category(session, user, category)
            note = f"Отписался от «{category}»"
        else:
            await services.add_subscription(session, user, category)
            note = f"Подписался на «{category}» 🔔 Пришлю новые события этого вида."
        # Return to the same filtered afisha page with the button state updated.
        if state.cat < 0:
            state = ui.FilterState(cat=idx, scope=state.scope)
        text, att = await _events_screen(session, state, user=user)
        return _edit(note, text, att)
    if action == "noop":
        return _edit(None, None, None)
    if action == "sub:menu":
        text, att = await _subs_screen(session, user)
        return _append(None, text, att)
    if action == "sub:list":
        subs = await services.list_subscriptions(session, user)
        text, att = ui.my_subscriptions_view(subs)
        return _append(None, text, att)
    if action == "sub:unsub":
        try:
            idx = int(arg or 0)
        except ValueError:
            idx = -1
        subs = await services.list_subscriptions(session, user)
        if 0 <= idx < len(subs):
            removed = await services.remove_subscription(session, user, subs[idx].id)
            label = subs[idx].category or "все события"
            note = f"Отписался от «{label}» 🔕" if removed else "Этой подписки уже нет."
        else:
            note = "Подписка не найдена."
        text, att = await _subs_screen(session, user)
        return _edit(note, text, att)
    if action == "sub:all":
        await services.add_subscription(session, user, None)
        text, att = await _subs_screen(session, user)
        return _edit("Подписан на все новые события 🔔", text, att)
    if action == "sub:cat":
        try:
            idx = int(arg or 0)
        except ValueError:
            idx = -1
        categories = await services.list_categories(session)
        if 0 <= idx < len(categories):
            cat = categories[idx]
            await services.add_subscription(session, user, cat)
            text, att = await _subs_screen(session, user)
            return _edit(f"Подписан на «{cat}» 🔔", text, att)
        return _note("Категория не найдена.")

    if action == "sub:any":
        cat = (arg or "").strip()
        if cat:
            await services.add_subscription(session, user, cat)
            return _note(f"Готово 🔔 Сообщу, когда появятся события по «{cat}».")
        return _note("Категория не найдена.")

    if action == "pg:sub":
        # pg:sub:<slug>[:<back>] — the back code rides along so the re-rendered
        # page keeps its «Назад» target (ice/mass), not just the menu.
        parts = (arg or "").split(":")
        slug = parts[0].strip()
        back = parts[1].strip() if len(parts) > 1 else ""
        page = await services.get_page_by_slug(session, slug)
        if page is None or slug not in ui.TRACKABLE_PAGE_SLUGS:
            return _note("Страница не найдена.")
        subscribed = await services.toggle_page_subscription(session, user, slug)
        note = (
            "Отслеживаю обновления 🔔 Пришлю сообщение, когда организаторы выложат новые ссылки."
            if subscribed else "Больше не отслеживается 🔕"
        )
        events = await services.list_red_machine_events(session)
        text, att = ui.info_page_view(page, subscribed=subscribed, back=back or None, events=events)
        return _edit(note, text, att)

    if action.startswith("pg:") or action == "pg":
        slug = arg if action == "pg" else action[3:]
        slug = (slug or "").strip()
        page = await services.get_page_by_slug(session, slug)
        if page is None:
            return _note("Страница не найдена — возможно, её сняли с публикации.")
        subscribed = await services.is_page_subscribed(session, user, slug)
        events = await services.list_red_machine_events(session) if slug == "ice-red-machine" else None
        text, att = ui.info_page_view(page, subscribed=subscribed, back=(arg or "").strip() or None, events=events)
        return _append(None, text, att)

    logger.info("unknown callback payload: %r", callback.get("payload"))
    return _note("Кнопка устарела — открой меню заново.")


# ---------- transport ----------

async def _send(client: MaxApiClient, sender_id: int, text: str, attachments: list | None) -> None:
    try:
        if attachments:
            result = await client.send_message(user_id=sender_id, text=text, attachments=attachments)
        else:
            result = await client.send_message(user_id=sender_id, text=text)
        logger.info("reply sent to %s result=%s", sender_id, result)
    except Exception:
        logger.exception("failed to send reply to %s", sender_id)


async def _answer(client: MaxApiClient, callback_id: str, notification: str | None, text: str | None, attachments: list | None) -> None:
    message = None
    if text is not None:
        message = {"text": text, "attachments": attachments or []}
    try:
        await client.answer_callback(callback_id, text=notification, message=message)
    except Exception:
        logger.exception("failed to answer callback %s", callback_id)


async def handle_update(session: AsyncSession, update: dict[str, Any], client: MaxApiClient | None = None) -> None:
    """Process one MAX update. Side effects: DB writes + optional API replies."""
    update_type = update.get("update_type") or update.get("type") or ""
    sender_id, sender = _sender(update)
    logger.info("received update type=%s sender=%s", update_type or "unknown", sender_id)

    if sender_id is None:
        logger.info("update without sender (type=%s); ignored", update_type)
        return
    if sender_id == settings.max_bot_user_id:
        # MAX may echo bot-originated messages/updates back to the webhook;
        # never create a subscriber record for the bot itself.
        logger.info("update from bot identity %s; ignored", sender_id)
        return

    user = await services.get_or_create_user(
        session,
        max_user_id=sender_id,
        username=sender.get("username") or sender.get("name"),
        first_name=sender.get("first_name"),
    )

    can_send = client is not None and client.token

    if update_type == "bot_started":
        text, attachments = ui.main_menu()
        if can_send:
            await _send(client, sender_id, text, attachments)  # type: ignore[arg-type]
        else:
            logger.info("reply suppressed (no client token): %s", text[:80])
        return

    if update_type == "message_callback":
        callback = update.get("callback") or {}
        callback_id = callback.get("callback_id")
        notification, new_text, attachments, mode = await _callback_reply(session, callback, user)
        if can_send and callback_id:
            if mode == "append" and new_text is not None:
                # append navigation: the tapped message keeps its content —
                # answer the callback WITHOUT a message payload (the client
                # omits the notification key entirely when text is None, and
                # an empty JSON body is a valid /answers call), then post the
                # screen as a new message at the bottom of the chat.
                await _answer(client, callback_id, notification, None, None)  # type: ignore[arg-type]
                await _send(client, sender_id, new_text, attachments)  # type: ignore[arg-type]
            else:
                await _answer(client, callback_id, notification, new_text, attachments)  # type: ignore[arg-type]
        else:
            logger.info(
                "callback reply suppressed (no token/callback_id): %r %r",
                notification, (new_text or "")[:60],
            )
        return

    text = _text(update)
    if not text:
        logger.info("update %s has no text; ignored", update_type)
        return
    reply, attachments = await _handle_command(session, text, user, client)
    if can_send:
        await _send(client, sender_id, reply, attachments)  # type: ignore[arg-type]
    else:
        logger.info("reply suppressed (no client token): %s", reply[:80])
