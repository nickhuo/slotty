import json
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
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

from slotty.actions import Action, Card, Proposal
from slotty.oauth import Tokens
from slotty.state import ConversationState, Preferences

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
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS state jsonb NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE pending_actions ADD COLUMN IF NOT EXISTS card jsonb;
UPDATE pending_actions SET status = 'superseded', resolved_at = now() WHERE status = 'pending' AND card IS NULL;
ALTER TABLE chat_messages DROP CONSTRAINT IF EXISTS chat_messages_role_check;
ALTER TABLE chat_messages ADD CONSTRAINT chat_messages_role_check
  CHECK (role IN ('user', 'assistant', 'proposal', 'outcome', 'offer', 'choice', 'agenda', 'undone'));
CREATE TABLE IF NOT EXISTS preferences (
  user_key text PRIMARY KEY,
  body     jsonb NOT NULL
);
CREATE TABLE IF NOT EXISTS connections (
  id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  access_token     text NOT NULL,
  refresh_token    text NOT NULL,
  expires_at       timestamptz NOT NULL,
  event_type_id    integer,
  event_type_title text,
  created_at       timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS user_key text;
"""

ActionStatus = Literal["pending", "confirmed", "declined", "failed", "superseded"]
MessageRole = Literal["user", "assistant", "proposal", "outcome", "offer", "choice", "agenda", "undone"]
action_adapter: TypeAdapter[Action] = TypeAdapter(Action)


class PendingAction(BaseModel):
    id: UUID
    action: Action
    summary: str
    card: Card


class Connection(BaseModel):
    id: UUID
    access_token: str
    refresh_token: str
    expires_at: datetime
    event_type_id: int | None
    event_type_title: str | None


class ChatMessage(BaseModel):
    role: MessageRole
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


CONNECTION_COLUMNS = "id, access_token, refresh_token, expires_at, event_type_id, event_type_title"


class ConnectionRepository:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self.pool = pool

    async def create(self, tokens: Tokens, now: datetime) -> Connection:
        row = await self.pool.fetchrow(
            f"""
            INSERT INTO connections (access_token, refresh_token, expires_at) VALUES ($1, $2, $3)
            RETURNING {CONNECTION_COLUMNS}
            """,
            tokens.access_token,
            tokens.refresh_token,
            tokens.expires_at(now),
        )
        return Connection.model_validate(dict(row))

    async def find_fresh(
        self, connection_id: UUID, now: datetime, refresh: Callable[[str], Awaitable[Tokens]]
    ) -> Connection | None:
        async with self.pool.acquire() as db, db.transaction():
            row = await db.fetchrow(
                f"SELECT {CONNECTION_COLUMNS} FROM connections WHERE id = $1 FOR UPDATE", connection_id
            )
            if row is None:
                return None
            elif row["expires_at"] > now + timedelta(minutes=1):
                return Connection.model_validate(dict(row))
            else:
                tokens = await refresh(row["refresh_token"])
                updated = await db.fetchrow(
                    f"""
                    UPDATE connections SET access_token = $2, refresh_token = $3, expires_at = $4 WHERE id = $1
                    RETURNING {CONNECTION_COLUMNS}
                    """,
                    connection_id,
                    tokens.access_token,
                    tokens.refresh_token,
                    tokens.expires_at(now),
                )
                return Connection.model_validate(dict(updated))

    async def set_event_type(self, connection_id: UUID, event_type_id: int, event_type_title: str) -> None:
        await self.pool.execute(
            "UPDATE connections SET event_type_id = $2, event_type_title = $3 WHERE id = $1",
            connection_id,
            event_type_id,
            event_type_title,
        )

    async def delete(self, connection_id: UUID) -> None:
        await self.pool.execute("DELETE FROM connections WHERE id = $1", connection_id)


class ConversationRepository:
    def __init__(self, pool: asyncpg.Pool, user_key: str) -> None:
        self.pool = pool
        self.user_key = user_key

    async def belongs_to_someone_else(self, conversation_id: UUID) -> bool:
        return await self.pool.fetchval(
            "SELECT EXISTS (SELECT 1 FROM conversations WHERE id = $1 AND user_key IS DISTINCT FROM $2)",
            conversation_id,
            self.user_key,
        )

    async def ensure(self, conversation_id: UUID) -> bool:
        await self.pool.execute(
            "INSERT INTO conversations (id, user_key) VALUES ($1, $2) ON CONFLICT DO NOTHING",
            conversation_id,
            self.user_key,
        )
        return await self.pool.fetchval(
            "SELECT EXISTS (SELECT 1 FROM claude_session_store WHERE session_id = $1 AND subpath = '')",
            str(conversation_id),
        )

    async def open_action(self, conversation_id: UUID) -> PendingAction | None:
        row = await self.pool.fetchrow(
            """
            SELECT id, action, summary, card FROM pending_actions
            WHERE conversation_id = $1 AND status = 'pending'
            ORDER BY created_at DESC LIMIT 1
            """,
            conversation_id,
        )
        if row is None:
            return None
        else:
            return PendingAction(
                id=row["id"],
                action=action_adapter.validate_json(row["action"]),
                summary=row["summary"],
                card=Card.model_validate_json(row["card"]),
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
                """
                INSERT INTO pending_actions (conversation_id, action, summary, card)
                VALUES ($1, $2, $3, $4) RETURNING id
                """,
                conversation_id,
                proposal.action.model_dump_json(),
                proposal.summary,
                proposal.card.model_dump_json(),
            )

    async def update_action(self, action_id: UUID, action: Action) -> None:
        await self.pool.execute(
            "UPDATE pending_actions SET action = $2 WHERE id = $1", action_id, action.model_dump_json()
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

    async def recent_user_messages(self, limit: int = 200) -> list[str]:
        rows = await self.pool.fetch(
            """
            SELECT m.body->>'text' AS text FROM chat_messages m JOIN conversations c ON c.id = m.conversation_id
            WHERE m.role = 'user' AND c.user_key = $1
            ORDER BY m.id DESC LIMIT $2
            """,
            self.user_key,
            limit,
        )
        return [row["text"] for row in rows if row["text"]]

    async def state(self, conversation_id: UUID) -> ConversationState:
        body = await self.pool.fetchval("SELECT state FROM conversations WHERE id = $1", conversation_id)
        return ConversationState.model_validate_json(body) if body else ConversationState()

    async def save_state(self, conversation_id: UUID, state: ConversationState) -> None:
        await self.pool.execute(
            "UPDATE conversations SET state = $2 WHERE id = $1", conversation_id, state.model_dump_json()
        )

    async def preferences(self) -> Preferences:
        body = await self.pool.fetchval("SELECT body FROM preferences WHERE user_key = $1", self.user_key)
        return Preferences.model_validate_json(body) if body else Preferences()

    async def save_preferences(self, preferences: Preferences) -> None:
        await self.pool.execute(
            """
            INSERT INTO preferences (user_key, body) VALUES ($1, $2)
            ON CONFLICT (user_key) DO UPDATE SET body = EXCLUDED.body
            """,
            self.user_key,
            preferences.model_dump_json(),
        )
