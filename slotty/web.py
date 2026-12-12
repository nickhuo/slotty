from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from uuid import UUID

import httpx
from fastapi import FastAPI, Request
from fastapi.sse import EventSourceResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from slotty.calcom import Booking, CalApiError, CalClient
from slotty.chat import ChatTurn, run_turn
from slotty.config import get_settings
from slotty.db import ChatMessage, ConversationRepository, PostgresSessionStore, create_pool
from slotty.gmail import GmailAuth
from slotty.suggestions import build_suggestions, suggestion_window
from slotty.ui import ChatEvent

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


class ConversationHistory(BaseModel):
    messages: list[ChatMessage]
    open_action_id: UUID | None
    open_offer_id: UUID | None
    open_undo_id: UUID | None
    timezone: str


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    Path(settings.slotty_work_dir).mkdir(parents=True, exist_ok=True)
    pool = await create_pool(settings.database_url)
    cal = CalClient.from_settings(settings)
    gmail = GmailAuth.from_settings(settings)
    app.state.repo = ConversationRepository(pool)
    app.state.session_store = PostgresSessionStore(pool)
    app.state.cal = cal
    app.state.gmail = gmail
    yield
    await cal.http.aclose()
    if gmail:
        await gmail.http.aclose()
    await pool.close()


app = FastAPI(title="Slotty", lifespan=lifespan)


@app.post("/api/chat", response_class=EventSourceResponse)
async def chat(turn: ChatTurn, request: Request) -> AsyncIterator[ChatEvent]:
    settings = get_settings()
    async for event in run_turn(
        turn,
        request.app.state.repo,
        request.app.state.session_store,
        request.app.state.cal,
        settings,
        request.app.state.gmail,
        datetime.now(settings.timezone),
    ):
        yield event


@app.get("/api/conversations/{conversation_id}")
async def conversation(conversation_id: UUID, request: Request) -> ConversationHistory:
    repo: ConversationRepository = request.app.state.repo
    open_action = await repo.open_action(conversation_id)
    state = await repo.state(conversation_id)
    return ConversationHistory(
        messages=await repo.messages(conversation_id),
        open_action_id=open_action.id if open_action else None,
        open_offer_id=state.offer.id if state.offer else None,
        open_undo_id=state.undo.id if state.undo else None,
        timezone=get_settings().user_timezone,
    )


@app.get("/api/suggestions")
async def suggestions(request: Request) -> list[str]:
    settings = get_settings()
    now = datetime.now(settings.timezone)
    repo: ConversationRepository = request.app.state.repo
    past_messages = await repo.recent_user_messages()
    bookings: list[Booking]
    try:
        bookings = await request.app.state.cal.list_bookings(*suggestion_window(now))
    except (CalApiError, httpx.HTTPError):
        bookings = []
    return build_suggestions(past_messages, bookings, now, settings.timezone)


app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
