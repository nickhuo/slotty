import json
from typing import Any, Literal
from uuid import UUID

import asyncpg
from claude_agent_sdk import (
    SessionKey,
    SessionListSubkeysKey,
    SessionStore,
    SessionStoreEntry,
    SessionStoreListEntry,
    SessionSummaryEntry,
)
from pydantic import BaseModel, TypeAdapter

from slotty.actions import Action, Proposal

SCHEMA = """
CREATE TABLE IF NOT EXISTS claude_session_store (
  project_key text   NOT NULL,
  session_id  text   NOT NULL,
  subpath     text   NOT NULL DEFAULT '',
  seq         bigserial,
  entry       jsonb  NOT NULL,
  mtime       bigint NOT NULL,
  PRIMARY KEY (project_key, session_id, subpath, seq)
);
CREATE TABLE IF NOT EXISTS conversations (
  id          uuid PRIMARY KEY,
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS pending_actions (
  id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  conversation_id uuid NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  action          jsonb NOT NULL,
  summary         text NOT NULL,
  status          text NOT NULL DEFAULT 'pending'
                  CHECK (status IN ('pending', 'confirmed', 'declined', 'failed', 'superseded')),
  result          text,
  created_at      timestamptz NOT NULL DEFAULT now(),
  resolved_at     timestamptz
);
CREATE INDEX IF NOT EXISTS pending_actions_open_idx ON pending_actions (conversation_id) WHERE status = 'pending';
CREATE TABLE IF NOT EXISTS chat_messages (
  id              bigserial PRIMARY KEY,
  conversation_id uuid NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
  role            text NOT NULL CHECK (role IN ('user', 'assistant', 'proposal', 'outcome')),
  body            jsonb NOT NULL,
  created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS chat_messages_conversation_idx ON chat_messages (conversation_id, id);
"""

ActionStatus = Literal["pending", "confirmed", "declined", "failed", "superseded"]
action_adapter: TypeAdapter[Action] = TypeAdapter(Action)


class PendingAction(BaseModel):
    id: UUID
    action: Action
    summary: str


class ChatMessage(BaseModel):
    role: Literal["user", "assistant", "proposal", "outcome"]
    body: dict[str, Any]


async def create_pool(database_url: str) -> asyncpg.Pool:
    pool = await asyncpg.create_pool(database_url, min_size=0, max_size=5, statement_cache_size=0)
    await pool.execute(SCHEMA)
    return pool


class PostgresSessionStore(SessionStore):
    def __init__(self, pool: asyncpg.Pool) -> None:
        self.pool = pool

    async def append(self, key: SessionKey, entries: list[SessionStoreEntry]) -> None:
        if not entries:
            return
        else:
            await self.pool.execute(
                """
                INSERT INTO claude_session_store (project_key, session_id, subpath, entry, mtime)
                SELECT $1, $2, $3, e, (EXTRACT(EPOCH FROM clock_timestamp()) * 1000)::bigint
                FROM unnest($4::jsonb[]) WITH ORDINALITY AS t(e, ord)
                ORDER BY ord
                """,
                key["project_key"],
                key["session_id"],
                key.get("subpath") or "",
                [json.dumps(entry) for entry in entries],
            )

    async def load(self, key: SessionKey) -> list[SessionStoreEntry] | None:
        rows = await self.pool.fetch(
            """
            SELECT entry FROM claude_session_store
            WHERE project_key = $1 AND session_id = $2 AND subpath = $3
            ORDER BY seq
            """,
            key["project_key"],
            key["session_id"],
            key.get("subpath") or "",
        )
        return [json.loads(row["entry"]) for row in rows] or None

    async def list_sessions(self, project_key: str) -> list[SessionStoreListEntry]:
        rows = await self.pool.fetch(
            """
            SELECT session_id, MAX(mtime) AS mtime FROM claude_session_store
            WHERE project_key = $1 AND subpath = ''
            GROUP BY session_id
            """,
            project_key,
        )
        return [{"session_id": row["session_id"], "mtime": int(row["mtime"])} for row in rows]

    async def list_session_summaries(self, project_key: str) -> list[SessionSummaryEntry]:
        raise NotImplementedError

    async def delete(self, key: SessionKey) -> None:
        subpath = key.get("subpath")
        await self.pool.execute(
            """
            DELETE FROM claude_session_store
            WHERE project_key = $1 AND session_id = $2 AND ($3::text IS NULL OR subpath = $3)
            """,
            key["project_key"],
            key["session_id"],
            subpath or None,
        )

    async def list_subkeys(self, key: SessionListSubkeysKey) -> list[str]:
        rows = await self.pool.fetch(
            """
            SELECT DISTINCT subpath FROM claude_session_store
            WHERE project_key = $1 AND session_id = $2 AND subpath <> ''
            """,
            key["project_key"],
            key["session_id"],
        )
        return [row["subpath"] for row in rows]


class ConversationRepository:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self.pool = pool

    async def ensure(self, conversation_id: UUID) -> bool:
        await self.pool.execute("INSERT INTO conversations (id) VALUES ($1) ON CONFLICT DO NOTHING", conversation_id)
        return await self.pool.fetchval(
            "SELECT EXISTS (SELECT 1 FROM claude_session_store WHERE session_id = $1 AND subpath = '')",
            str(conversation_id),
        )

    async def open_action(self, conversation_id: UUID) -> PendingAction | None:
        row = await self.pool.fetchrow(
            """
            SELECT id, action, summary FROM pending_actions
            WHERE conversation_id = $1 AND status = 'pending'
            ORDER BY created_at DESC LIMIT 1
            """,
            conversation_id,
        )
        if row is None:
            return None
        else:
            return PendingAction(
                id=row["id"], action=action_adapter.validate_json(row["action"]), summary=row["summary"]
            )

    async def save_proposal(self, conversation_id: UUID, proposal: Proposal) -> UUID:
        async with self.pool.acquire() as connection, connection.transaction():
            await connection.execute(
                """
                UPDATE pending_actions SET status = 'superseded', resolved_at = now()
                WHERE conversation_id = $1 AND status = 'pending'
                """,
                conversation_id,
            )
            return await connection.fetchval(
                "INSERT INTO pending_actions (conversation_id, action, summary) VALUES ($1, $2, $3) RETURNING id",
                conversation_id,
                proposal.action.model_dump_json(),
                proposal.summary,
            )

    async def resolve_action(self, action_id: UUID, status: ActionStatus, result: str | None) -> None:
        await self.pool.execute(
            "UPDATE pending_actions SET status = $2, result = $3, resolved_at = now() WHERE id = $1",
            action_id,
            status,
            result,
        )

    async def add_message(self, conversation_id: UUID, message: ChatMessage) -> None:
        await self.pool.execute(
            "INSERT INTO chat_messages (conversation_id, role, body) VALUES ($1, $2, $3)",
            conversation_id,
            message.role,
            json.dumps(message.body),
        )

    async def messages(self, conversation_id: UUID) -> list[ChatMessage]:
        rows = await self.pool.fetch(
            "SELECT role, body FROM chat_messages WHERE conversation_id = $1 ORDER BY id", conversation_id
        )
        return [ChatMessage(role=row["role"], body=json.loads(row["body"])) for row in rows]
