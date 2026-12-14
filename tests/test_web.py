import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import asyncpg
import httpx
import pytest

import slotty.web
from slotty.config import Settings
from slotty.db import ConnectionRepository, ConversationRepository, PostgresSessionStore
from slotty.oauth import Tokens
from tests.fake_cal import AUTH_CODE, CLIENT_ID, REDIRECT_URI, FakeCal
from tests.scripted import Harness


@pytest.fixture
async def client(
    monkeypatch: pytest.MonkeyPatch, pool: asyncpg.Pool, settings: Settings, fake_cal: FakeCal
) -> AsyncIterator[httpx.AsyncClient]:
    monkeypatch.setattr(slotty.web, "get_settings", lambda: settings)
    async with httpx.AsyncClient(base_url=settings.cal_api_base_url) as http:
        slotty.web.app.state.pool = pool
        slotty.web.app.state.connections = ConnectionRepository(pool)
        slotty.web.app.state.session_store = PostgresSessionStore(pool)
        slotty.web.app.state.http = http
        transport = httpx.ASGITransport(app=slotty.web.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://slotty.test") as client:
            yield client


async def start(client: httpx.AsyncClient) -> str:
    response = await client.get("/api/oauth/start")
    assert response.status_code == 302
    return parse_qs(urlsplit(response.headers["location"]).query)["state"][0]


async def sign_in(client: httpx.AsyncClient) -> UUID:
    state = await start(client)
    response = await client.get("/api/oauth/callback", params={"code": AUTH_CODE, "state": state})
    assert (response.status_code, response.headers["location"]) == (302, "/")
    return UUID(client.cookies["slotty_session"])


def connect_error(response: httpx.Response) -> str:
    assert response.status_code == 302
    return parse_qs(urlsplit(response.headers["location"]).query)["connect_error"][0]


async def test_start_redirects_to_cal_consent_with_state(client: httpx.AsyncClient) -> None:
    response = await client.get("/api/oauth/start")
    location = urlsplit(response.headers["location"])
    query = parse_qs(location.query)
    assert f"{location.scheme}://{location.netloc}{location.path}" == "https://app.cal.com/auth/oauth2/authorize"
    assert query["client_id"] == [CLIENT_ID]
    assert query["redirect_uri"] == [REDIRECT_URI]
    assert query["scope"] == ["BOOKING_READ BOOKING_WRITE EVENT_TYPE_READ"]
    assert query["state"] == [client.cookies["slotty_oauth_state"]]
    assert "HttpOnly" in response.headers["set-cookie"]


async def test_callback_exchanges_the_code_and_starts_a_session(client: httpx.AsyncClient, fake_cal: FakeCal) -> None:
    await sign_in(client)
    [grant] = fake_cal.token_grants
    assert grant == {
        "client_id": CLIENT_ID,
        "client_secret": "slotty-secret",
        "grant_type": "authorization_code",
        "code": AUTH_CODE,
        "redirect_uri": REDIRECT_URI,
    }
    assert "slotty_oauth_state" not in client.cookies
    response = await client.get("/api/session")
    assert response.json() == {"event_type_id": None, "event_type_title": None}


@pytest.mark.parametrize(
    ("params", "message"),
    [
        (
            {"error": "access_denied", "error_description": "The user denied access"},
            "cal.com didn't connect: The user denied access",
        ),
        (
            {"code": AUTH_CODE, "state": "forged"},
            "That sign-in link expired or didn't come from this browser. Try again.",
        ),
        ({"code": AUTH_CODE}, "That sign-in link expired or didn't come from this browser. Try again."),
        ({"code": "stale-code"}, "cal.com returned HTTP 400: code_invalid_or_expired"),
    ],
)
async def test_callback_failures_go_back_to_sign_in(
    client: httpx.AsyncClient, params: dict[str, str], message: str
) -> None:
    state = await start(client)
    if params.get("code") == "stale-code":
        params = params | {"state": state}
    response = await client.get("/api/oauth/callback", params=params)
    assert connect_error(response) == message
    assert "slotty_session" not in client.cookies


async def test_chat_waits_until_an_event_type_is_picked(client: httpx.AsyncClient) -> None:
    await sign_in(client)
    turn = {"conversation_id": str(uuid4()), "message": "what's on today?"}
    assert (await client.post("/api/chat", json=turn)).status_code == 409
    options = (await client.get("/api/event-types")).json()
    assert [(option["id"], option["length_in_minutes"]) for option in options] == [(1001, 30), (1002, 45), (1003, 60)]
    assert (await client.put("/api/session/event-type", json={"event_type_id": 4242})).status_code == 400
    response = await client.put("/api/session/event-type", json={"event_type_id": 1002})
    assert response.json() == {"event_type_id": 1002, "event_type_title": "Intro Call"}
    assert (await client.get("/api/session")).json()["event_type_title"] == "Intro Call"


async def test_expired_token_is_refreshed(client: httpx.AsyncClient, fake_cal: FakeCal, pool: asyncpg.Pool) -> None:
    connection_id = await sign_in(client)
    await pool.execute("UPDATE connections SET expires_at = now() - interval '1 minute' WHERE id = $1", connection_id)
    assert (await client.get("/api/suggestions")).status_code == 200
    assert [grant["grant_type"] for grant in fake_cal.token_grants] == ["authorization_code", "refresh_token"]
    row = await pool.fetchrow(
        "SELECT refresh_token, expires_at > now() AS fresh FROM connections WHERE id = $1", connection_id
    )
    assert (row["refresh_token"], row["fresh"]) == (fake_cal.refresh_token, True)


async def test_parallel_requests_refresh_only_once(pool: asyncpg.Pool) -> None:
    connections = ConnectionRepository(pool)
    now = datetime.now(UTC)
    connection = await connections.create(Tokens(access_token="old", refresh_token="r0", expires_in=0), now)
    used_refresh_tokens: list[str] = []

    async def refresh(refresh_token: str) -> Tokens:
        used_refresh_tokens.append(refresh_token)
        await asyncio.sleep(0.05)
        return Tokens(access_token="new", refresh_token="r1", expires_in=1800)

    results = await asyncio.gather(*(connections.find_fresh(connection.id, now, refresh) for _ in range(3)))
    assert used_refresh_tokens == ["r0"]
    assert [result.access_token if result else None for result in results] == ["new", "new", "new"]


async def test_rejected_refresh_ends_the_session(
    client: httpx.AsyncClient, fake_cal: FakeCal, pool: asyncpg.Pool
) -> None:
    connection_id = await sign_in(client)
    await pool.execute("UPDATE connections SET expires_at = now() WHERE id = $1", connection_id)
    fake_cal.refresh_token = "revoked-elsewhere"
    response = await client.get("/api/session")
    assert response.status_code == 401
    assert response.json()["detail"] == "cal.com ended this session. Sign in again."
    assert await pool.fetchval("SELECT count(*) FROM connections WHERE id = $1", connection_id) == 0


@pytest.mark.parametrize("cookie", [None, "not-a-uuid", str(uuid4())])
async def test_requests_without_a_live_session_get_401(client: httpx.AsyncClient, cookie: str | None) -> None:
    if cookie:
        client.cookies.set("slotty_session", cookie)
    assert (await client.get("/api/suggestions")).status_code == 401


async def test_sign_out_ends_the_session(client: httpx.AsyncClient, pool: asyncpg.Pool) -> None:
    connection_id = await sign_in(client)
    assert (await client.delete("/api/session")).status_code == 204
    assert await pool.fetchval("SELECT count(*) FROM connections WHERE id = $1", connection_id) == 0
    assert (await client.get("/api/session")).status_code == 401


async def test_another_sessions_conversation_is_hidden(client: httpx.AsyncClient, pool: asyncpg.Pool) -> None:
    conversation_id = uuid4()
    await ConversationRepository(pool, user_key=f"other-{uuid4()}").ensure(conversation_id)
    await sign_in(client)
    await client.put("/api/session/event-type", json={"event_type_id": 1001})
    assert (await client.get(f"/api/conversations/{conversation_id}")).status_code == 404
    turn = {"conversation_id": str(conversation_id), "message": "what's on today?"}
    assert (await client.post("/api/chat", json=turn)).status_code == 404


async def test_chat_uses_the_picked_event_type(client: httpx.AsyncClient, harness: Harness) -> None:
    await sign_in(client)
    await client.put("/api/session/event-type", json={"event_type_id": 1002})
    conversation_id = uuid4()
    harness.agent.reply = "Here you go."
    response = await client.post("/api/chat", json={"conversation_id": str(conversation_id), "message": "what's free?"})
    assert response.status_code == 200
    lines = response.text.splitlines()
    events = [json.loads(line.removeprefix("data: ")) for line in lines if line.startswith("data:")]
    assert events[-1]["type"] == "done"
    assert harness.agent.context is not None
    assert harness.agent.context.default_event_type_id == 1002
    history = await client.get(f"/api/conversations/{conversation_id}")
    assert [message["role"] for message in history.json()["messages"]] == ["user", "assistant"]
    assert (await client.get("/api/suggestions")).json()[0] == "what's free?"
