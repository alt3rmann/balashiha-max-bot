"""Server-rendered admin UI (/admin): login, event CRUD, import control.

No SPA: FastAPI + Jinja2 + a single local CSS file. Auth is a signed
session cookie (SessionMiddleware in main.py); credentials come from
ADMIN_USERNAME/ADMIN_PASSWORD env. When unset the whole /admin returns 503.
"""
import json
import logging
import re
import secrets
import uuid
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import cast, func, or_, select, Text
from sqlalchemy.ext.asyncio import AsyncSession

from .bot.ui import event_card
from .config import settings
from .db import get_session
from .models import (
    EVENT_BLOCKS, EVENT_TYPES, RECURRENCE_KINDS, WEEKDAY_CODES, Event, EventOccurrence, EventStatus, OccurrenceStatus,
)
from .services.events import TRANSITIONS, apply_status, can_transition, is_event_visible, is_visible_status
from .services.settings import get_import_last, is_import_enabled, set_setting, IMPORT_ENABLED_KEY, IMPORT_LAST_KEY

logger = logging.getLogger(__name__)
MSK = ZoneInfo("Europe/Moscow")
PAGE_SIZE = 20

templates = Jinja2Templates(directory=str(Path(__file__).parent / "admin_templates"))

router = APIRouter(prefix="/admin")


# ---------------- presentation helpers (templates only) ----------------

_MONTHS_SHORT = ["янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"]
_WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


def date_parts(dt: datetime | None) -> dict | None:
    """Split a datetime into pieces for the date tile in the events list."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local = dt.astimezone(MSK)
    return {
        "day": local.day,
        "month": _MONTHS_SHORT[local.month - 1],
        "weekday": _WEEKDAYS[local.weekday()],
        "year": local.year,
        "time": local.strftime("%H:%M"),
        "past": dt < datetime.now(timezone.utc),
    }


def sport_hue(name: str | None) -> int:
    """Stable hue (0-359) per sport so the same sport keeps its colour."""
    if not name:
        return 210
    return zlib.crc32(name.strip().lower().encode("utf-8")) % 360


# Russian labels for the life-cycle status (select options + list badges).
STATUS_LABELS: dict[str, str] = {
    EventStatus.draft.value: "Черновик",
    EventStatus.announced.value: "Анонс",
    EventStatus.registration.value: "Регистрация",
    EventStatus.ongoing.value: "Идёт",
    EventStatus.results.value: "Итоги",
    EventStatus.archive.value: "Архив",
    EventStatus.cancelled.value: "Отменено",
}


# Russian labels for event classification (form selects, list hints).
EVENT_TYPE_LABELS: dict[str, str] = {
    "competition": "Соревнование",
    "mass": "Физкультура для всех",
}
EVENT_BLOCK_LABELS: dict[str, str] = {
    "parks": "Парки",
    "grounds": "Площадки",
    "ice": "Катки",
    "longevity": "Активное долголетие",
    "mass_events": "Массовые мероприятия",
    "gto": "ГТО",
}
assert tuple(EVENT_TYPE_LABELS) == EVENT_TYPES and tuple(EVENT_BLOCK_LABELS) == EVENT_BLOCKS
FORMAT_SUGGESTIONS: tuple[str, ...] = ("личный", "командный", "смешанный")


def status_value(ev_or_status) -> str:
    st = getattr(ev_or_status, "status", ev_or_status)
    if st is None:
        return EventStatus.draft.value
    return getattr(st, "value", st)


def status_options(current: str | None) -> list[str]:
    """Statuses the form may offer: everything for a new event, otherwise the
    current one plus its legal next steps (in life-cycle order)."""
    if not current:
        return [s.value for s in EventStatus]
    cur = EventStatus(current)
    return [s.value for s in EventStatus if s == cur or s in TRANSITIONS[cur]]


RECURRENCE_LABELS: dict[str, str] = {"none": "Не повторяется", "weekly": "Еженедельно", "manual": "Вручную по датам"}
WEEKDAY_LABELS: dict[str, str] = dict(zip(WEEKDAY_CODES, ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]))
OCC_STATUS_LABELS: dict[str, str] = {"scheduled": "по расписанию", "cancelled": "отменено", "moved": "перенесено"}
assert tuple(RECURRENCE_LABELS) == RECURRENCE_KINDS

templates.env.globals.update(
    date_parts=date_parts, sport_hue=sport_hue, STATUS_LABELS=STATUS_LABELS,
    status_value=status_value, status_options=status_options,
    EVENT_TYPE_LABELS=EVENT_TYPE_LABELS, EVENT_BLOCK_LABELS=EVENT_BLOCK_LABELS,
    RECURRENCE_LABELS=RECURRENCE_LABELS, to_msk_input=lambda dt: _to_msk_input(dt), fmt_occ=lambda dt: fmt_occ(dt), WEEKDAY_LABELS=WEEKDAY_LABELS, OCC_STATUS_LABELS=OCC_STATUS_LABELS,
    FORMAT_SUGGESTIONS=FORMAT_SUGGESTIONS,
    is_visible_status=is_visible_status,
)

_ISSUE_RE = re.compile(r"^row (-?\d+) \[([a-z_]+)\] (.*)$", re.S)
ISSUE_LABELS = {
    "skipped_status": "Строка не опубликована в таблице",
    "missing_field": "Не заполнено обязательное поле",
    "invalid_date": "Не удалось распознать дату",
    "invalid_time": "Не удалось распознать время",
    "invalid_range": "Окончание раньше начала",
    "category_is_datetime": "В колонке вида спорта стоит дата",
    "validation_error": "Ошибка в данных строки",
    "unexpected_error": "Непредвиденная ошибка",
    "fetch_error": "Таблица недоступна",
    "parse_error": "Не удалось прочитать таблицу",
}


def _import_breakdown(last: dict | None) -> dict | None:
    """Split stored issue messages into 'skipped drafts' and real problems."""
    if not last:
        return None
    rows: list[dict] = []
    for raw in last.get("issue_messages") or []:
        m = _ISSUE_RE.match(str(raw))
        if m:
            row, code, msg = int(m.group(1)), m.group(2), m.group(3)
        else:
            row, code, msg = None, "", str(raw)
        rows.append({
            "row": row if row is None or row < 0 else row + 2,  # sheet line (header = 1)
            "code": code,
            "label": ISSUE_LABELS.get(code, "Замечание"),
            "message": msg,
            "skipped": code == "skipped_status",
        })
    skipped = sum(1 for r in rows if r["skipped"])
    problems = [r for r in rows if not r["skipped"]]
    total = int(last.get("issues") or 0)
    return {
        "skipped": skipped,
        "problems": problems,
        "problem_count": len(problems),
        "not_shown": max(0, total - len(rows)),
    }


def _preview_buttons(ev: Event) -> list[list[str]]:
    """Inline keyboard of the bot card as rows of button captions."""
    _, kb = event_card(ev)
    try:
        return [[b.get("text", "") for b in row] for row in kb[0]["payload"]["buttons"]]
    except (IndexError, KeyError, TypeError):
        return []


def admin_configured() -> bool:
    return bool(settings.admin_username and settings.admin_password)


def _require_admin(request: Request) -> None:
    """Gate for every /admin page: 503 when unconfigured, redirect to login
    when unauthenticated."""
    if not admin_configured():
        raise HTTPException(status_code=503, detail="admin is not configured")
    if not request.session.get("admin"):
        raise HTTPException(status_code=303, headers={"Location": "/admin/login"})


def _flash(request: Request, text: str, kind: str = "ok") -> None:
    request.session.setdefault("flash", []).append({"kind": kind, "text": text})


def _pop_flash(request: Request) -> list[dict]:
    return request.session.pop("flash", [])


def _ctx(request: Request, **kw) -> dict:
    return {"request": request, "flashes": _pop_flash(request), **kw}


def _to_msk_input(dt: datetime | None) -> str:
    """datetime-local input value in Europe/Moscow."""
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(MSK).strftime("%Y-%m-%dT%H:%M")


def fmt_msk(dt: datetime | None, fmt: str = "%d.%m.%Y %H:%M") -> str:
    if dt is None:
        return "—"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(MSK).strftime(fmt)


def fmt_occ(dt: datetime | None) -> str:
    """'пн 15.06.2030 18:30' in Moscow time (occurrence table)."""
    if dt is None:
        return "—"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local = dt.astimezone(MSK)
    return f"{_WEEKDAYS[local.weekday()]} {local.strftime('%d.%m.%Y %H:%M')}"


def _parse_dt_local(value: str | None) -> datetime | None:
    """Parse a datetime-local value as Moscow time -> aware UTC."""
    if not value:
        return None
    dt = datetime.fromisoformat(value.strip())
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=MSK)
    return dt.astimezone(timezone.utc)


def _age_bounds(age: str | None) -> tuple[str, str]:
    from .services import parse_age_range
    rng = parse_age_range(age)
    if rng is None:
        return "", ""
    return str(rng[0]), str(rng[1])


def _times_form_data(raw_json: str | None) -> dict:
    """recurrence_times JSON -> {code: 'HH:MM'} for the template."""
    if not raw_json:
        return {}
    try:
        raw = json.loads(raw_json)
    except (ValueError, TypeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {c: str(v) for c, v in raw.items() if c in WEEKDAY_CODES}


def _event_form_data(ev: Event | None) -> dict:
    if ev is None:
        return {"is_free": True, "is_active": True, "status": EventStatus.announced.value,
                "event_type": "competition", "block": "", "format": "",
                "recurrence_kind": "none", "recurrence_days": [], "recurrence_until": "",
                "duration_minutes": "", "manual_dates": [], "recurrence_times": {}}
    age_from, age_to = _age_bounds(ev.age)
    return {
        "title": ev.title or "", "category": ev.category or "",
        "description": ev.description or "", "location": ev.location or "",
        "district": ev.district or "", "audience": ev.audience or "",
        "organizer": ev.organizer or "", "contact": ev.contact or "",
        "url": ev.url or "", "registration": ev.registration or "",
        "participation": ev.participation or "", "price": ev.price or "",
        "starts_at": _to_msk_input(ev.starts_at),
        "ends_at": _to_msk_input(ev.ends_at),
        "age_from": age_from, "age_to": age_to,
        "is_free": ev.is_free, "is_active": ev.is_active,
        "status": status_value(ev),
        "event_type": ev.event_type or "competition", "block": ev.block or "",
        "format": ev.format or "",
        "recurrence_kind": ev.recurrence_kind or "none",
        "recurrence_days": [d for d in (ev.recurrence_days or "").split(",") if d],
        "recurrence_until": fmt_msk(ev.recurrence_until, "%Y-%m-%d") if ev.recurrence_until else "",
        "duration_minutes": str(ev.duration_minutes or ""),
        "manual_dates": [],
        "recurrence_times": _times_form_data(ev.recurrence_times),
    }


_URL_RE = re.compile(r"^https?://[^\s]{3,}$", re.I)
_PHONE_RE = re.compile(r"^[+]?[\d\s()\-]{5,20}$")

# Sport dictionary lives in services/sports (shared with the importer).
from .services.sports import BASE_SPORT_SUGGESTIONS, normalize_category  # noqa: F401



def _normalize_district(value: str | None) -> str | None:
    """Customer request (2026-12-15): unified spelling without the dot —
    'мкр Авиаторов', not 'мкр. Авиаторов' / 'Мкр. Авиаторов'."""
    val = (value or "").strip()
    if not val:
        return None
    val = re.sub(r"^\s*[Мм]кр\.?\s+", "мкр ", val)
    return val


def _validate_url(value: str | None, label: str, errors: list[str]) -> str | None:
    val = (value or "").strip()
    if not val:
        return None
    if not _URL_RE.match(val):
        errors.append(f"{label}: нужна ссылка вида https://…")
        return val
    return val


def _parse_status(form: dict, current: str | None, errors: list[str]) -> str:
    """Status from the form select. A form without the select (old cached
    page / API caller) falls back to the legacy «Опубликовано» checkbox:
    the current status is kept while its visibility matches the checkbox,
    otherwise it becomes announced/draft."""
    raw = (form.get("status") or "").strip()
    if raw:
        if raw not in STATUS_LABELS:
            errors.append("Неизвестный статус события")
            return current or EventStatus.draft.value
        return raw
    published = form.get("is_active") == "on"
    if current and is_visible_status(current) == published:
        return current
    return EventStatus.announced.value if published else EventStatus.draft.value


def _parse_classification(form, current: Event | None, errors: list[str]) -> dict:
    """event_type / block / format from the form.

    Block is required for mass events (one or several checkboxes, stored as a
    csv composite like category) and dropped for competitions. A form without
    the selects (old cached page) keeps the event's current values, so a save
    from a stale tab never reclassifies the event."""
    if "event_type" not in form and current is not None:
        etype, block = current.event_type or "competition", current.block
    else:
        etype = (form.get("event_type") or "competition").strip()
        # the field is checkboxes now: several 'block' values may arrive.
        # Legacy clients posting a single value still work — it is a 1-element list.
        picked = [b.strip() for b in _form_multi(form, "block") if b.strip()]
        if etype not in EVENT_TYPES:
            errors.append("Неизвестный тип события")
            etype = "competition"
        if etype == "mass":
            if not picked:
                errors.append("Для «Физкультуры для всех» выберите хотя бы один блок")
                block = None
            else:
                unknown = [b for b in picked if b not in EVENT_BLOCKS]
                if unknown:
                    errors.append("Неизвестный блок")
                    block = None
                else:
                    # canonical EVENT_BLOCKS order, deduped — stable csv
                    ordered = [b for b in EVENT_BLOCKS if b in picked]
                    block = ",".join(ordered)
        else:
            block = None
    if "format" not in form and current is not None:
        fmt = current.format
    else:
        fmt = (form.get("format") or "").strip()[:100] or None
    return {"event_type": etype, "block": block, "format": fmt}


def _form_multi(form, key: str) -> list[str]:
    """All values of a repeated field (checkboxes / hidden inputs)."""
    if hasattr(form, "getlist"):
        return [v for v in form.getlist(key) if isinstance(v, str)]
    v = form.get(key)
    return [v] if isinstance(v, str) else []


def _parse_recurrence(form, current: Event | None, errors: list[str]) -> dict | None:
    """Recurrence block of the form -> fields + manual dates.

    A form without the block (old cached page) returns None: the series is
    left as it is. manual_dates are datetime-local values (MSK)."""
    if "recurrence_kind" not in form:
        return None
    kind = (form.get("recurrence_kind") or "none").strip()
    if kind not in RECURRENCE_KINDS:
        errors.append("Неизвестный режим повторов")
        kind = "none"
    days = [d for d in WEEKDAY_CODES if d in _form_multi(form, "recurrence_days")]
    # Per-day time overrides: rtime_<code> inputs, HH:MM; empty = template time.
    # Only checked days are kept — a stray value of an unselected day is noise.
    times: dict[str, str] = {}
    for code in WEEKDAY_CODES:
        if code not in days:
            continue
        raw_t = (form.get(f"rtime_{code}") or "").strip()
        if not raw_t:
            continue
        try:
            hh, mm = raw_t.split(":")
            hh, mm = int(hh), int(mm)
            if not (0 <= hh <= 23 and 0 <= mm <= 59):
                raise ValueError
        except (ValueError, AttributeError):
            errors.append(f"Время «{raw_t}» ({code}): формат ЧЧ:ММ")
            continue
        times[code] = f"{hh:02d}:{mm:02d}"
    until = None
    raw_until = (form.get("recurrence_until") or "").strip()
    if raw_until:
        try:
            d = datetime.fromisoformat(raw_until)
            # inclusive last day: end of that day in Moscow
            until = datetime(d.year, d.month, d.day, 23, 59, tzinfo=MSK).astimezone(timezone.utc)
        except ValueError:
            errors.append("Некорректная дата «Повторять до»")
    duration = None
    raw_dur = (form.get("duration_minutes") or "").strip()
    if raw_dur:
        try:
            duration = int(raw_dur)
            if not 1 <= duration <= 24 * 60:
                raise ValueError
        except ValueError:
            errors.append("Длительность: целое число минут от 1 до 1440")
            duration = None
    manual: list[datetime] = []
    for raw in _form_multi(form, "manual_dates"):
        raw = raw.strip()
        if not raw:
            continue
        try:
            dt = _parse_dt_local(raw)
        except ValueError:
            errors.append(f"Некорректная дата повтора: {raw}")
            continue
        if dt is not None and dt not in manual:
            manual.append(dt)
    if kind == "weekly" and not days:
        errors.append("Для еженедельного повтора отметьте хотя бы один день недели")
    if kind == "manual" and not manual and not (current and current.recurrence_kind == "manual"):
        errors.append("Для повтора вручную добавьте хотя бы одну дату")
    return {
        "fields": {
            "recurrence_kind": kind,
            "recurrence_days": ",".join(days) if kind == "weekly" else None,
            "recurrence_until": until if kind == "weekly" else None,
            "duration_minutes": duration if kind != "none" else None,
            "recurrence_times": json.dumps(times, ensure_ascii=False) if kind == "weekly" and times else None,
        },
        "manual_dates": sorted(manual),
    }


async def _apply_recurrence(session: AsyncSession, ev: Event, rec: dict | None) -> None:
    """After the event row is saved: materialise/regenerate occurrences."""
    if rec is None:
        return
    from .services.recurrence import regenerate_future, set_manual_dates
    if ev.recurrence_kind == "manual":
        # The edit form does not round-trip already created dates (they live in
        # the occurrences table, removable one by one). An empty manual_dates
        # input therefore means "dates unchanged", NOT "delete everything" —
        # passing it to set_manual_dates would wipe the whole future series,
        # which is exactly how the longevity events vanished from the afisha.
        if rec["manual_dates"]:
            await set_manual_dates(session, ev, rec["manual_dates"], keep_existing=True)
    else:
        await regenerate_future(session, ev)


def _recurrence_echo(form) -> dict:
    """Repeated fields back into the template after a 422."""
    if "recurrence_kind" not in form:
        return {}
    times = {}
    for code in WEEKDAY_CODES:
        v = (form.get(f"rtime_{code}") or "").strip()
        if v:
            times[code] = v
    return {"recurrence_days": _form_multi(form, "recurrence_days"),
            "manual_dates": [v for v in _form_multi(form, "manual_dates") if v.strip()],
            "recurrence_times": times}


def _form_to_fields(
    form: dict, current_status: str | None = None, current: Event | None = None,
) -> tuple[dict, list[str]]:
    """Validate raw form dict -> (model field values, errors).

    `status` is returned as a plain string; is_active is derived from it
    (visible statuses -> True) so the legacy flag never disagrees."""
    errors: list[str] = []
    status = _parse_status(form, current_status, errors)
    if current_status and not can_transition(current_status, status):
        errors.append(
            f"Нельзя перевести событие из «{STATUS_LABELS[current_status]}» в «{STATUS_LABELS[status]}»"
        )
        status = current_status
    title = (form.get("title") or "").strip()
    if not title:
        errors.append("Название обязательно")

    try:
        starts_at = _parse_dt_local(form.get("starts_at"))
    except ValueError:
        starts_at = None
        errors.append("Некорректная дата начала")
    if starts_at is None and "Некорректная дата начала" not in errors:
        errors.append("Дата начала обязательна")

    try:
        ends_at = _parse_dt_local(form.get("ends_at"))
    except ValueError:
        ends_at = None
        errors.append("Некорректная дата окончания")
    if starts_at and ends_at and ends_at < starts_at:
        errors.append("Дата окончания раньше даты начала — конец проигнорирован")
        ends_at = None

    age_from = (form.get("age_from") or "").strip()
    age_to = (form.get("age_to") or "").strip()
    age = None
    if age_from or age_to:
        try:
            lo = int(age_from) if age_from else None
            hi = int(age_to) if age_to else None
            if (lo is not None and lo < 0) or (hi is not None and hi < 0):
                raise ValueError
            if lo is not None and hi is not None:
                if lo > hi:
                    lo, hi = hi, lo
                age = f"{lo}-{hi}"
            else:
                age = str(lo if lo is not None else hi)
        except ValueError:
            errors.append("Возраст «от/до» должен быть неотрицательным числом")

    contact = (form.get("contact") or "").strip() or None
    if contact and not _PHONE_RE.match(contact):
        # phones may carry labels ('8 987 928-94-25 Екатерина') — allow digits
        # plus letters, but reject pure garbage without a single digit
        if not re.search(r"\d{5,}", re.sub(r"[\s()\-]", "", contact)):
            errors.append("Контакт: укажите телефон, например +7 495 000-00-00")

    price = (form.get("price") or "").strip() or None

    fields = {
        "title": title,
        "description": (form.get("description") or "").strip() or None,
        "category": normalize_category(form.get("category")),
        "location": (form.get("location") or "").strip() or None,
        "district": _normalize_district(form.get("district")),
        "audience": (form.get("audience") or "").strip() or None,
        "organizer": (form.get("organizer") or "").strip() or None,
        "contact": contact,
        "url": _validate_url(form.get("url"), "Ссылка на событие", errors),
        "registration": _validate_url(form.get("registration"), "Регистрация (ссылка)", errors),
        "participation": (form.get("participation") or "").strip() or None,
        "price": price,
        "starts_at": starts_at,
        "ends_at": ends_at,
        "age": age,
        "is_free": form.get("is_free") == "on",
        "status": status,
        "is_active": is_visible_status(status),
        **_parse_classification(form, current, errors),
    }
    return fields, errors


async def _list_categories_all(session: AsyncSession) -> list[str]:
    stmt = (
        select(Event.category)
        .where(Event.category.is_not(None))
        .distinct()
        .order_by(Event.category)
    )
    return [c for c in (await session.execute(stmt)).scalars() if c]


# ---------------- auth ----------------

@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    if not admin_configured():
        raise HTTPException(status_code=503, detail="admin is not configured")
    if request.session.get("admin"):
        return RedirectResponse("/admin", status_code=303)
    return templates.TemplateResponse(request, "login.html", _ctx(request))


@router.post("/login")
async def login_submit(
    request: Request,
    username: str = Form(default=""),
    password: str = Form(default=""),
):
    if not admin_configured():
        raise HTTPException(status_code=503, detail="admin is not configured")
    if secrets.compare_digest(username, settings.admin_username) and secrets.compare_digest(
        password, settings.admin_password
    ):
        request.session["admin"] = True
        request.session["admin_username"] = username
        return RedirectResponse("/admin", status_code=303)
    _flash(request, "Неверный логин или пароль", "error")
    return RedirectResponse("/admin/login", status_code=303)


@router.post("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/admin/login", status_code=303)


# ---------------- events list ----------------

@router.get("", response_class=HTMLResponse)
async def events_index(
    request: Request,
    q: str = "",
    category: str = "",
    view: str = "",
    page: int = 1,
    session: AsyncSession = Depends(get_session),
):
    _require_admin(request)
    page = max(1, page)
    stmt = select(Event).order_by(Event.starts_at.desc())
    if category:
        stmt = stmt.where(Event.category == category)
    rows_all = list((await session.execute(stmt)).scalars())
    trashed = [e for e in rows_all if e.deleted_at is not None]
    rows = [e for e in rows_all if e.deleted_at is None]
    if view == "trash":
        rows = trashed
    now = datetime.now(timezone.utc)

    def _is_upcoming(e: Event) -> bool:
        if not e.starts_at:
            return False
        dt = e.starts_at if e.starts_at.tzinfo else e.starts_at.replace(tzinfo=timezone.utc)
        return dt >= now

    stats = {
        "all": len(rows),
        "active": sum(1 for e in rows if is_event_visible(e)),
        "hidden": sum(1 for e in rows if not is_event_visible(e)),
        "upcoming": sum(1 for e in rows if _is_upcoming(e)),
        "past": sum(1 for e in rows if e.starts_at and not _is_upcoming(e)),
        "trash": len(trashed),
    }
    if view == "active":
        rows = [e for e in rows if is_event_visible(e)]
    elif view == "hidden":
        rows = [e for e in rows if not is_event_visible(e)]
    elif view == "upcoming":
        rows = [e for e in rows if _is_upcoming(e)]
    elif view == "past":
        rows = [e for e in rows if e.starts_at and not _is_upcoming(e)]
    if q:
        needle = q.strip().lower()
        rows = [e for e in rows if needle in (e.title or "").lower()]
    total = len(rows)
    events = rows[(page - 1) * PAGE_SIZE: page * PAGE_SIZE]
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    categories = await _list_categories_all(session)
    return templates.TemplateResponse(request, "events_list.html", _ctx(
        request, events=events, q=q, category=category, categories=categories,
        view=view, page=page, pages=pages, total=total, fmt_msk=fmt_msk, stats=stats,
    ))


# ---------------- create / edit ----------------

async def _sport_suggestions(session: AsyncSession) -> list[str]:
    """Sport dictionary for the datalist: canonical base list merged with
    whatever categories already exist in the DB (incl. imported ones)."""
    existing = await _list_categories_all(session)
    merged = {s.lower(): s for s in BASE_SPORT_SUGGESTIONS}
    for c in existing:
        merged.setdefault(c.lower(), c)
    return sorted(merged.values())


@router.get("/events/new", response_class=HTMLResponse)
async def event_new(request: Request, session: AsyncSession = Depends(get_session)):
    _require_admin(request)
    return templates.TemplateResponse(request, "event_form.html", _ctx(
        request, event=None, data=_event_form_data(None), errors=[], preview=None,
        sports=await _sport_suggestions(session),
    ))


@router.post("/events/new")
async def event_create(request: Request, session: AsyncSession = Depends(get_session)):
    _require_admin(request)
    raw_form = await request.form()
    form = dict(raw_form)
    fields, errors = _form_to_fields(raw_form)
    rec = _parse_recurrence(raw_form, None, errors)
    data = _event_form_data(None) | {k: v for k, v in form.items()} | _recurrence_echo(raw_form)
    data["is_free"] = form.get("is_free") == "on"
    data["status"] = fields["status"]
    data["is_active"] = fields["is_active"]
    # checkboxes echo: rebuild the csv so the error page re-checks every pick
    if "event_type" in form:
        data["block"] = ",".join(b for b in _form_multi(raw_form, "block") if b.strip())
    if errors:
        return templates.TemplateResponse(request, "event_form.html", _ctx(
            request, event=None, data=data, errors=errors, preview=None,
            sports=await _sport_suggestions(session),
        ), status_code=422)
    status = fields.pop("status")
    if rec is not None:
        fields.update(rec["fields"])
    ev = Event(source="admin", external_id=uuid.uuid4().hex, **fields)
    apply_status(ev, status)
    session.add(ev)
    await session.commit()
    await session.refresh(ev)
    await _apply_recurrence(session, ev, rec)
    n = await _notify_new_if_visible(session, ev)
    _flash(request, "Событие создано" + (f", оповещения подписчикам: {n}" if n else ""))
    return RedirectResponse(f"/admin/events/{ev.id}/edit", status_code=303)


async def _get_event_or_404(session: AsyncSession, event_id: str) -> Event:
    try:
        uid = uuid.UUID(event_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="event not found")
    ev = (await session.execute(select(Event).where(Event.id == uid))).scalar_one_or_none()
    if ev is None:
        raise HTTPException(status_code=404, detail="event not found")
    return ev


@router.get("/events/{event_id}/edit", response_class=HTMLResponse)
async def event_edit(request: Request, event_id: str, session: AsyncSession = Depends(get_session)):
    _require_admin(request)
    ev = await _get_event_or_404(session, event_id)
    preview = event_card(ev)[0]
    watchers = await _event_watchers(session, ev)
    return templates.TemplateResponse(request, "event_form.html", _ctx(
        request, event=ev, data=_event_form_data(ev), errors=[], preview=preview,
        preview_buttons=_preview_buttons(ev),
        sports=await _sport_suggestions(session),
        watchers=watchers, watcher_label=_user_label,
        occurrences=await _occurrence_rows(session, ev),
    ))


@router.post("/events/{event_id}/edit")
async def event_update(request: Request, event_id: str, session: AsyncSession = Depends(get_session)):
    _require_admin(request)
    ev = await _get_event_or_404(session, event_id)
    raw_form = await request.form()
    form = dict(raw_form)
    old_status = status_value(ev)
    fields, errors = _form_to_fields(raw_form, current_status=old_status, current=ev)
    rec = _parse_recurrence(raw_form, ev, errors)
    if errors:
        data = _event_form_data(ev) | {k: v for k, v in form.items()} | _recurrence_echo(raw_form)
        data["is_free"] = form.get("is_free") == "on"
        data["status"] = fields["status"]
        data["is_active"] = fields["is_active"]
        if "event_type" in form:
            data["block"] = ",".join(b for b in _form_multi(raw_form, "block") if b.strip())
        return templates.TemplateResponse(request, "event_form.html", _ctx(
            request, event=ev, data=data, errors=errors, preview=event_card(ev)[0],
            preview_buttons=_preview_buttons(ev),
            sports=await _sport_suggestions(session),
            occurrences=await _occurrence_rows(session, ev),
        ), status_code=422)
    was_visible = is_event_visible(ev)
    new_status = fields.pop("status")
    if rec is not None:
        fields.update(rec["fields"])
    for k, v in fields.items():
        setattr(ev, k, v)
    apply_status(ev, new_status)
    ev.updated_at = datetime.now(timezone.utc)
    await session.commit()
    await _apply_recurrence(session, ev, rec)
    if new_status in (EventStatus.draft.value, EventStatus.cancelled.value):
        # cancelled / unpublished events must not ping trackers anymore; the
        # cancel broadcast itself stays a separate explicit button
        from .services.reminders import cancel_event_reminders
        await cancel_event_reminders(session, ev.id)
    n = 0
    if not was_visible:
        n = await _notify_new_if_visible(session, ev)
    _flash(request, "Событие сохранено" + (f", оповещения подписчикам: {n}" if n else ""))
    return RedirectResponse(f"/admin/events/{ev.id}/edit", status_code=303)


@router.post("/events/{event_id}/toggle")
async def event_toggle(request: Request, event_id: str, session: AsyncSession = Depends(get_session)):
    _require_admin(request)
    ev = await _get_event_or_404(session, event_id)
    current = status_value(ev)
    flip = {EventStatus.draft.value: EventStatus.announced.value,
            EventStatus.announced.value: EventStatus.draft.value}
    if current in flip:
        apply_status(ev, flip[current])
        ev.updated_at = datetime.now(timezone.utc)
        await session.commit()
        if ev.status == EventStatus.draft:
            from .services.reminders import cancel_event_reminders
            await cancel_event_reminders(session, ev.id)
            _flash(request, "Событие в черновиках, из бота скрыто")
        else:
            n = await _notify_new_if_visible(session, ev)
            _flash(request, "Событие опубликовано" + (f", оповещения подписчикам: {n}" if n else ""))
    else:
        _flash(request, f"Статус «{STATUS_LABELS[current]}» меняется в карточке события", "warn")
    # Redirect back to the same row anchor so the browser restores scroll
    # position instead of jumping to the top of the list.
    referer = request.headers.get("referer") or "/admin"
    base = referer.split("#", 1)[0]
    return RedirectResponse(f"{base}#ev-{ev.id}", status_code=303)


@router.post("/events/{event_id}/delete")
async def event_delete(request: Request, event_id: str, session: AsyncSession = Depends(get_session)):
    """Soft delete: move to trash (deleted_at). Bot queries exclude trashed
    rows immediately; the worker hard-deletes after TRASH_DAYS. Restorable
    from the trash view until then."""
    _require_admin(request)
    ev = await _get_event_or_404(session, event_id)
    if ev.deleted_at is not None:
        _flash(request, "Событие уже в корзине", "warn")
        return RedirectResponse("/admin?view=trash", status_code=303)
    ev.deleted_at = datetime.now(timezone.utc)
    ev.is_active = False
    ev.updated_at = datetime.now(timezone.utc)
    await session.commit()
    _flash(request, "Событие в корзине. Через 14 дней будет удалено насовсем; до этого его можно восстановить")
    return RedirectResponse("/admin", status_code=303)


@router.post("/events/{event_id}/restore-trash")
async def event_restore_trash(request: Request, event_id: str, session: AsyncSession = Depends(get_session)):
    _require_admin(request)
    ev = await _get_event_or_404(session, event_id)
    ev.deleted_at = None
    if is_visible_status(status_value(ev)):
        apply_status(ev, EventStatus.draft)  # restored rows come back hidden
    ev.updated_at = datetime.now(timezone.utc)
    await session.commit()
    _flash(request, "Событие восстановлено из корзины. Оно скрыто — опубликуй кнопкой, если нужно")
    return RedirectResponse("/admin?view=trash", status_code=303)


# ---------------- import ----------------
#
# Google Sheets import is retired: the customer enters everything in the admin
# UI. The endpoints stay as dead ends returning 404 so old bookmarks don't
# expose a dead control panel; the importer module itself is untouched.

@router.get("/import", response_class=HTMLResponse)
async def import_page(request: Request, session: AsyncSession = Depends(get_session)):
    _require_admin(request)
    raise HTTPException(status_code=404)


@router.post("/import/toggle")
async def import_toggle(request: Request, session: AsyncSession = Depends(get_session)):
    _require_admin(request)
    raise HTTPException(status_code=404)




# ---------------- change / cancel notifications ----------------
#
# These routes ONLY send messages. They never mutate the event itself:
# publication/cancellation is the status select; deletion is the trash flow.

def _when_msk(ev: Event) -> str:
    dt = ev.starts_at
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(MSK).strftime("%d.%m.%Y в %H:%M")


async def _notify(session: AsyncSession, ev: Event, kind: str, text: str) -> tuple[int, int]:
    from .bot import MaxApiClient
    from .services.broadcast import deliver, event_audience

    users = await event_audience(session, ev, kind=kind)
    if not users:
        return 0, 0
    return await deliver(session, MaxApiClient(), users, ev, kind, text)


async def _notify_new_if_visible(session: AsyncSession, ev: Event) -> int:
    """Subscriber heads-up for a freshly visible event. Dedupe in the log
    means re-saving the form or repeated toggles never spam: the first send
    is the only one."""
    if not is_event_visible(ev):
        return 0
    from .bot import MaxApiClient
    from .services.broadcast import notify_new_events

    client = MaxApiClient()
    if not client.token:
        return 0
    stats = await notify_new_events(session, client, [ev.id])
    return stats["sent"]


@router.post("/events/{event_id}/notify-cancel")
async def event_notify_cancel(request: Request, event_id: str, session: AsyncSession = Depends(get_session)):
    """Broadcast 'event cancelled' to watchers/subscribers. Does NOT mark the
    event cancelled — that is the status select, saved explicitly by the admin."""
    _require_admin(request)
    from .services.broadcast import cancellation_text

    ev = await _get_event_or_404(session, event_id)
    sent, failed = await _notify(session, ev, "cancel", cancellation_text(ev, _when_msk(ev)))
    if not sent and not failed:
        _flash(request, "Некому слать: на событие никто не подписан", "warn")
    else:
        msg = f"Рассылка об отмене: {sent} отправлено" + (f", {failed} не дошло" if failed else "")
        _flash(request, msg + ". Само событие не менялось — поставь статус «Отменено», если его нужно убрать из афиши")
    return RedirectResponse(f"/admin/events/{ev.id}/edit", status_code=303)


@router.post("/events/{event_id}/notify-change")
async def event_notify_change(request: Request, event_id: str, session: AsyncSession = Depends(get_session)):
    """Broadcast 'event changed' to watchers/subscribers (deduped per user)."""
    _require_admin(request)
    from .services.broadcast import change_text

    ev = await _get_event_or_404(session, event_id)
    sent, failed = await _notify(session, ev, "change", change_text(ev, _when_msk(ev)))
    if not sent and not failed:
        _flash(request, "Некому слать: на событие никто не подписан", "warn")
    else:
        _flash(request, f"Рассылка об изменении: {sent} отправлено" + (f", {failed} не дошло" if failed else ""))
    return RedirectResponse(f"/admin/events/{ev.id}/edit", status_code=303)


# ---------------- occurrences of recurring events ----------------
#
# Per-date actions change only the date (and its reminders). Telling people
# is a separate explicit «Разослать уведомление» click, deduped per
# (event, user, kind, occurrence).

OCC_LIST_LIMIT = 40


async def _occurrence_rows(session: AsyncSession, ev: Event) -> list[EventOccurrence]:
    """Upcoming dates (plus today's past ones) for the edit page table."""
    if (ev.recurrence_kind or "none") == "none":
        return []
    since = datetime.now(timezone.utc) - timedelta(hours=12)
    return list((await session.execute(
        select(EventOccurrence).where(EventOccurrence.event_id == ev.id, EventOccurrence.starts_at >= since)
        .order_by(EventOccurrence.starts_at).limit(OCC_LIST_LIMIT)
    )).scalars())


async def _get_occurrence_or_404(session: AsyncSession, ev: Event, occ_id: str) -> EventOccurrence:
    try:
        uid = uuid.UUID(occ_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="occurrence not found")
    occ = (await session.execute(
        select(EventOccurrence).where(EventOccurrence.id == uid, EventOccurrence.event_id == ev.id)
    )).scalar_one_or_none()
    if occ is None:
        raise HTTPException(status_code=404, detail="occurrence not found")
    return occ


def _occ_redirect(ev: Event, occ: EventOccurrence) -> RedirectResponse:
    return RedirectResponse(f"/admin/events/{ev.id}/edit#occ-{occ.id}", status_code=303)


def _occ_notice_kind(occ: EventOccurrence) -> str | None:
    """Dedup kind for the date's current state. A move is keyed by the new
    time, so moving again is news again; the cancel is sent once."""
    if occ.status == OccurrenceStatus.cancelled:
        return "occ_cancel"
    if occ.status == OccurrenceStatus.moved:
        start = occ.starts_at if occ.starts_at.tzinfo else occ.starts_at.replace(tzinfo=timezone.utc)
        return "mv" + start.astimezone(timezone.utc).strftime("%y%m%d%H%M")
    return None


@router.post("/events/{event_id}/occurrences/{occ_id}/cancel")
async def occurrence_cancel(request: Request, event_id: str, occ_id: str, session: AsyncSession = Depends(get_session)):
    _require_admin(request)
    from .services.recurrence import cancel_occurrence, sync_event_start

    ev = await _get_event_or_404(session, event_id)
    occ = await _get_occurrence_or_404(session, ev, occ_id)
    form = await request.form()
    n = await cancel_occurrence(session, occ, str(form.get("note") or "")[:500])
    await sync_event_start(session, ev)
    _flash(request, f"Дата {fmt_msk(occ.starts_at)} отменена" + (f", напоминаний снято: {n}" if n else "")
           + ". Чтобы сообщить людям, нажмите «Разослать уведомление»")
    return _occ_redirect(ev, occ)


@router.post("/events/{event_id}/occurrences/{occ_id}/move")
async def occurrence_move(request: Request, event_id: str, occ_id: str, session: AsyncSession = Depends(get_session)):
    _require_admin(request)
    from .services.recurrence import OccurrenceError, move_occurrence, sync_event_start

    ev = await _get_event_or_404(session, event_id)
    occ = await _get_occurrence_or_404(session, ev, occ_id)
    form = await request.form()
    try:
        new_start = _parse_dt_local(str(form.get("starts_at") or ""))
    except ValueError:
        new_start = None
    if new_start is None:
        _flash(request, "Укажите новую дату и время переноса", "error")
        return _occ_redirect(ev, occ)
    try:
        await move_occurrence(session, occ, new_start, str(form.get("note") or "")[:500])
    except OccurrenceError as exc:
        _flash(request, f"Перенос не выполнен: {exc}", "error")
        return _occ_redirect(ev, occ)
    await sync_event_start(session, ev)
    _flash(request, f"Дата перенесена на {fmt_msk(occ.starts_at)}. Напоминания сдвинуты на новое время."
           " Чтобы сообщить людям, нажмите «Разослать уведомление»")
    return _occ_redirect(ev, occ)


@router.post("/events/{event_id}/occurrences/{occ_id}/restore")
async def occurrence_restore(request: Request, event_id: str, occ_id: str, session: AsyncSession = Depends(get_session)):
    _require_admin(request)
    from .services.recurrence import restore_occurrence, sync_event_start

    ev = await _get_event_or_404(session, event_id)
    occ = await _get_occurrence_or_404(session, ev, occ_id)
    await restore_occurrence(session, occ)
    await sync_event_start(session, ev)
    _flash(request, f"Дата {fmt_msk(occ.starts_at)} восстановлена")
    return _occ_redirect(ev, occ)


@router.post("/events/{event_id}/occurrences/{occ_id}/notify")
async def occurrence_notify(request: Request, event_id: str, occ_id: str, session: AsyncSession = Depends(get_session)):
    """Pure broadcast about this date's cancel/move to its audience (reminders
    on the date + series trackers). Deduped; changes nothing else."""
    _require_admin(request)
    from .bot import MaxApiClient
    from .services.broadcast import deliver, event_audience, occurrence_cancel_text, occurrence_move_text

    ev = await _get_event_or_404(session, event_id)
    occ = await _get_occurrence_or_404(session, ev, occ_id)
    kind = _occ_notice_kind(occ)
    if kind is None:
        _flash(request, "Дата идёт по расписанию, сообщать не о чем", "warn")
        return _occ_redirect(ev, occ)
    text = occurrence_cancel_text(ev, occ) if kind == "occ_cancel" else occurrence_move_text(ev, occ)
    users = await event_audience(session, ev, kind=kind, occurrence=occ)
    sent, failed = (await deliver(session, MaxApiClient(), users, ev, kind, text, occurrence=occ)
                    if users else (0, 0))
    if not users:
        _flash(request, "Некому слать: эту дату и серию никто не отслеживает", "warn")
    elif not sent and not failed:
        _flash(request, "Все уже получили это уведомление, повторно не отправляем", "warn")
    else:
        _flash(request, f"Уведомление о дате: {sent} отправлено" + (f", {failed} не дошло" if failed else ""))
    return _occ_redirect(ev, occ)


# ---------------- watchers / users ----------------

async def _event_watchers(session: AsyncSession, ev: Event) -> list[dict]:
    """Users tracking this event (favorite rows) with pending reminder count."""
    from .models import Favorite, Reminder, ReminderStatus, User

    favs = (await session.execute(
        select(Favorite, User).join(User, User.id == Favorite.user_id)
        .where(Favorite.event_id == ev.id, User.max_user_id != settings.max_bot_user_id)
    )).all()
    watchers = []
    for fav, user in favs:
        pending = int((await session.execute(
            select(func.count()).select_from(Reminder).where(
                Reminder.user_id == user.id, Reminder.event_id == ev.id,
                Reminder.status == ReminderStatus.pending,
            )
        )).scalar_one())
        watchers.append({"user": user, "pending": pending})
    return watchers


def _user_label(user) -> str:
    name = " ".join(x for x in [user.first_name, user.username] if x)
    return name or f"id {user.max_user_id}"


@router.get("/analytics", response_class=HTMLResponse)
async def analytics_page(request: Request, days: int = 10, session: AsyncSession = Depends(get_session)):
    _require_admin(request)
    from .services.analytics import read_stats

    days = days if days in (7, 10, 14, 30) else 10
    stats, tot = await read_stats(session, days=days)
    return templates.TemplateResponse(request, "analytics.html", _ctx(
        request, stats=stats, t=tot, days=days,
    ))


@router.get("/users", response_class=HTMLResponse)
async def users_index(request: Request, page: int = 1, q: str = "", session: AsyncSession = Depends(get_session)):
    _require_admin(request)
    from .models import Favorite, Subscription, User

    page = max(1, page)
    q = (q or "").strip()
    base = select(User).where(User.max_user_id != settings.max_bot_user_id)
    count_q = select(func.count()).select_from(User).where(User.max_user_id != settings.max_bot_user_id)
    if q:
        # func.lower on both sides: sqlite's ilike is case-insensitive only
        # for latin, postgres collations vary for cyrillic — folding both
        # sides keeps «анна»→«Анна» working everywhere.
        needle = func.lower(f"%{q}%")
        cond = or_(
            func.lower(cast(User.max_user_id, Text)).like(needle),
            func.lower(func.coalesce(User.username, "")).like(needle),
            func.lower(func.coalesce(User.first_name, "")).like(needle),
        )
        base = base.where(cond)
        count_q = count_q.where(cond)
    total = int((await session.execute(count_q)).scalar_one())
    rows = list((await session.execute(
        base.order_by(User.created_at.desc()).limit(PAGE_SIZE).offset((page - 1) * PAGE_SIZE)
    )).scalars())
    entries = []
    for user in rows:
        subs = list((await session.execute(
            select(Subscription.category).where(Subscription.user_id == user.id, Subscription.is_active.is_(True))
        )).scalars())
        fav_count = int((await session.execute(
            select(func.count()).select_from(Favorite).where(Favorite.user_id == user.id)
        )).scalar_one())
        entries.append({"user": user, "label": _user_label(user), "subs": subs, "fav_count": fav_count})
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    return templates.TemplateResponse(request, "users_list.html", _ctx(
        request, entries=entries, page=page, pages=pages, total=total, q=q,
    ))


@router.get("/users/{user_id}", response_class=HTMLResponse)
async def user_detail(request: Request, user_id: str, session: AsyncSession = Depends(get_session)):
    _require_admin(request)
    from .models import Favorite, Subscription, User

    try:
        uid = uuid.UUID(str(user_id))
    except (ValueError, AttributeError):
        raise HTTPException(status_code=404, detail="user not found")
    user = (await session.execute(select(User).where(User.id == uid))).scalar_one_or_none()
    if user is None:
        raise HTTPException(status_code=404, detail="user not found")
    subs = list((await session.execute(
        select(Subscription).where(Subscription.user_id == user.id, Subscription.is_active.is_(True))
    )).scalars())
    favs = (await session.execute(
        select(Event, Favorite).join(Favorite, Favorite.event_id == Event.id)
        .where(Favorite.user_id == user.id).order_by(Event.starts_at)
    )).all()
    return templates.TemplateResponse(request, "user_detail.html", _ctx(
        request, user=user, label=_user_label(user), subs=subs, tracked=[e for e, _ in favs],
        fmt_msk=fmt_msk,
    ))


# ---------------- info pages (Phase 4) ----------------

def _parse_link_rows(form: dict) -> list[dict]:
    """Fixed link_label_N/link_url_N pairs -> compact JSON list.

    A pair counts as filled only when the URL is non-empty; an orphan label
    without URL is dropped silently (the admin sees the result in the form).
    """
    def _val(key: str) -> str:
        v = form.get(key) or ""
        return v if isinstance(v, str) else ""

    links: list[dict] = []
    for i in (1, 2, 3):
        label = _val(f"link_label_{i}").strip()
        url = _val(f"link_url_{i}").strip()
        if url:
            links.append({"label": label, "url": url})
    return links


@router.get("/pages", response_class=HTMLResponse)
async def pages_index(request: Request, session: AsyncSession = Depends(get_session)):
    _require_admin(request)
    from .models import InfoPage

    pages = list((await session.execute(
        select(InfoPage).order_by(InfoPage.slug)
    )).scalars())
    return templates.TemplateResponse(request, "pages_list.html", _ctx(
        request, pages=pages, fmt_msk=fmt_msk,
    ))


async def _get_page_or_404(session: AsyncSession, page_id: str):
    from .models import InfoPage

    try:
        pid = uuid.UUID(str(page_id))
    except (ValueError, AttributeError):
        raise HTTPException(status_code=404, detail="page not found")
    page = (await session.execute(select(InfoPage).where(InfoPage.id == pid))).scalar_one_or_none()
    if page is None:
        raise HTTPException(status_code=404, detail="page not found")
    return page


async def _page_form_ctx(request: Request, session: AsyncSession, page) -> dict:
    from .services.pages import RED_MACHINE_SLUG, list_page_subscribers, parse_links

    subscribers_count = len(await list_page_subscribers(session, page.slug))
    return _ctx(
        request, page=page, links=parse_links(page),
        trackable_slug=RED_MACHINE_SLUG, subscribers_count=subscribers_count,
    )


@router.get("/pages/{page_id}/edit", response_class=HTMLResponse)
async def page_edit(request: Request, page_id: str, session: AsyncSession = Depends(get_session)):
    _require_admin(request)
    page = await _get_page_or_404(session, page_id)
    return templates.TemplateResponse(request, "page_form.html", await _page_form_ctx(request, session, page))


@router.post("/pages/{page_id}/edit")
async def page_update(request: Request, page_id: str, session: AsyncSession = Depends(get_session)):
    _require_admin(request)
    page = await _get_page_or_404(session, page_id)
    form = dict(await request.form())
    raw_title = form.get("title") or ""
    title = raw_title.strip() if isinstance(raw_title, str) else ""
    if not title:
        _flash(request, "Заголовок не может быть пустым", "error")
        return RedirectResponse(f"/admin/pages/{page.id}/edit", status_code=303)
    page.title = title[:500]
    raw_body = form.get("body") or ""
    page.body = raw_body if isinstance(raw_body, str) else ""
    page.links = json.dumps(_parse_link_rows(form), ensure_ascii=False)
    page.is_active = bool(form.get("is_active"))
    page.updated_at = datetime.now(timezone.utc)
    await session.commit()
    _flash(request, "Страница сохранена")
    return RedirectResponse(f"/admin/pages/{page.id}/edit", status_code=303)


@router.post("/pages/{page_id}/notify")
async def page_notify(request: Request, page_id: str, session: AsyncSession = Depends(get_session)):
    """Manual broadcast of the page update to its subscribers. Pure send:
    editing the page is the save button, this only delivers + audit-logs."""
    _require_admin(request)
    from .bot import MaxApiClient
    from .services.pages import RED_MACHINE_SLUG, notify_page_subscribers

    page = await _get_page_or_404(session, page_id)
    if page.slug != RED_MACHINE_SLUG:
        raise HTTPException(status_code=404, detail="page has no subscription broadcast")
    sent, failed = await notify_page_subscribers(session, MaxApiClient(), page.slug)
    if not sent and not failed:
        _flash(request, "Некому слать: на страницу никто не подписан", "warn")
    else:
        _flash(request, f"Рассылка обновления: {sent} отправлено" + (f", {failed} не дошло" if failed else ""))
    return RedirectResponse(f"/admin/pages/{page.id}/edit", status_code=303)


# ---------------- organizer questions (Phase 6.2) ----------------

@router.get("/questions", response_class=HTMLResponse)
async def questions_index(request: Request, status: str = "", session: AsyncSession = Depends(get_session)):
    _require_admin(request)
    from .models import OrganizerQuestion, User

    status_filter = status if status in ("new", "answered") else ""
    stmt = (
        select(OrganizerQuestion, User)
        .join(User, User.id == OrganizerQuestion.user_id)
    )
    if status_filter:
        stmt = stmt.where(OrganizerQuestion.status == status_filter)
    stmt = stmt.order_by(OrganizerQuestion.created_at.desc()).limit(200)
    rows = (await session.execute(stmt)).all()
    total = int((await session.execute(
        select(func.count()).select_from(OrganizerQuestion)
    )).scalar_one())
    entries = [{"question": q, "user": u, "label": _user_label(u)} for q, u in rows]
    return templates.TemplateResponse(request, "questions_list.html", _ctx(
        request, entries=entries, total=total, status_filter=status_filter, fmt_msk=fmt_msk,
    ))


@router.post("/questions/{question_id}/answered")
async def question_mark_answered(request: Request, question_id: int, session: AsyncSession = Depends(get_session)):
    _require_admin(request)
    from .models import OrganizerQuestion

    q = (await session.execute(
        select(OrganizerQuestion).where(OrganizerQuestion.id == question_id))).scalar_one_or_none()
    if q is None:
        raise HTTPException(status_code=404, detail="question not found")
    q.status = "answered"
    await session.commit()
    _flash(request, "Вопрос отмечен отвеченным")
    return RedirectResponse("/admin/questions", status_code=303)


@router.post("/questions/{question_id}/answer")
async def question_answer(request: Request, question_id: int, session: AsyncSession = Depends(get_session)):
    """Answer in the admin + delivery to the user in MAX.

    The answer is committed BEFORE the send attempt, so a MAX failure can
    never lose the text — the admin sees a warning and can retry/resend in
    MAX by hand."""
    _require_admin(request)
    from .bot import MaxApiClient
    from .bot.ui import notify_keyboard
    from .models import OrganizerQuestion, User
    from .services.feedback import answer_organizer_question

    q = (await session.execute(
        select(OrganizerQuestion).where(OrganizerQuestion.id == question_id))).scalar_one_or_none()
    if q is None:
        raise HTTPException(status_code=404, detail="question not found")
    form = dict(await request.form())
    raw_answer = form.get("answer_text") or ""
    answer = raw_answer.strip() if isinstance(raw_answer, str) else ""
    if not answer:
        _flash(request, "Ответ не может быть пустым", "error")
        return RedirectResponse("/admin/questions", status_code=303)
    user = (await session.execute(select(User).where(User.id == q.user_id))).scalar_one_or_none()
    answered_by = request.session.get("admin_username") or settings.admin_username or None
    await answer_organizer_question(session, q, answer, answered_by)
    delivered = False
    if user is not None:
        try:
            await MaxApiClient().send_message(
                user_id=user.max_user_id,
                text=f"💬 Ответ организаторов на ваш вопрос:\n\n{answer}",
                attachments=notify_keyboard(),
            )
            delivered = True
        except Exception:
            logger.exception("question %s answer delivery to %s failed", q.id, user.max_user_id)
    if delivered:
        _flash(request, "Ответ сохранён и отправлен пользователю в MAX")
    else:
        _flash(request, "Ответ сохранён, но не дошёл до пользователя в MAX — отправьте вручную", "warn")
    return RedirectResponse("/admin/questions", status_code=303)


# ---------------- settings ----------------

@router.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request, session: AsyncSession = Depends(get_session)):
    _require_admin(request)
    from .services.settings import get_reminder_leads, get_setting, ADMIN_NOTIFY_USERS_KEY
    leads = await get_reminder_leads(session)
    notify_users = await get_setting(session, ADMIN_NOTIFY_USERS_KEY, "")
    return templates.TemplateResponse(request, "settings.html", _ctx(
        request, reminder_leads=",".join(str(h) for h in leads), leads_error=None,
        admin_notify_users=notify_users or "",
    ))


@router.post("/settings")
async def settings_save(request: Request, session: AsyncSession = Depends(get_session)):
    _require_admin(request)
    from .services.settings import set_reminder_leads, get_setting, ADMIN_NOTIFY_USERS_KEY

    form = dict(await request.form())
    raw = (form.get("reminder_leads") or "").strip()
    raw_notify = form.get("admin_notify_users") or ""
    raw_notify = raw_notify.strip() if isinstance(raw_notify, str) else ""
    leads, bad = [], []
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            h = int(part)
        except ValueError:
            bad.append(part)
            continue
        if not 0 < h <= 24 * 30:
            bad.append(part)
            continue
        leads.append(h)
    if bad or not leads:
        err = "Интервалы — целые часы через запятую, например 24,2" + (f". Не понял: {', '.join(bad)}" if bad else "")
        return templates.TemplateResponse(request, "settings.html", _ctx(
            request, reminder_leads=raw, leads_error=err, admin_notify_users=raw_notify,
        ), status_code=422)
    await set_reminder_leads(session, leads)
    await set_setting(session, ADMIN_NOTIFY_USERS_KEY, raw_notify[:500])
    _flash(request, "Настройки сохранены. Интервалы применяются к новым подпискам.")
    return RedirectResponse("/admin/settings", status_code=303)


__all__ = ["router", "admin_configured", "IMPORT_ENABLED_KEY", "IMPORT_LAST_KEY"]