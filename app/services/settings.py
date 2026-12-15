"""Runtime key-value settings (import_enabled flag, last import stats)."""
import json

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Setting

IMPORT_ENABLED_KEY = "import_enabled"
IMPORT_LAST_KEY = "import_last"
# Comma-separated hours before event start when reminders fire, e.g. "24,2".
REMINDER_LEADS_KEY = "reminder_leads"
# Comma-separated max_user_id's that get a MAX ping when a new
# «вопрос организаторам» arrives. Empty string = nobody.
ADMIN_NOTIFY_USERS_KEY = "admin_notify_users"
# ТЗ «за день / за 2 часа». A prod row in the settings table overrides this —
# update it through /admin/settings after deploy.
DEFAULT_REMINDER_LEADS = [24, 2]  # hours


async def get_reminder_leads(session: AsyncSession) -> list[int]:
    """Reminder lead times in hours, admin-configurable. Falls back to 24,2."""
    raw = await get_setting(session, REMINDER_LEADS_KEY)
    if not raw:
        return list(DEFAULT_REMINDER_LEADS)
    leads: list[int] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            h = int(part)
        except ValueError:
            continue
        if 0 < h <= 24 * 30:
            leads.append(h)
    return sorted(set(leads), reverse=True) or list(DEFAULT_REMINDER_LEADS)


async def set_reminder_leads(session: AsyncSession, leads: list[int]) -> None:
    await set_setting(session, REMINDER_LEADS_KEY, ",".join(str(h) for h in sorted(set(leads), reverse=True)))


def parse_admin_notify_users(raw: str | None) -> list[int]:
    """'123, 456;789' -> [123, 456, 789]. Non-numeric junk is dropped —
    typos in settings must never crash the question flow."""
    ids: list[int] = []
    for part in (raw or "").replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            ids.append(int(part))
        except ValueError:
            continue
    return list(dict.fromkeys(ids))


async def get_admin_notify_users(session: AsyncSession) -> list[int]:
    raw = await get_setting(session, ADMIN_NOTIFY_USERS_KEY, "")
    return parse_admin_notify_users(raw)


def lead_label(minutes: int) -> str:
    """'за сутки' / 'за 12 часов' for reminder texts."""
    if minutes % 1440 == 0:
        days = minutes // 1440
        if days == 1:
            return "за сутки"
        return f"за {days} дн."
    hours = minutes // 60
    if hours and minutes % 60 == 0:
        return f"за {hours} ч."
    return f"за {minutes} мин"


async def get_setting(session: AsyncSession, key: str, default: str | None = None) -> str | None:
    row = (await session.execute(select(Setting).where(Setting.key == key))).scalar_one_or_none()
    return row.value if row is not None else default


async def set_setting(session: AsyncSession, key: str, value: str | None) -> None:
    row = (await session.execute(select(Setting).where(Setting.key == key))).scalar_one_or_none()
    if row is None:
        session.add(Setting(key=key, value=value))
    else:
        row.value = value
    await session.commit()


async def is_import_enabled(session: AsyncSession) -> bool:
    """Google Sheets import is disabled entirely (the customer moved data entry
    into the admin UI). Off unless someone explicitly writes '1' into the
    settings table; the admin toggle/page are gone, so this is effectively
    always False."""
    return (await get_setting(session, IMPORT_ENABLED_KEY, "0")) == "1"


async def get_import_last(session: AsyncSession) -> dict | None:
    raw = await get_setting(session, IMPORT_LAST_KEY)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None
