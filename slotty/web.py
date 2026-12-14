import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated
from urllib.parse import urlencode
from uuid import UUID

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from fastapi.sse import EventSourceResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from slotty.calcom import Booking, CalApiError, CalClient
from slotty.chat import ChatTurn, run_turn
from slotty.config import get_settings
from slotty.db import (
    ChatMessage,
    Connection,
    ConnectionRepository,
    ConversationRepository,
    PostgresSessionStore,
    create_pool,
)
from slotty.oauth import OAuthError, Tokens, authorize_url, exchange_code, refresh_tokens
from slotty.suggestions import build_suggestions, suggestion_window
from slotty.ui import ChatEvent

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
SESSION_COOKIE = "slotty_session"
STATE_COOKIE = "slotty_oauth_state"
STATE_COOKIE_PATH = "/api/oauth"


class ConversationHistory(BaseModel):
    messages: list[ChatMessage]
    open_action_id: UUID | None
    open_offer_id: UUID | None
    open_undo_id: UUID | None
    timezone: str


class SessionInfo(BaseModel):
    event_type_id: int | None
    event_type_title: str | None


class EventTypeOption(BaseModel):
    id: int
    title: str
    length_in_minutes: int


class EventTypeChoice(BaseModel):
    event_type_id: int


@dataclass
class Session:
    connection: Connection
    repo: ConversationRepository
    cal: CalClient


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    Path(settings.slotty_work_dir).mkdir(parents=True, exist_ok=True)
    pool = await create_pool(settings.database_url)
    http = httpx.AsyncClient(base_url=settings.cal_api_base_url, timeout=20)
    app.state.pool = pool
    app.state.connections = ConnectionRepository(pool)
    app.state.session_store = PostgresSessionStore(pool)
    app.state.http = http
    yield
    await http.aclose()
    await pool.close()


app = FastAPI(title="Slotty", lifespan=lifespan)


def secure_cookies() -> bool:
    return get_settings().cal_oauth_redirect_uri.startswith("https://")


async def current_session(request: Request) -> Session:
    try:
        connection_id = UUID(request.cookies.get(SESSION_COOKIE, ""))
    except ValueError:
        raise HTTPException(401, "Sign in with cal.com first.") from None
    settings = get_settings()
    http: httpx.AsyncClient = request.app.state.http
    connections: ConnectionRepository = request.app.state.connections

    async def refresh(refresh_token: str) -> Tokens:
        return await refresh_tokens(http, settings, refresh_token)

    try:
        connection = await connections.find_fresh(connection_id, datetime.now(UTC), refresh)
    except OAuthError as error:
        if error.status_code in (400, 401):
            await connections.delete(connection_id)
            raise HTTPException(401, "cal.com ended this session. Sign in again.") from None
        else:
            raise HTTPException(502, str(error)) from None
    if connection is None:
        raise HTTPException(401, "This session has ended. Sign in with cal.com again.")
    else:
        return Session(
            connection,
            ConversationRepository(request.app.state.pool, user_key=str(connection.id)),
            CalClient(http, connection.access_token),
        )


CurrentSession = Annotated[Session, Depends(current_session)]


async def ready_session(session: CurrentSession) -> Session:
    if session.connection.event_type_id is None:
        raise HTTPException(409, "Pick the event type for new bookings first.")
    else:
        return session


async def owned_conversation(conversation_id: UUID, session: CurrentSession) -> UUID:
    if await session.repo.belongs_to_someone_else(conversation_id):
        raise HTTPException(404, "No such conversation.")
    else:
        return conversation_id


async def owned_turn(turn: ChatTurn, session: CurrentSession) -> ChatTurn:
    await owned_conversation(turn.conversation_id, session)
    return turn


@app.get("/api/oauth/start")
async def oauth_start() -> RedirectResponse:
    state = secrets.token_urlsafe(32)
    response = RedirectResponse(authorize_url(get_settings(), state), status_code=302)
    response.set_cookie(
        STATE_COOKIE,
        state,
        max_age=600,
        path=STATE_COOKIE_PATH,
        httponly=True,
        samesite="lax",
        secure=secure_cookies(),
    )
    return response


@app.get("/api/oauth/callback")
async def oauth_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    error_description: str | None = None,
) -> RedirectResponse:
    def back_to_sign_in(message: str) -> RedirectResponse:
        response = RedirectResponse("/?" + urlencode({"connect_error": message}), status_code=302)
        response.delete_cookie(STATE_COOKIE, path=STATE_COOKIE_PATH)
        return response

    expected_state = request.cookies.get(STATE_COOKIE)
    if error:
        return back_to_sign_in(f"cal.com didn't connect: {error_description or error}")
    elif not code or not state or not expected_state or not secrets.compare_digest(state, expected_state):
        return back_to_sign_in("That sign-in link expired or didn't come from this browser. Try again.")
    else:
        try:
            tokens = await exchange_code(request.app.state.http, get_settings(), code)
        except OAuthError as exchange_error:
            return back_to_sign_in(str(exchange_error))
        connections: ConnectionRepository = request.app.state.connections
        connection = await connections.create(tokens, datetime.now(UTC))
        response = RedirectResponse("/", status_code=302)
        response.delete_cookie(STATE_COOKIE, path=STATE_COOKIE_PATH)
        response.set_cookie(
            SESSION_COOKIE,
            str(connection.id),
            max_age=60 * 60 * 24 * 30,
            httponly=True,
            samesite="lax",
            secure=secure_cookies(),
        )
        return response


@app.get("/api/session")
async def session_info(session: CurrentSession) -> SessionInfo:
    return SessionInfo(
        event_type_id=session.connection.event_type_id, event_type_title=session.connection.event_type_title
    )


@app.get("/api/event-types")
async def event_types(session: CurrentSession) -> list[EventTypeOption]:
    return [
        EventTypeOption(id=event_type.id, title=event_type.title, length_in_minutes=event_type.length_in_minutes)
        for event_type in sorted(await session.cal.list_event_types(), key=lambda item: item.length_in_minutes)
    ]


@app.put("/api/session/event-type")
async def choose_event_type(choice: EventTypeChoice, session: CurrentSession, request: Request) -> SessionInfo:
    matches = [item for item in await session.cal.list_event_types() if item.id == choice.event_type_id]
    if not matches:
        raise HTTPException(400, f"No event type with id {choice.event_type_id} on this cal.com account.")
    else:
        connections: ConnectionRepository = request.app.state.connections
        await connections.set_event_type(session.connection.id, matches[0].id, matches[0].title)
        return SessionInfo(event_type_id=matches[0].id, event_type_title=matches[0].title)


@app.delete("/api/session", status_code=204)
async def sign_out(session: CurrentSession, request: Request) -> Response:
    connections: ConnectionRepository = request.app.state.connections
    await connections.delete(session.connection.id)
    response = Response(status_code=204)
    response.delete_cookie(SESSION_COOKIE)
    return response


@app.post("/api/chat", response_class=EventSourceResponse)
async def chat(
    turn: Annotated[ChatTurn, Depends(owned_turn)],
    session: Annotated[Session, Depends(ready_session)],
    request: Request,
) -> AsyncIterator[ChatEvent]:
    settings = get_settings()
    assert session.connection.event_type_id is not None
    async for event in run_turn(
        turn,
        session.repo,
        request.app.state.session_store,
        session.cal,
        session.connection.event_type_id,
        settings,
        datetime.now(settings.timezone),
    ):
        yield event


@app.get("/api/conversations/{conversation_id}")
async def conversation(
    conversation_id: Annotated[UUID, Depends(owned_conversation)], session: CurrentSession
) -> ConversationHistory:
    open_action = await session.repo.open_action(conversation_id)
    state = await session.repo.state(conversation_id)
    return ConversationHistory(
        messages=await session.repo.messages(conversation_id),
        open_action_id=open_action.id if open_action else None,
        open_offer_id=state.offer.id if state.offer else None,
        open_undo_id=state.undo.id if state.undo else None,
        timezone=get_settings().user_timezone,
    )


@app.get("/api/suggestions")
async def suggestions(session: CurrentSession) -> list[str]:
    settings = get_settings()
    now = datetime.now(settings.timezone)
    past_messages = await session.repo.recent_user_messages()
    bookings: list[Booking]
    try:
        bookings = await session.cal.list_bookings(*suggestion_window(now))
    except (CalApiError, httpx.HTTPError):
        bookings = []
    return build_suggestions(past_messages, bookings, now, settings.timezone)


app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
