from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from uuid import UUID, uuid4

import pytest
from claude_agent_sdk import ClaudeAgentOptions

import slotty.chat
from slotty.actions import BookAction, Proposal, is_explicit_yes
from slotty.agent import AgentEvent, TextDelta, ToolStarted
from slotty.calcom import CalClient
from slotty.chat import ChatEvent, ChatTurn, run_turn
from slotty.config import Settings
from slotty.db import ConversationRepository, PostgresSessionStore
from tests.conftest import NOW
from tests.fake_cal import FakeCal

BOOKING = Proposal(
    action=BookAction(
        event_type_id=1001,
        start=NOW.replace(day=17, hour=14),
        attendee_name="Dana Lee",
        attendee_email="dana@lee.com",
        attendee_timezone="America/Los_Angeles",
    ),
    summary="Book “30 Min Meeting” with Dana Lee (dana@lee.com) on Thu, Dec 17, 2:00–2:30 PM PST?",
)


@dataclass
class ScriptedAgent:
    prompts: list[str] = field(default_factory=list)
    propose: Proposal | None = None
    proposals: list[Proposal] = field(default_factory=list)

    def build_options(self, *args: object) -> ClaudeAgentOptions:
        proposals = args[-1]
        assert isinstance(proposals, list)
        self.proposals = proposals
        return ClaudeAgentOptions()

    async def stream(self, prompt: str, options: ClaudeAgentOptions) -> AsyncIterator[AgentEvent]:
        self.prompts.append(prompt)
        yield ToolStarted("list_bookings")
        if self.propose:
            self.proposals.append(self.propose)
            self.propose = None
        yield TextDelta("Done.")


@dataclass
class Harness:
    agent: ScriptedAgent
    repo: ConversationRepository
    store: PostgresSessionStore
    cal: CalClient
    settings: Settings
    fake: FakeCal
    conversation_id: UUID = field(default_factory=uuid4)

    async def send(
        self, message: str | None = None, decision: str | None = None, action_id: UUID | None = None
    ) -> list[ChatEvent]:
        turn = ChatTurn.model_validate(
            {"conversation_id": self.conversation_id, "message": message, "decision": decision, "action_id": action_id}
        )
        return [event async for event in run_turn(turn, self.repo, self.store, self.cal, self.settings, NOW)]

    async def propose_booking(self) -> UUID:
        self.agent.propose = BOOKING
        events = await self.send("book Dana Thursday 2pm")
        [proposal] = [event for event in events if event.type == "proposal"]
        assert proposal.action_id is not None
        return proposal.action_id


@pytest.fixture
def harness(
    monkeypatch: pytest.MonkeyPatch,
    repo: ConversationRepository,
    session_store: PostgresSessionStore,
    cal: CalClient,
    settings: Settings,
    fake_cal: FakeCal,
) -> Harness:
    agent = ScriptedAgent()
    monkeypatch.setattr(slotty.chat, "build_options", agent.build_options)
    monkeypatch.setattr(slotty.chat, "stream_agent", agent.stream)
    return Harness(agent, repo, session_store, cal, settings, fake_cal)


@pytest.mark.parametrize("reply", ["yes", "Yes!", "  ok ", "go ahead", "Yes, do it.", "sounds good", "confirm"])
def test_explicit_yes(reply: str) -> None:
    assert is_explicit_yes(reply)


@pytest.mark.parametrize("reply", ["yes but make it 3pm", "no", "maybe", "what time was that?", "yesterday", ""])
def test_anything_else_is_not_a_yes(reply: str) -> None:
    assert not is_explicit_yes(reply)


async def test_proposal_is_stored_and_nothing_is_written(harness: Harness) -> None:
    action_id = await harness.propose_booking()
    open_action = await harness.repo.open_action(harness.conversation_id)
    assert open_action is not None
    assert open_action.id == action_id
    assert harness.fake.writes() == []


async def test_typed_yes_executes_once_and_reports_cal_result_to_agent(harness: Harness) -> None:
    await harness.propose_booking()
    events = await harness.send("yes")
    [outcome] = [event for event in events if event.type == "outcome"]
    assert outcome.status == "confirmed"
    assert outcome.text.startswith(
        "Booked “30 Min Meeting between Nick and Dana Lee” for Thu, Dec 17, 2:00–2:30 PM PST"
    )
    [write] = harness.fake.writes()
    assert write.body == {
        "eventTypeId": 1001,
        "start": "2026-12-17T22:00:00Z",
        "attendee": {"name": "Dana Lee", "email": "dana@lee.com", "timeZone": "America/Los_Angeles"},
    }
    assert harness.agent.prompts[-1].startswith("[Slotty] The user confirmed: Book “30 Min Meeting”")
    assert "cal.com accepted it" in harness.agent.prompts[-1]
    assert await harness.repo.open_action(harness.conversation_id) is None
    await harness.send("yes")
    assert len(harness.fake.writes()) == 1


async def test_confirm_button_executes(harness: Harness) -> None:
    action_id = await harness.propose_booking()
    events = await harness.send(decision="confirm", action_id=action_id)
    assert [event.status for event in events if event.type == "outcome"] == ["confirmed"]
    assert len(harness.fake.writes()) == 1


async def test_other_reply_declines_and_passes_it_to_the_agent(harness: Harness) -> None:
    await harness.propose_booking()
    events = await harness.send("actually make it 3pm")
    assert [event.status for event in events if event.type == "outcome"] == ["declined"]
    assert harness.fake.writes() == []
    assert "did not confirm" in harness.agent.prompts[-1]
    assert harness.agent.prompts[-1].endswith("The user's reply: actually make it 3pm")


async def test_cancel_button_declines(harness: Harness) -> None:
    action_id = await harness.propose_booking()
    await harness.send(decision="decline", action_id=action_id)
    assert harness.fake.writes() == []
    assert await harness.repo.open_action(harness.conversation_id) is None


async def test_stale_confirm_button_changes_nothing(harness: Harness) -> None:
    first = await harness.propose_booking()
    await harness.propose_booking()
    events = await harness.send(decision="confirm", action_id=first)
    assert events[0] == ChatEvent(type="error", text="That request is no longer open, so nothing was changed.")
    assert harness.fake.writes() == []


async def test_cal_error_on_confirm_is_reported_as_failure(harness: Harness) -> None:
    await harness.propose_booking()
    harness.fake.fail_next_write = (400, "User either already has booking at this time or is not available")
    events = await harness.send("yes")
    [outcome] = [event for event in events if event.type == "outcome"]
    assert outcome.status == "failed"
    assert outcome.text == (
        "cal.com returned HTTP 400: User either already has booking at this time or is not available"
    )
    assert "cal.com rejected it" in harness.agent.prompts[-1]


async def test_yes_without_open_proposal_goes_to_the_agent(harness: Harness) -> None:
    events = await harness.send("yes")
    assert [event.type for event in events] == ["status", "text", "done"]
    assert harness.agent.prompts == ["yes"]
    assert harness.fake.writes() == []


async def test_history_keeps_user_assistant_proposal_and_outcome(harness: Harness) -> None:
    await harness.propose_booking()
    await harness.send("yes")
    roles = [message.role for message in await harness.repo.messages(harness.conversation_id)]
    assert roles == ["user", "assistant", "proposal", "user", "outcome", "assistant"]
