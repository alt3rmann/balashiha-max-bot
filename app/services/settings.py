"""Runtime key-value settings (import_enabled flag, last import stats)."""
import json

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Setting

IMPORT_ENABLED_KEY = "import_enabled"
IMPORT_LAST_KEY = "import_last"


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
    """Auto-import is on unless explicitly disabled in the settings table."""
    return (await get_setting(session, IMPORT_ENABLED_KEY, "1")) != "0"


async def get_import_last(session: AsyncSession) -> dict | None:
    raw = await get_setting(session, IMPORT_LAST_KEY)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None
