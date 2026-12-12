from collections.abc import AsyncIterator
from uuid import UUID

import pytest
from claude_agent_sdk import ClaudeAgentOptions

from slotty.actions import book_proposal, is_explicit_yes
from slotty.agent import AgentEvent, TextDelta, TextRetracted, ToolStarted
from slotty.ui import ChatEvent
from tests.conftest import NOW, TIMEZONE
from tests.scripted import Harness

BOOKING = book_proposal(
    1001,
    "30 Min Meeting",
    30,
    NOW.replace(day=17, hour=14),
    None,
    [],
    TIMEZONE,
)


async def propose_booking(harness: Harness) -> UUID:
    events = await harness.say(
        "book Dana Thursday 2pm",
        (
            "propose_booking",
            {"start": "2026-12-17T14:00", "attendee_name": "Dana Lee", "attendee_email": "dana@lee.com"},
        ),
    )
    [proposal] = [event for event in events if event.type == "proposal"]
    assert proposal.action_id is not None
    return proposal.action_id


@pytest.mark.parametrize("reply", ["yes", "Yes!", "  ok ", "go ahead", "Yes, do it.", "sounds good", "confirm"])
def test_explicit_yes(reply: str) -> None:
    assert is_explicit_yes(reply)


@pytest.mark.parametrize("reply", ["yes but make it 3pm", "no", "maybe", "what time was that?", "yesterday", ""])
def test_anything_else_is_not_a_yes(reply: str) -> None:
    assert not is_explicit_yes(reply)


async def test_proposal_is_stored_with_a_card_and_nothing_is_written(harness: Harness) -> None:
    action_id = await propose_booking(harness)
    open_action = await harness.repo.open_action(harness.conversation_id)
    assert open_action is not None
    assert open_action.id == action_id
    card = harness.proposal().card
    assert card is not None
    assert (card.kind, card.title, card.who, card.when, card.duration_minutes, card.button) == (
        "book",
        "30 Min Meeting",
        "Dana Lee (dana@lee.com)",
        "Thu, Dec 17, 2:00–2:30 PM PST",
        30,
        "Book",
    )
    assert harness.writes() == []


async def test_typed_yes_executes_once_without_another_model_turn(harness: Harness) -> None:
    await propose_booking(harness)
    events = await harness.say("yes")
    [outcome] = [event for event in events if event.type == "outcome"]
    assert outcome.status == "confirmed"
    assert outcome.text.startswith(
        "Booked “30 Min Meeting between Nick and Dana Lee” for Thu, Dec 17, 2:00–2:30 PM PST"
    )
    [write] = harness.writes()
    assert write.body == {
        "eventTypeId": 1001,
        "start": "2026-12-17T22:00:00Z",
        "attendee": {"name": "Dana Lee", "email": "dana@lee.com", "timeZone": "America/Los_Angeles"},
    }
    assert len(harness.agent.prompts) == 1
    assert await harness.repo.open_action(harness.conversation_id) is None
    await harness.say("yes")
    assert len(harness.writes()) == 1
    assert harness.agent.prompts[-1].startswith("[Slotty] Since your last reply:\n")
    assert "cal.com accepted it: Booked" in harness.agent.prompts[-1]
    assert harness.agent.prompts[-1].endswith("\n\nyes")


async def test_confirm_button_executes(harness: Harness) -> None:
    action_id = await propose_booking(harness)
    events = await harness.turn(decision="confirm", action_id=action_id)
    assert [event.status for event in events if event.type == "outcome"] == ["confirmed"]
    assert len(harness.writes()) == 1


async def test_other_reply_declines_and_passes_it_to_the_agent(harness: Harness) -> None:
    await propose_booking(harness)
    events = await harness.say("actually make it 3pm")
    assert [event.status for event in events if event.type == "outcome"] == ["declined"]
    assert harness.writes() == []
    assert "did not confirm" in harness.agent.prompts[-1]
    assert harness.agent.prompts[-1].endswith("The user's reply: actually make it 3pm")


async def test_not_now_button_declines_without_a_model_turn(harness: Harness) -> None:
    action_id = await propose_booking(harness)
    events = await harness.turn(decision="decline", action_id=action_id)
    assert [event.status for event in events if event.type == "outcome"] == ["declined"]
    assert harness.writes() == []
    assert len(harness.agent.prompts) == 1
    assert await harness.repo.open_action(harness.conversation_id) is None


async def test_stale_confirm_button_changes_nothing(harness: Harness) -> None:
    first = await propose_booking(harness)
    await propose_booking(harness)
    events = await harness.turn(decision="confirm", action_id=first)
    assert events[0] == ChatEvent(type="error", text="That request is no longer open, so nothing was changed.")
    assert harness.writes() == []


async def test_cal_error_on_confirm_is_reported_as_failure(harness: Harness) -> None:
    await propose_booking(harness)
    harness.fake.fail_next_write = (400, "User either already has booking at this time or is not available")
    events = await harness.say("yes")
    [outcome] = [event for event in events if event.type == "outcome"]
    assert outcome.status == "failed"
    assert outcome.text == (
        "cal.com returned HTTP 400: User either already has booking at this time or is not available"
    )
    assert "cal.com rejected it" in (await harness.state()).notes[-1]


async def test_yes_without_open_proposal_goes_to_the_agent(harness: Harness) -> None:
    events = await harness.say("yes")
    assert [event.type for event in events] == ["status", "text", "done"]
    assert harness.agent.prompts == ["yes"]
    assert harness.writes() == []


async def test_history_keeps_user_assistant_proposal_and_outcome(harness: Harness) -> None:
    await propose_booking(harness)
    await harness.say("yes")
    roles = [message.role for message in await harness.repo.messages(harness.conversation_id)]
    assert roles == ["user", "proposal", "user", "outcome"]


async def test_narration_before_a_tool_is_retracted_and_not_saved(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def narrating(prompt: str, options: ClaudeAgentOptions) -> AsyncIterator[AgentEvent]:
        yield TextDelta("Let me check")
        yield TextRetracted()
        yield ToolStarted("list_bookings")
        yield TextDelta("You're ")
        yield TextDelta("free.")

    monkeypatch.setattr("slotty.chat.stream_agent", narrating)
    events = await harness.say("am I free?")
    assert [(event.type, event.text) for event in events] == [
        ("status", "Reading your request"),
        ("text", "Let me check"),
        ("retract", ""),
        ("status", "Checking your bookings"),
        ("text", "You're "),
        ("text", "free."),
        ("done", ""),
    ]
    messages = await harness.repo.messages(harness.conversation_id)
    assert messages[-1].body == {"text": "You're free."}


def test_book_proposal_without_attendee_asks_on_the_card() -> None:
    assert BOOKING.card.needs_attendee
    assert BOOKING.summary == "Book “30 Min Meeting” on Thu, Dec 17, 2:00–2:30 PM PST?"


async def test_text_after_buttons_or_a_card_is_dropped(harness: Harness) -> None:
    events = await harness.say("find time with dana@lee.com", ("offer_slots", {"attendee_email": "dana@lee.com"}))
    assert [event.type for event in events] == ["status", "status", "offer", "done"]
    assert [message.role for message in await harness.repo.messages(harness.conversation_id)] == ["user", "offer"]
