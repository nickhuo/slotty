from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from claude_agent_sdk import ClaudeAgentOptions, SessionStore

from slotty.agent import AgentEvent, TextDelta, ToolFinished, ToolStarted, describe_state
from slotty.calcom import CalClient
from slotty.chat import ChatTurn, run_turn
from slotty.config import Settings
from slotty.db import ConversationRepository, PostgresSessionStore
from slotty.gmail import GmailAuth
from slotty.state import ConversationState
from slotty.tools import TurnContext, build_tools
from slotty.ui import ChatEvent, OfferView
from tests.fake_cal import FakeCal, RecordedCall

ToolCall = tuple[str, dict[str, Any]]


@dataclass
class ScriptedAgent:
    planned: list[ToolCall] = field(default_factory=list)
    reply: str = "Done."
    prompts: list[str] = field(default_factory=list)
    states: list[str] = field(default_factory=list)
    gmail_tokens: list[str | None] = field(default_factory=list)
    calls: list[ToolCall] = field(default_factory=list)
    results: list[str] = field(default_factory=list)
    context: TurnContext | None = None

    def build_options(
        self,
        settings: Settings,
        session_store: SessionStore,
        conversation_id: UUID,
        resume: bool,
        context: TurnContext,
        gmail_token: str | None,
    ) -> ClaudeAgentOptions:
        self.context = context
        self.gmail_tokens.append(gmail_token)
        self.states.append(describe_state(context))
        return ClaudeAgentOptions()

    async def stream(self, prompt: str, options: ClaudeAgentOptions) -> AsyncIterator[AgentEvent]:
        assert self.context is not None
        self.prompts.append(prompt)
        tools = {tool.name: tool for tool in build_tools(self.context)}
        planned, self.planned = self.planned, []
        for name, args in planned:
            yield ToolStarted(name)
            result = await tools[name].handler(args)
            self.calls.append((name, args))
            self.results.append(result["content"][0]["text"])
            yield ToolFinished()
        yield TextDelta(self.reply)


@dataclass
class Harness:
    agent: ScriptedAgent
    repo: ConversationRepository
    store: PostgresSessionStore
    cal: CalClient
    settings: Settings
    fake: FakeCal
    now: datetime
    gmail: GmailAuth | None = None
    conversation_id: UUID = field(default_factory=uuid4)
    events: list[ChatEvent] = field(default_factory=list)
    latest: dict[str, ChatEvent] = field(default_factory=dict)

    async def turn(self, **fields: Any) -> list[ChatEvent]:
        turn = ChatTurn.model_validate({"conversation_id": self.conversation_id} | fields)
        self.events = [
            event
            async for event in run_turn(turn, self.repo, self.store, self.cal, self.settings, self.gmail, self.now)
        ]
        self.latest |= {event.type: event for event in self.events}
        return self.events

    async def say(self, message: str, *calls: ToolCall) -> list[ChatEvent]:
        self.agent.planned = list(calls)
        return await self.turn(message=message)

    def of_type(self, kind: str) -> list[ChatEvent]:
        return [event for event in self.events if event.type == kind]

    def offer(self) -> OfferView:
        offer = self.latest["offer"].offer
        assert offer is not None
        return offer

    def proposal(self) -> ChatEvent:
        return self.latest["proposal"]

    def outcome(self) -> ChatEvent:
        [event] = self.of_type("outcome")
        return event

    async def tap_slot(self, index: int) -> list[ChatEvent]:
        offer = self.offer()
        return await self.turn(pick={"kind": "slot", "offer_id": offer.offer_id, "start": offer.slots[index].start})

    async def tap_confirm(self, attendee: dict[str, str] | None = None) -> list[ChatEvent]:
        proposal = self.proposal()
        return await self.turn(decision="confirm", action_id=proposal.action_id, attendee=attendee)

    async def tap_booking(self, uid: str, intent: str) -> list[ChatEvent]:
        return await self.turn(pick={"kind": "booking", "booking_uid": uid, "intent": intent})

    async def tap_undo(self) -> list[ChatEvent]:
        undo = self.outcome().undo
        assert undo is not None
        return await self.turn(pick={"kind": "undo", "undo_id": undo.undo_id})

    async def state(self) -> ConversationState:
        return await self.repo.state(self.conversation_id)

    def writes(self) -> list[RecordedCall]:
        return self.fake.writes()

    def slot_calls(self) -> list[dict[str, str]]:
        return [call.params for call in self.fake.calls if call.path == "/slots"]
