"""Pending multi-step user input (Phase 6) — the user_states table.

The bot is otherwise stateless: every tap carries its context in the
callback payload. Two flows genuinely need a server-side pending flag:
«Вопрос организаторам» (the next text message IS the question) and the
optional comment after a feedback rating. States expire on a short TTL so
an abandoned prompt never swallows unrelated messages forever."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import User, UserState

STATE_TTL = timedelta(minutes=10)


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


async def set_user_state(
    session: AsyncSession, user: User, state: str, payload: str | None = None,
    ttl: timedelta = STATE_TTL,
) -> UserState:
    """Upsert the user's pending state (one active state per user)."""
    row = (await session.execute(
        select(UserState).where(UserState.user_id == user.id))).scalar_one_or_none()
    expires = datetime.now(timezone.utc) + ttl
    if row is None:
        row = UserState(user_id=user.id, state=state, payload=payload, expires_at=expires)
        session.add(row)
    else:
        row.state = state
        row.payload = payload
        row.expires_at = expires
    await session.commit()
    return row


async def get_user_state(session: AsyncSession, user: User, state: str | None = None) -> UserState | None:
    """The pending state, or None when absent/mismatched/expired.
    An expired row is cleared as a side effect so it never sticks."""
    row = (await session.execute(
        select(UserState).where(UserState.user_id == user.id))).scalar_one_or_none()
    if row is None:
        return None
    if _aware(row.expires_at) <= datetime.now(timezone.utc):
        await clear_user_state(session, user)
        return None
    if state is not None and row.state != state:
        return None
    return row


async def clear_user_state(session: AsyncSession, user: User) -> None:
    await session.execute(delete(UserState).where(UserState.user_id == user.id))
    await session.commit()
