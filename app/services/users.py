from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import User


async def get_or_create_user(
    session: AsyncSession,
    max_user_id: int,
    username: str | None = None,
    first_name: str | None = None,
) -> User:
    stmt = select(User).where(User.max_user_id == max_user_id)
    user = (await session.execute(stmt)).scalar_one_or_none()
    if user is None:
        user = User(max_user_id=max_user_id, username=username, first_name=first_name)
        session.add(user)
        await session.commit()
        await session.refresh(user)
    else:
        changed = False
        if username and user.username != username:
            user.username = username
            changed = True
        if first_name and user.first_name != first_name:
            user.first_name = first_name
            changed = True
        if changed:
            await session.commit()
    return user
