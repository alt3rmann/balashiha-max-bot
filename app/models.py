import enum
import uuid
from datetime import datetime, timezone

import uuid as _uuid_mod

from sqlalchemy import BigInteger, Boolean, DateTime, Enum, ForeignKey, Index, Integer, String, Text, TypeDecorator, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def _uuid() -> uuid.UUID:
    return uuid.uuid4()


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class UUIDType(TypeDecorator):
    """Portable UUID: native UUID on Postgres, CHAR(36) elsewhere."""

    impl = String(36)
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if dialect.name == "postgresql":
            return dialect.type_descriptor(UUID(as_uuid=True))
        return dialect.type_descriptor(String(36))

    def process_bind_param(self, value, dialect):
        if value is None:
            return value
        if dialect.name == "postgresql":
            return value if isinstance(value, _uuid_mod.UUID) else _uuid_mod.UUID(str(value))
        return str(value)

    def process_result_value(self, value, dialect):
        if value is None or isinstance(value, _uuid_mod.UUID):
            return value
        return _uuid_mod.UUID(str(value))


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=_uuid)
    max_user_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    username: Mapped[str | None] = mapped_column(String(255), nullable=True)
    first_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class EventStatus(str, enum.Enum):
    """Event life cycle. Only VISIBLE_STATUSES (services/events) reach the
    bot's afisha; `results` stays reachable by link / from tracked lists."""

    draft = "draft"
    announced = "announced"
    registration = "registration"
    ongoing = "ongoing"
    results = "results"
    archive = "archive"
    cancelled = "cancelled"


# Event classification (Phase 2). Plain strings, not DB enums, so the init_db
# DDL stays a simple ADD COLUMN on both dialects.
EVENT_TYPES: tuple[str, ...] = ("competition", "mass")
# Blocks of the «Физкультура для всех» branch; only for event_type='mass'.
EVENT_BLOCKS: tuple[str, ...] = ("parks", "grounds", "ice", "longevity", "mass_events", "gto")


class Event(Base):
    __tablename__ = "events"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=_uuid)
    source: Mapped[str] = mapped_column(String(50), default="google_sheets")
    external_id: Mapped[str] = mapped_column(String(255), index=True)
    title: Mapped[str] = mapped_column(String(500))
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    location: Mapped[str | None] = mapped_column(String(500), nullable=True)
    category: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    url: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    is_free: Mapped[bool] = mapped_column(Boolean, default=True)
    district: Mapped[str | None] = mapped_column(String(255), nullable=True)
    audience: Mapped[str | None] = mapped_column(String(255), nullable=True)
    age: Mapped[str | None] = mapped_column(String(100), nullable=True)
    price: Mapped[str | None] = mapped_column(String(255), nullable=True)
    participation: Mapped[str | None] = mapped_column(String(255), nullable=True)
    registration: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    organizer: Mapped[str | None] = mapped_column(String(500), nullable=True)
    contact: Mapped[str | None] = mapped_column(String(500), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    # competition | mass (EVENT_TYPES). Rows that predate the column are
    # backfilled as mass with no block; the admin reclassifies them.
    event_type: Mapped[str] = mapped_column(
        String(20), default="competition", server_default="competition", index=True,
    )
    # Mass-event block (EVENT_BLOCKS); always NULL for competitions. May hold
    # several blocks as a comma-separated value ("parks,longevity") — the same
    # composite pattern as category; each element is one of EVENT_BLOCKS.
    block: Mapped[str | None] = mapped_column(String(80), nullable=True, index=True)
    # личный / командный / free short text (admin datalist).
    format: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # Life-cycle status, the source of truth for bot visibility. is_active /
    # is_cancelled are kept in sync during the transition (removed later).
    # Stored as plain VARCHAR so the init_db DDL and create_all agree.
    status: Mapped[EventStatus] = mapped_column(
        Enum(EventStatus, native_enum=False, length=20, validate_strings=True),
        default=EventStatus.announced, server_default=EventStatus.announced.value,
        nullable=True, index=True,
    )
    # Cancelled events stay in the DB (people were notified) but never show
    # in the bot. Not overwritten by the importer — admin action only.
    is_cancelled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # Soft delete: admin "Удалить" moves the event here first; bot queries and
    # admin lists filter it out, a worker purges rows older than TRASH_DAYS.
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)
    # Recurrence (Phase 3). none = one-off event, Event.starts_at is the truth
    # and no occurrence rows exist. weekly/manual: truth is event_occurrences;
    # starts_at keeps the template time of day and tracks the next slot.
    recurrence_kind: Mapped[str] = mapped_column(String(20), default="none", server_default="none")
    recurrence_days: Mapped[str | None] = mapped_column(String(50), nullable=True)  # "mon,thu,sat"
    recurrence_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Per-weekday time overrides (Phase 3b): JSON '{"mon":"11:00","tue":"14:00"}'.
    # NULL/empty or a missing day falls back to the time of day of starts_at.
    recurrence_times: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (UniqueConstraint("source", "external_id", name="uq_event_source_external"),)


RECURRENCE_KINDS: tuple[str, ...] = ("none", "weekly", "manual")
WEEKDAY_CODES: tuple[str, ...] = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


class OccurrenceStatus(str, enum.Enum):
    scheduled = "scheduled"
    cancelled = "cancelled"
    moved = "moved"


class EventOccurrence(Base):
    """One dated session of a recurring event."""

    __tablename__ = "event_occurrences"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=_uuid)
    event_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("events.id", ondelete="CASCADE"), index=True)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[OccurrenceStatus] = mapped_column(
        Enum(OccurrenceStatus, native_enum=False, length=20, validate_strings=True),
        default=OccurrenceStatus.scheduled, server_default=OccurrenceStatus.scheduled.value,
    )
    moved_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)  # причина отмены/переноса
    manual_edits: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    __table_args__ = (UniqueConstraint("event_id", "starts_at", name="uq_occ_event_start"),)


class Favorite(Base):
    __tablename__ = "favorites"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("users.id", ondelete="CASCADE"))
    event_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("events.id", ondelete="CASCADE"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    # Post-event feedback dedup (Phase 6.3): the worker stamps this when the
    # «Как прошло?» request is sent, so a re-run never asks twice.
    feedback_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (UniqueConstraint("user_id", "event_id", name="uq_fav_user_event"),)


class Subscription(Base):
    __tablename__ = "subscriptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("users.id", ondelete="CASCADE"), index=True)
    category: Mapped[str | None] = mapped_column(String(100), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class ReminderStatus(str, enum.Enum):
    pending = "pending"
    sent = "sent"
    cancelled = "cancelled"


class Reminder(Base):
    __tablename__ = "reminders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("users.id", ondelete="CASCADE"))
    event_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("events.id", ondelete="CASCADE"))
    # Set for reminders on one date of a recurring event (Phase 3/5).
    occurrence_id: Mapped[uuid.UUID | None] = mapped_column(
        UUIDType, ForeignKey("event_occurrences.id", ondelete="CASCADE"), nullable=True, index=True,
    )
    fire_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    # Which lead interval this row belongs to (1440 = за сутки). Allows several
    # pending reminders per user+event, one per configured interval.
    lead_minutes: Mapped[int] = mapped_column(Integer, default=1440, server_default="1440")
    status: Mapped[ReminderStatus] = mapped_column(Enum(ReminderStatus), default=ReminderStatus.pending, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    # One reminder per (user, event, interval) for one-off events and per
    # (user, occurrence, interval) for dates of a series. NULLs are distinct
    # in unique keys, so the event-level case is a partial unique index.
    __table_args__ = (
        Index("uq_reminder_lead_event_level", "user_id", "event_id", "lead_minutes", unique=True,
              sqlite_where=text("occurrence_id IS NULL"), postgresql_where=text("occurrence_id IS NULL")),
        Index("uq_reminder_lead_occ", "user_id", "event_id", "lead_minutes", "occurrence_id", unique=True),
    )


class ErrorReport(Base):
    __tablename__ = "error_reports"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("users.id", ondelete="CASCADE"))
    event_id: Mapped[uuid.UUID | None] = mapped_column(UUIDType, ForeignKey("events.id", ondelete="SET NULL"), nullable=True)
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class UserState(Base):
    """Pending multi-step input of one bot user (Phase 6) — the first
    stateful input in an otherwise stateless bot. One active state per user;
    expires_at makes abandoned prompts die on their own (TTL in services)."""

    __tablename__ = "user_states"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUIDType, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True,
    )
    # awaiting_question | awaiting_feedback_comment
    state: Mapped[str] = mapped_column(String(50))
    payload: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON-ish free data
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class OrganizerQuestion(Base):
    """«Вопрос организаторам» inbox row (Phase 6.2). Statuses: new/answered —
    the admin reads and flips by hand; there is no in-bot reply channel."""

    __tablename__ = "organizer_questions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("users.id", ondelete="CASCADE"), index=True)
    text: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="new", server_default="new", index=True)
    answer_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    answered_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class EventFeedback(Base):
    """Post-event rating (Phase 6.3). One row per user+event: tapping the
    other button re-rates in place instead of duplicating. The comment is
    optional and arrives as a separate message after the rating."""

    __tablename__ = "event_feedback"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("users.id", ondelete="CASCADE"))
    event_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("events.id", ondelete="CASCADE"))
    # up | down
    rating: Mapped[str] = mapped_column(String(10))
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    __table_args__ = (UniqueConstraint("user_id", "event_id", name="uq_feedback_user_event"),)


class Setting(Base):
    """Generic key-value store for runtime flags (e.g. auto-import toggle)
    and small operator-visible state (last import stats)."""

    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[str | None] = mapped_column(Text, nullable=True)


class InboxEvent(Base):
    """Idempotency inbox for incoming MAX webhook updates."""

    __tablename__ = "inbox_events"

    update_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    update_type: Mapped[str] = mapped_column(String(100))
    payload: Mapped[str] = mapped_column(Text)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class AnalyticsDaily(Base):
    """Precomputed per-day bot usage stats (the analytics mart).

    Recalculated by the worker for recent days; the admin page reads only
    this table, never the raw inbox. user_ids keeps the distinct senders of
    the day so period-unique counts and returning-user logic stay correct.
    """

    __tablename__ = "analytics_daily"

    date: Mapped[str] = mapped_column(String(10), primary_key=True)  # YYYY-MM-DD, MSK
    users_count: Mapped[int] = mapped_column(Integer, default=0)
    starts: Mapped[int] = mapped_column(Integer, default=0)
    sessions: Mapped[int] = mapped_column(Integer, default=0)
    returning_users: Mapped[int] = mapped_column(Integer, default=0)
    actions: Mapped[int] = mapped_column(Integer, default=0)
    clicks: Mapped[int] = mapped_column(Integer, default=0)
    texts: Mapped[int] = mapped_column(Integer, default=0)
    stops: Mapped[int] = mapped_column(Integer, default=0)
    errors: Mapped[int] = mapped_column(Integer, default=0)
    user_ids: Mapped[str] = mapped_column(Text, default="[]")  # JSON array of max user ids
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class InfoPage(Base):
    """Editable content page shown in the bot (ГТО, катки, Красная машина...).

    Slugs are seeded by init_db; the admin edits title/body/links only.
    links is a JSON-encoded list of {"label", "url"} kept as text so the
    schema stays trivially portable across SQLite/Postgres.
    """

    __tablename__ = "info_pages"

    id: Mapped[uuid.UUID] = mapped_column(UUIDType, primary_key=True, default=_uuid)
    slug: Mapped[str] = mapped_column(String(50), unique=True, index=True)
    title: Mapped[str] = mapped_column(String(500))
    body: Mapped[str] = mapped_column(Text, default="")
    links: Mapped[str] = mapped_column(Text, default="[]")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class PageSubscription(Base):
    """User opted into updates of one info page (Красная машина ДВОР)."""

    __tablename__ = "page_subscriptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("users.id", ondelete="CASCADE"), index=True)
    slug: Mapped[str] = mapped_column(String(50))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    __table_args__ = (UniqueConstraint("user_id", "slug", name="uq_pagesub_user_slug"),)


class PageNotificationLog(Base):
    """Audit log of manual page-update broadcasts (no dedup — sending is
    an explicit admin click; the log only records who got what when)."""

    __tablename__ = "page_notification_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("users.id", ondelete="CASCADE"))
    slug: Mapped[str] = mapped_column(String(50))
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class NotificationLog(Base):
    """Dedupe record for outbound subscription/broadcast notifications.

    One row per (event, user, kind) so a re-import, a toggle cycle or a
    retried batch can never spam the same person twice with the same notice.
    """

    __tablename__ = "notification_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("events.id", ondelete="CASCADE"))
    user_id: Mapped[uuid.UUID] = mapped_column(UUIDType, ForeignKey("users.id", ondelete="CASCADE"))
    # kind: new / change / cancel
    kind: Mapped[str] = mapped_column(String(20))
    # Set for notices about one date of a recurring event; NULL = event-level.
    occurrence_id: Mapped[uuid.UUID | None] = mapped_column(
        UUIDType, ForeignKey("event_occurrences.id", ondelete="CASCADE"), nullable=True,
    )
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    # Dedup key (event, user, kind, occurrence); NULL occurrence handled by a
    # partial unique index because NULLs never collide in a unique key.
    __table_args__ = (
        Index("uq_notify_event_level", "event_id", "user_id", "kind", unique=True,
              sqlite_where=text("occurrence_id IS NULL"), postgresql_where=text("occurrence_id IS NULL")),
        Index("uq_notify_occ", "event_id", "user_id", "kind", "occurrence_id", unique=True),
    )
