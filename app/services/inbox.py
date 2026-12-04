import hashlib
import json
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import InboxEvent


def extract_update_id(payload: dict[str, Any]) -> str:
    for key in ("update_id", "id", "event_id"):
        value = payload.get(key)
        if value is not None:
            return str(value)
    return fingerprint_update_id(payload)


def fingerprint_update_id(payload: dict[str, Any]) -> str:
    """Deterministic id for updates that carry no explicit id (MAX webhooks).

    Hash update_type + timestamp + canonical payload so a re-delivered copy of
    the same event dedupes, while different updates never collide.
    """
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    material = "|".join(
        [
            str(payload.get("update_type") or ""),
            str(payload.get("timestamp") or ""),
            canonical,
        ]
    )
    return "fp_" + hashlib.sha256(material.encode("utf-8")).hexdigest()


async def already_processed(session: AsyncSession, update_id: str) -> bool:
    stmt = select(InboxEvent).where(InboxEvent.update_id == update_id)
    return (await session.execute(stmt)).scalar_one_or_none() is not None


async def record_inbox(session: AsyncSession, update_id: str, update_type: str, payload: dict[str, Any]) -> bool:
    """Store the update in the inbox. Returns False when it was already there (duplicate)."""
    if await already_processed(session, update_id):
        return False
    session.add(
        InboxEvent(
            update_id=update_id,
            update_type=update_type or "unknown",
            payload=json.dumps(payload, ensure_ascii=False, default=str),
        )
    )
    try:
        await session.commit()
    except Exception:
        await session.rollback()
        return False
    return True


async def mark_processed(session: AsyncSession, update_id: str) -> None:
    stmt = select(InboxEvent).where(InboxEvent.update_id == update_id)
    row = (await session.execute(stmt)).scalar_one_or_none()
    if row is not None:
        row.processed_at = datetime.now(timezone.utc)
        row.last_error = None
        await session.commit()


async def mark_failed(session: AsyncSession, update_id: str, error: str) -> None:
    """Record a failed processing attempt; the row stays retryable."""
    stmt = select(InboxEvent).where(InboxEvent.update_id == update_id)
    row = (await session.execute(stmt)).scalar_one_or_none()
    if row is not None:
        row.attempts = (row.attempts or 0) + 1
        row.last_error = error[:4000]
        await session.commit()


async def pending_events(session: AsyncSession, limit: int = 100) -> list[InboxEvent]:
    stmt = (
        select(InboxEvent)
        .where(InboxEvent.processed_at.is_(None))
        .order_by(InboxEvent.received_at)
        .limit(limit)
    )
    return list((await session.execute(stmt)).scalars())


async def process_one(session: AsyncSession, row: InboxEvent, client=None) -> bool:
    """Process a single inbox row. Returns True on success; failures are stored
    on the row (attempts/last_error) so a worker can retry later without loss."""
    from ..bot import handle_update  # lazy import: services <-> bot cycle

    update_id = row.update_id  # capture before any rollback expires attrs
    try:
        payload = json.loads(row.payload)
        if not isinstance(payload, dict):
            raise ValueError("stored payload is not an object")
        await handle_update(session, payload, client=client)
    except Exception as exc:
        try:
            await session.rollback()
        except Exception:
            pass
        await mark_failed(session, update_id, f"{type(exc).__name__}: {exc}")
        return False
    await mark_processed(session, update_id)
    return True


async def process_pending(session: AsyncSession, limit: int = 100, client=None) -> dict[str, int]:
    """Drain retryable inbox rows. Safe to call repeatedly from a worker."""
    stats = {"processed": 0, "failed": 0}
    for row in await pending_events(session, limit=limit):
        if await process_one(session, row, client=client):
            stats["processed"] += 1
        else:
            stats["failed"] += 1
    return stats
