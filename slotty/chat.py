from collections.abc import AsyncIterator
from datetime import datetime
from typing import Literal
from uuid import UUID

import httpx
from claude_agent_sdk import ClaudeSDKError, SessionStore
from pydantic import BaseModel

from slotty.actions import Proposal, execute, is_explicit_yes
from slotty.agent import TextDelta, ToolStarted, build_options, stream_agent
from slotty.calcom import CalApiError, CalClient
from slotty.config import Settings
from slotty.db import ChatMessage, ConversationRepository

TOOL_LABELS = {
    "list_bookings": "Checking your bookings",
    "list_event_types": "Looking up event types",
    "find_available_slots": "Checking availability",
    "propose_booking": "Checking that time",
    "propose_cancellation": "Preparing the cancellation",
    "propose_reschedule": "Checking the new time",
}


class ChatEvent(BaseModel):
    type: Literal["text", "status", "proposal", "outcome", "error", "done"]
    text: str = ""
    action_id: UUID | None = None
    status: Literal["confirmed", "failed", "declined"] | None = None


class ChatTurn(BaseModel):
    conversation_id: UUID
    message: str | None = None
    decision: Literal["confirm", "decline"] | None = None
    action_id: UUID | None = None


async def run_turn(
    turn: ChatTurn,
    repo: ConversationRepository,
    session_store: SessionStore,
    cal: CalClient,
    settings: Settings,
    now: datetime,
) -> AsyncIterator[ChatEvent]:
    conversation_id = turn.conversation_id
    started = await repo.ensure(conversation_id)
    pending = await repo.open_action(conversation_id)
    message = (turn.message or "").strip()
    if message:
        await repo.add_message(conversation_id, ChatMessage(role="user", body={"text": message}))
    else:
        assert turn.decision is not None, "a turn needs a message or a decision"

    if turn.decision and (pending is None or pending.id != turn.action_id):
        yield ChatEvent(type="error", text="That request is no longer open, so nothing was changed.")
        yield ChatEvent(type="done")
        return
    elif pending and (turn.decision == "confirm" or (turn.decision is None and is_explicit_yes(message))):
        try:
            result = await execute(pending.action, cal, settings.timezone)
            status: Literal["confirmed", "failed", "declined"] = "confirmed"
        except (CalApiError, httpx.HTTPError) as error:
            result = str(error)
            status = "failed"
        await repo.resolve_action(pending.id, status, result)
        outcome = ChatEvent(type="outcome", action_id=pending.id, status=status, text=result)
        prompt = f"[Slotty] The user confirmed: {pending.summary}\n" + (
            f"cal.com accepted it: {result}" if status == "confirmed" else f"cal.com rejected it: {result}"
        )
    elif pending:
        await repo.resolve_action(pending.id, "declined", None)
        outcome = ChatEvent(
            type="outcome", action_id=pending.id, status="declined", text="Not confirmed. Nothing changed."
        )
        prompt = f"[Slotty] The user did not confirm this, so nothing changed: {pending.summary}\n" + (
            f"The user's reply: {message}" if message else "They pressed Cancel. Acknowledge briefly."
        )
    else:
        outcome = None
        prompt = message

    if outcome:
        await repo.add_message(conversation_id, ChatMessage(role="outcome", body=outcome.model_dump(mode="json")))
        yield outcome

    proposals: list[Proposal] = []
    options = build_options(settings, cal, session_store, conversation_id, started, now, proposals)
    reply = ""
    after_tool = False
    proposal_event: ChatEvent | None = None
    try:
        async for event in stream_agent(prompt, options):
            match event:
                case TextDelta(text=text):
                    chunk = f"\n\n{text}" if after_tool and reply else text
                    after_tool = False
                    reply += chunk
                    yield ChatEvent(type="text", text=chunk)
                case ToolStarted(name=name):
                    after_tool = True
                    yield ChatEvent(type="status", text=TOOL_LABELS.get(name, "Working"))
    except ClaudeSDKError as error:
        yield ChatEvent(type="error", text=f"The assistant hit an error: {error}")
    finally:
        if reply:
            await repo.add_message(conversation_id, ChatMessage(role="assistant", body={"text": reply}))
        if proposals:
            proposal = proposals[-1]
            action_id = await repo.save_proposal(conversation_id, proposal)
            proposal_event = ChatEvent(type="proposal", action_id=action_id, text=proposal.summary)
            await repo.add_message(
                conversation_id, ChatMessage(role="proposal", body=proposal_event.model_dump(mode="json"))
            )
    if proposal_event:
        yield proposal_event
    yield ChatEvent(type="done")
