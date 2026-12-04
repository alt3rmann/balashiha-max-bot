import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
os.environ.setdefault("MAX_WEBHOOK_SECRET", "test-secret")

from app.db import get_session  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Base, Event  # noqa: E402


@pytest_asyncio.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


@pytest.fixture
def event_payload():
    return {
        "external_id": "ext-1",
        "title": "Спортивный праздник",
        "description": "Открытая тренировка",
        "location": "Балашиха, парк",
        "category": "спорт",
        "starts_at": (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),
        "is_free": True,
    }


@pytest_asyncio.fixture
async def seed_event(session, event_payload):
    from app.schemas import EventIn
    from app.services import upsert_events
    await upsert_events(session, [EventIn(**event_payload)])
    from sqlalchemy import select
    return (await session.execute(select(Event))).scalar_one()


@pytest_asyncio.fixture
async def client(session):
    from contextlib import asynccontextmanager

    from httpx import ASGITransport, AsyncClient

    from app.db import get_session_factory

    async def override():
        yield session

    @asynccontextmanager
    async def _ctx():
        yield session

    class _Factory:
        def __call__(self):
            return _ctx()

    app.dependency_overrides[get_session] = override
    app.dependency_overrides[get_session_factory] = lambda: _Factory()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()
