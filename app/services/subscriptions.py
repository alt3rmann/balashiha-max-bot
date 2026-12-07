from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Subscription, User


async def add_subscription(session: AsyncSession, user: User, category: str | None = None) -> Subscription:
    stmt = select(Subscription).where(
        Subscription.user_id == user.id,
        Subscription.category == category,
        Subscription.is_active.is_(True),
    )
    sub = (await session.execute(stmt)).scalar_one_or_none()
    if sub is None:
        sub = Subscription(user_id=user.id, category=category)
        session.add(sub)
        await session.commit()
        await session.refresh(sub)
    return sub


async def list_subscriptions(session: AsyncSession, user: User) -> list[Subscription]:
    stmt = select(Subscription).where(Subscription.user_id == user.id, Subscription.is_active.is_(True))
    return list((await session.execute(stmt)).scalars())


async def remove_subscription(session: AsyncSession, user: User, subscription_id: int) -> bool:
    stmt = delete(Subscription).where(Subscription.id == subscription_id, Subscription.user_id == user.id)
    result = await session.execute(stmt)
    await session.commit()
    return bool(result.rowcount)


async def remove_subscription_category(session: AsyncSession, user: User, category: str | None) -> bool:
    """Deactivate a category/all-events subscription."""
    stmt = delete(Subscription).where(
        Subscription.user_id == user.id,
        Subscription.category == category,
    )
    result = await session.execute(stmt)
    await session.commit()
    return bool(result.rowcount)

