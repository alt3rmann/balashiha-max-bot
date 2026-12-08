from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from .config import settings
from .models import Base

engine = create_async_engine(settings.database_url, echo=False)
SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def get_session():
    async with SessionLocal() as session:
        yield session


async def get_session_factory():
    """Factory for sessions used outside request scope (background inbox processing)."""
    return SessionLocal


async def init_db() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # Lightweight migrations for existing deployments (create_all doesn't
        # alter tables). Postgres-only; sqlite dev DBs are recreated in tests.
        if engine.dialect.name == "postgresql":
            from sqlalchemy import text
            await conn.execute(text(
                "ALTER TABLE events ADD COLUMN IF NOT EXISTS is_cancelled BOOLEAN NOT NULL DEFAULT FALSE"
            ))
            await conn.execute(text(
                "ALTER TABLE events ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMPTZ"
            ))
            await conn.execute(text(
                "ALTER TABLE reminders ADD COLUMN IF NOT EXISTS lead_minutes INTEGER NOT NULL DEFAULT 1440"
            ))
            # one reminder per (user,event,interval) instead of per (user,event)
            await conn.execute(text(
                "ALTER TABLE reminders DROP CONSTRAINT IF EXISTS uq_reminder_user_event"
            ))
            await conn.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_reminder_user_event_lead"
                " ON reminders (user_id, event_id, lead_minutes)"
            ))
