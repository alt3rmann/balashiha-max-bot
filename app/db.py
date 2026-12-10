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


async def _has_column(conn, table: str, column: str) -> bool:
    from sqlalchemy import inspect

    def _check(sync_conn) -> bool:
        return any(c["name"] == column for c in inspect(sync_conn).get_columns(table))

    return await conn.run_sync(_check)


async def _migrate_event_status(conn) -> None:
    """Add events.status and backfill it from the legacy flags.

    Idempotent on both dialects: the column is added only when missing
    (SQLite has no ADD COLUMN IF NOT EXISTS), the backfill only touches
    rows WHERE status IS NULL, the index uses IF NOT EXISTS.
    """
    from sqlalchemy import text

    pg = conn.dialect.name == "postgresql"
    if not await _has_column(conn, "events", "status"):
        # no DEFAULT here: existing rows must stay NULL for the backfill
        await conn.execute(text("ALTER TABLE events ADD COLUMN status VARCHAR(20)"))
    true = "TRUE" if pg else "1"
    has_cancelled = await _has_column(conn, "events", "is_cancelled")
    if has_cancelled:
        await conn.execute(text(
            f"UPDATE events SET status='cancelled' WHERE status IS NULL AND is_cancelled = {true}"
        ))
    await conn.execute(text(
        f"UPDATE events SET status='announced' WHERE status IS NULL AND is_active = {true}"
    ))
    await conn.execute(text("UPDATE events SET status='draft' WHERE status IS NULL"))
    if pg:
        await conn.execute(text("ALTER TABLE events ALTER COLUMN status SET DEFAULT 'announced'"))
    await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_events_status ON events (status)"))


async def _migrate_event_type(conn) -> None:
    """Add events.event_type / block / format (Phase 2).

    Rows that existed before the column get event_type='mass', block=NULL:
    most legacy events are народные, the admin reclassifies competitions by
    hand. New rows default to 'competition' (ORM default + PG DEFAULT set
    after the backfill). Idempotent: columns added only when missing, the
    backfill only touches NULLs, indexes use IF NOT EXISTS.
    """
    from sqlalchemy import text

    pg = conn.dialect.name == "postgresql"
    if not await _has_column(conn, "events", "event_type"):
        # no DEFAULT here: existing rows must stay NULL for the backfill
        await conn.execute(text("ALTER TABLE events ADD COLUMN event_type VARCHAR(20)"))
    if not await _has_column(conn, "events", "block"):
        await conn.execute(text("ALTER TABLE events ADD COLUMN block VARCHAR(20)"))
    if not await _has_column(conn, "events", "format"):
        await conn.execute(text("ALTER TABLE events ADD COLUMN format VARCHAR(100)"))
    await conn.execute(text("UPDATE events SET event_type='mass' WHERE event_type IS NULL"))
    if pg:
        await conn.execute(text("ALTER TABLE events ALTER COLUMN event_type SET DEFAULT 'competition'"))
    await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_events_event_type ON events (event_type)"))
    await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_events_block ON events (block)"))


async def init_db(bind=None) -> None:
    bind = bind or engine
    async with bind.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # Lightweight migrations for existing deployments (create_all doesn't
        # alter tables).
        if conn.dialect.name == "postgresql":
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
        await _migrate_event_status(conn)
        await _migrate_event_type(conn)
