import os
from collections.abc import AsyncIterator, Iterator
from datetime import datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

import asyncpg
import pytest
import respx

from slotty.calcom import CalClient
from slotty.config import Settings
from slotty.db import ConversationRepository, PostgresSessionStore, create_pool
from tests.fake_cal import BASE_URL, FakeCal, mount

TIMEZONE = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 12, 15, 10, 0, tzinfo=TIMEZONE)
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "postgresql://slotty:slotty@localhost:54329/slotty")


@pytest.fixture
def settings() -> Settings:
    return Settings(
        cal_api_key="test-key",
        cal_event_type_id=1001,
        user_timezone="America/Los_Angeles",
        cal_api_base_url=BASE_URL,
        database_url=TEST_DATABASE_URL,
        slotty_work_dir=f"/tmp/slotty-test-{uuid4().hex[:8]}",
    )


@pytest.fixture
def fake_cal() -> Iterator[FakeCal]:
    fake = FakeCal()
    with respx.mock(assert_all_called=False) as router:
        mount(router, fake)
        yield fake


@pytest.fixture
async def cal(settings: Settings, fake_cal: FakeCal) -> AsyncIterator[CalClient]:
    client = CalClient.from_settings(settings)
    yield client
    await client.http.aclose()


@pytest.fixture(scope="session")
async def pool() -> AsyncIterator[asyncpg.Pool]:
    pool = await create_pool(TEST_DATABASE_URL)
    yield pool
    await pool.close()


@pytest.fixture
def repo(pool: asyncpg.Pool) -> ConversationRepository:
    return ConversationRepository(pool)


@pytest.fixture
def session_store(pool: asyncpg.Pool) -> PostgresSessionStore:
    return PostgresSessionStore(pool)
