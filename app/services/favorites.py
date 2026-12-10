import uuid

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Event, EventStatus, Favorite, User


async def add_favorite(session: AsyncSession, user: User, event_id: uuid.UUID | str) -> bool:
    event_id = uuid.UUID(str(event_id))
    stmt = select(Favorite).where(Favorite.user_id == user.id, Favorite.event_id == event_id)
    if (await session.execute(stmt)).scalar_one_or_none() is not None:
        return False
    session.add(Favorite(user_id=user.id, event_id=event_id))
    await session.commit()
    return True


async def remove_favorite(session: AsyncSession, user: User, event_id: uuid.UUID | str) -> bool:
    event_id = uuid.UUID(str(event_id))
    stmt = delete(Favorite).where(Favorite.user_id == user.id, Favorite.event_id == event_id)
    result = await session.execute(stmt)
    await session.commit()
    return result.rowcount > 0


async def is_favorite(session: AsyncSession, user: User, event_id: uuid.UUID | str) -> bool:
    event_id = uuid.UUID(str(event_id))
    stmt = select(Favorite).where(Favorite.user_id == user.id, Favorite.event_id == event_id)
    return (await session.execute(stmt)).scalar_one_or_none() is not None


async def list_favorites(session: AsyncSession, user: User) -> list[Event]:
    stmt = (
        select(Event)
        .join(Favorite, Favorite.event_id == Event.id)
        .where(Favorite.user_id == user.id, Event.deleted_at.is_(None), Event.status != EventStatus.draft)
        .order_by(Event.starts_at)
    )
    return list((await session.execute(stmt)).scalars())
