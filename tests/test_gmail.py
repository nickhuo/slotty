from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
from claude_agent_sdk import ClaudeAgentOptions

from slotty.agent import build_options
from slotty.calcom import CalClient
from slotty.config import Settings
from slotty.db import PostgresSessionStore
from slotty.gmail import TOKEN_URL, GmailAuth
from slotty.state import ConversationState, Preferences, TurnContext
from tests.conftest import NOW, TIMEZONE
from tests.scripted import Harness


def google(responses: list[httpx.Response], requests: list[httpx.Request]) -> httpx.AsyncClient:
    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return responses.pop(0)

    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


def token_response(token: str) -> httpx.Response:
    return httpx.Response(200, json={"access_token": token, "expires_in": 3599, "token_type": "Bearer"})


async def test_refresh_token_is_exchanged_once_and_cached_until_expiry() -> None:
    requests: list[httpx.Request] = []
    auth = GmailAuth(google([token_response("first"), token_response("second")], requests), "id", "secret", "refresh")
    assert await auth.token() == "first"
    assert await auth.token() == "first"
    assert len(requests) == 1
    assert str(requests[0].url) == TOKEN_URL
    assert parse_qs(requests[0].content.decode()) == {
        "client_id": ["id"],
        "client_secret": ["secret"],
        "refresh_token": ["refresh"],
        "grant_type": ["refresh_token"],
    }
    auth.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    assert await auth.token() == "second"


def test_gmail_is_off_unless_all_google_settings_are_set(settings: Settings) -> None:
    assert GmailAuth.from_settings(settings) is None
    partial = settings.model_copy(update={"google_client_id": "id", "google_refresh_token": "refresh"})
    assert GmailAuth.from_settings(partial) is None


def options_for(
    settings: Settings, session_store: PostgresSessionStore, cal: CalClient, gmail_token: str | None
) -> ClaudeAgentOptions:
    context = TurnContext(
        cal=cal,
        timezone=TIMEZONE,
        default_event_type_id=1001,
        now=NOW,
        state=ConversationState(),
        preferences=Preferences(),
    )
    return build_options(settings, session_store, uuid4(), False, context, gmail_token)


def test_agent_gets_only_the_read_only_gmail_tools(
    settings: Settings, session_store: PostgresSessionStore, cal: CalClient
) -> None:
    options = options_for(settings, session_store, cal, "access")
    assert isinstance(options.mcp_servers, dict)
    assert options.mcp_servers["gmail"] == {
        "type": "http",
        "url": "https://gmailmcp.googleapis.com/mcp/v1self",
        "headers": {"Authorization": "Bearer access"},
    }
    assert [tool for tool in options.allowed_tools if tool.startswith("mcp__gmail__")] == [
        "mcp__gmail__search_threads",
        "mcp__gmail__get_thread",
        "mcp__gmail__get_message",
    ]
    assert options.permission_mode == "dontAsk"
    assert "Gmail is connected read-only" in str(options.system_prompt)


def test_agent_without_gmail_has_no_gmail_server_or_prompt(
    settings: Settings, session_store: PostgresSessionStore, cal: CalClient
) -> None:
    options = options_for(settings, session_store, cal, None)
    assert isinstance(options.mcp_servers, dict)
    assert "gmail" not in options.mcp_servers
    assert not any("gmail" in tool for tool in options.allowed_tools)
    assert "Gmail" not in str(options.system_prompt)


async def test_turn_passes_the_gmail_token_to_the_agent(harness: Harness) -> None:
    harness.gmail = GmailAuth(google([token_response("access")], []), "id", "secret", "refresh")
    await harness.say("who emailed me about a call?")
    assert harness.agent.gmail_tokens == ["access"]


async def test_rejected_refresh_token_runs_the_turn_without_gmail(harness: Harness) -> None:
    rejected = httpx.Response(400, json={"error": "invalid_grant"})
    harness.gmail = GmailAuth(google([rejected], []), "id", "secret", "refresh")
    events = await harness.say("what's on today?")
    assert harness.agent.gmail_tokens == [None]
    assert [event.text for event in events if event.type == "text"] == ["Done."]
