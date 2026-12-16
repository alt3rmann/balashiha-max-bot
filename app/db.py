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
        # multi-block (Анна 2026-12): block may hold a csv composite, widen the
        # column. SQLite does not enforce varchar length — no action needed.
        await conn.execute(text("ALTER TABLE events ALTER COLUMN block TYPE VARCHAR(80)"))
        await conn.execute(text("ALTER TABLE events ALTER COLUMN event_type SET DEFAULT 'competition'"))
    await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_events_event_type ON events (event_type)"))
    await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_events_block ON events (block)"))


async def _migrate_recurrence(conn) -> None:
    """Phase 3: recurrence columns on events, occurrence_id on reminders and
    notification_log, dedup keys extended with occurrence_id.

    event_occurrences itself comes from create_all. The old unique keys
    (user,event,lead) / (event,user,kind) would block a second date of the
    same series, so they are dropped (constraint or index, whichever the
    deployment has) and replaced by the pair of indexes declared on the
    models: partial unique for occurrence_id IS NULL + full unique with
    occurrence_id. SQLite cannot drop a table-level constraint without a
    rebuild; prod is Postgres, SQLite only needs the new columns/indexes.
    Idempotent: columns added only when missing, IF [NOT] EXISTS elsewhere.
    """
    from sqlalchemy import text

    pg = conn.dialect.name == "postgresql"
    ts = "TIMESTAMPTZ" if pg else "DATETIME"
    uuid_t = "UUID" if pg else "VARCHAR(36)"
    if not await _has_column(conn, "events", "recurrence_kind"):
        await conn.execute(text(
            "ALTER TABLE events ADD COLUMN recurrence_kind VARCHAR(20) NOT NULL DEFAULT 'none'"
        ))
    if not await _has_column(conn, "events", "recurrence_days"):
        await conn.execute(text("ALTER TABLE events ADD COLUMN recurrence_days VARCHAR(50)"))
    if not await _has_column(conn, "events", "recurrence_until"):
        await conn.execute(text(f"ALTER TABLE events ADD COLUMN recurrence_until {ts}"))
    if not await _has_column(conn, "events", "duration_minutes"):
        await conn.execute(text("ALTER TABLE events ADD COLUMN duration_minutes INTEGER"))
    if not await _has_column(conn, "events", "recurrence_times"):
        await conn.execute(text("ALTER TABLE events ADD COLUMN recurrence_times TEXT"))
    fk = " REFERENCES event_occurrences(id) ON DELETE CASCADE"
    for table in ("reminders", "notification_log"):
        if not await _has_column(conn, table, "occurrence_id"):
            await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN occurrence_id {uuid_t}{fk}"))
    if pg:
        await conn.execute(text("ALTER TABLE reminders DROP CONSTRAINT IF EXISTS uq_reminder_user_event_lead"))
        await conn.execute(text("DROP INDEX IF EXISTS uq_reminder_user_event_lead"))
        await conn.execute(text("ALTER TABLE notification_log DROP CONSTRAINT IF EXISTS uq_notify_event_user_kind"))
        await conn.execute(text("DROP INDEX IF EXISTS uq_notify_event_user_kind"))
    await conn.execute(text(
        "CREATE INDEX IF NOT EXISTS ix_reminders_occurrence_id ON reminders (occurrence_id)"
    ))
    await conn.execute(text(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_reminder_lead_event_level"
        " ON reminders (user_id, event_id, lead_minutes) WHERE occurrence_id IS NULL"
    ))
    await conn.execute(text(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_reminder_lead_occ"
        " ON reminders (user_id, event_id, lead_minutes, occurrence_id)"
    ))
    await conn.execute(text(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_notify_event_level"
        " ON notification_log (event_id, user_id, kind) WHERE occurrence_id IS NULL"
    ))
    await conn.execute(text(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_notify_occ"
        " ON notification_log (event_id, user_id, kind, occurrence_id)"
    ))


async def _migrate_feedback(conn) -> None:
    """Phase 6.3: favorites.feedback_requested_at for the «Как прошло?» dedup.
    The user_states / organizer_questions / event_feedback tables come from
    create_all. Idempotent: the column is added only when missing."""
    from sqlalchemy import text

    ts = "TIMESTAMPTZ" if conn.dialect.name == "postgresql" else "DATETIME"
    if not await _has_column(conn, "favorites", "feedback_requested_at"):
        await conn.execute(text(f"ALTER TABLE favorites ADD COLUMN feedback_requested_at {ts}"))


async def _seed_info_pages(conn) -> None:
    """INSERT-if-missing the 4 known info pages (Phase 4).

    Content lives in services/pages.py::SEED_PAGES. Rows that already exist
    are never overwritten — the admin owns the content after seeding.
    """
    import json as _json

    from sqlalchemy import insert, select

    from .models import InfoPage
    from .services.pages import SEED_PAGES

    table = InfoPage.__table__
    existing = set((await conn.execute(select(table.c.slug))).scalars().all())
    import uuid as _u
    from datetime import datetime, timezone

    for seed in SEED_PAGES:
        if seed["slug"] in existing:
            continue
        await conn.execute(insert(table).values(
            id=_u.uuid4() if conn.dialect.name == "postgresql" else str(_u.uuid4()),
            slug=seed["slug"], title=seed["title"], body=seed["body"],
            links=_json.dumps(seed["links"], ensure_ascii=False),
            is_active=True, updated_at=datetime.now(timezone.utc),
        ))


async def _migrate_gto_content(conn) -> None:
    """Add the official GTO standards link to legacy seeded content once.
    Never overwrite an admin's later edits."""
    import json as _json
    from sqlalchemy import select
    from .models import InfoPage
    from .services.pages import SEED_PAGES

    table = InfoPage.__table__
    row = (await conn.execute(
        select(table.c.id, table.c.body, table.c.links).where(table.c.slug == "gto")
    )).first()
    if row is None:
        return
    seed = next(page for page in SEED_PAGES if page["slug"] == "gto")
    old_body = seed["body"].replace(
        "Нормативы ГТО по возрастам и ступеням — на официальном сайте ГТО.",
        "Контакты клуба и разбивка нормативов по возрастам и ступеням будут добавлены администратором.",
    )
    try:
        links = _json.loads(row.links or "[]")
    except (ValueError, TypeError):
        return
    if row.body != old_body or links != seed["links"][:-1]:
        return
    await conn.execute(table.update().where(
        table.c.id == row.id, table.c.body == row.body, table.c.links == row.links,
    ).values(
        body=seed["body"], links=_json.dumps(seed["links"], ensure_ascii=False),
    ))


async def _migrate_red_machine_content(conn) -> None:
    """Replace the legacy red-machine seed (placeholder registration links)
    with the current text/links once. Never overwrite an admin's later edits:
    the update fires only when the row still matches the old seed exactly."""
    import json as _json
    from sqlalchemy import select
    from .models import InfoPage
    from .services.pages import RED_MACHINE_SLUG, SEED_PAGES

    table = InfoPage.__table__
    row = (await conn.execute(
        select(table.c.id, table.c.body, table.c.links).where(table.c.slug == RED_MACHINE_SLUG)
    )).first()
    if row is None:
        return
    seed = next(page for page in SEED_PAGES if page["slug"] == RED_MACHINE_SLUG)
    old_body = seed["body"].replace(
        " (регистрация начинается со вторника)", "",
    )
    try:
        links = _json.loads(row.links or "[]")
    except (ValueError, TypeError):
        return
    placeholder_links = [
        {"label": "Ссылка для регистрации на субботу", "url": "https://placeholder.example/registration-saturday"},
        {"label": "Ссылка для регистрации на воскресенье", "url": "https://placeholder.example/registration-sunday"},
    ]
    if row.body != old_body or links != placeholder_links:
        return
    await conn.execute(table.update().where(
        table.c.id == row.id, table.c.body == row.body, table.c.links == row.links,
    ).values(
        body=seed["body"], links=_json.dumps(seed["links"], ensure_ascii=False),
    ))


async def _migrate_question_answers(conn) -> None:
    """Answer-in-admin flow (Phase 6.2b): organizer_questions gets
    answer_text/answered_at/answered_by. Idempotent: columns added only
    when missing (SQLite has no ADD COLUMN IF NOT EXISTS)."""
    from sqlalchemy import text

    ts = "TIMESTAMPTZ" if conn.dialect.name == "postgresql" else "DATETIME"
    if not await _has_column(conn, "organizer_questions", "answer_text"):
        await conn.execute(text("ALTER TABLE organizer_questions ADD COLUMN answer_text TEXT"))
    if not await _has_column(conn, "organizer_questions", "answered_at"):
        await conn.execute(text(f"ALTER TABLE organizer_questions ADD COLUMN answered_at {ts}"))
    if not await _has_column(conn, "organizer_questions", "answered_by"):
        await conn.execute(text("ALTER TABLE organizer_questions ADD COLUMN answered_by VARCHAR(100)"))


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
        await _migrate_event_status(conn)
        await _migrate_event_type(conn)
        await _migrate_recurrence(conn)
        await _migrate_feedback(conn)
        await _migrate_question_answers(conn)
        await _migrate_gto_content(conn)
        await _migrate_red_machine_content(conn)
        await _seed_info_pages(conn)
