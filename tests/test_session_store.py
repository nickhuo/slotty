import asyncpg
from claude_agent_sdk.testing import run_session_store_conformance

from slotty.db import SCHEMA, PostgresSessionStore
from tests.conftest import TEST_DATABASE_URL


async def test_postgres_session_store_conformance() -> None:
    admin = await asyncpg.connect(TEST_DATABASE_URL)
    await admin.execute("DROP DATABASE IF EXISTS slotty_conformance WITH (FORCE)")
    await admin.execute("CREATE DATABASE slotty_conformance")
    await admin.close()
    pool = await asyncpg.create_pool(TEST_DATABASE_URL.rsplit("/", 1)[0] + "/slotty_conformance")
    await pool.execute(SCHEMA)

    async def fresh_store() -> PostgresSessionStore:
        await pool.execute("TRUNCATE claude_session_store")
        return PostgresSessionStore(pool)

    await run_session_store_conformance(fresh_store, skip_optional=frozenset({"list_session_summaries"}))
    await pool.close()
