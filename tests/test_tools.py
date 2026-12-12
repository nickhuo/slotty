from datetime import timedelta
from typing import Any

import pytest

from slotty.actions import BookAction, CancelAction, RescheduleAction
from slotty.calcom import CalClient
from slotty.clock import to_utc_iso
from slotty.state import ConversationState, Preferences
from slotty.tools import TOOL_NAMES, TurnContext, build_tools
from tests.conftest import NOW, TIMEZONE
from tests.fake_cal import FakeCal


class Tools:
    def __init__(self, cal: CalClient) -> None:
        self.context = TurnContext(cal, TIMEZONE, 1001, NOW, ConversationState(), Preferences())
        self.proposals = self.context.proposals
        self.by_name = {tool.name: tool for tool in build_tools(self.context)}

    async def call(self, name: str, **args: Any) -> tuple[str, bool]:
        result = await self.by_name[name].handler(args)
        return result["content"][0]["text"], result.get("is_error", False)


@pytest.fixture
def tools(cal: CalClient) -> Tools:
    return Tools(cal)


def test_tool_names_match_the_allow_list(tools: Tools) -> None:
    assert list(tools.by_name) == TOOL_NAMES


async def test_propose_booking_records_utc_start_without_writing(tools: Tools, fake_cal: FakeCal) -> None:
    text, is_error = await tools.call(
        "propose_booking", start="2026-12-17T14:00", attendee_name="Dana Lee", attendee_email="dana@lee.com"
    )
    assert not is_error
    assert fake_cal.writes() == []
    [proposal] = tools.proposals
    assert isinstance(proposal.action, BookAction)
    assert to_utc_iso(proposal.action.start) == "2026-12-17T22:00:00Z"
    assert proposal.action.attendee_timezone == "America/Los_Angeles"
    assert proposal.summary == "Book “30 Min Meeting” with Dana Lee (dana@lee.com) on Thu, Dec 17, 2:00–2:30 PM PST?"
    assert "nothing has changed in cal.com yet" in text


async def test_propose_booking_uses_requested_event_type_length(tools: Tools) -> None:
    await tools.call(
        "propose_booking", start="2026-12-17T09:00", attendee_name="Dana", attendee_email="d@x.com", event_type_id=1003
    )
    assert tools.proposals[0].summary.endswith("on Thu, Dec 17, 9:00–10:00 AM PST?")


def offered_times(tools: Tools) -> list[str]:
    [block] = tools.context.blocks
    assert block.offer is not None
    return [slot.start.astimezone(TIMEZONE).strftime("%a %H:%M") for slot in block.offer.slots]


async def test_taken_time_shows_the_next_three_open_times_as_buttons(tools: Tools, fake_cal: FakeCal) -> None:
    fake_cal.add_booking("Demo with Sam", NOW.replace(day=17, hour=14), 60, "Sam", "sam@x.com")
    text, is_error = await tools.call(
        "propose_booking", start="2026-12-17T14:00", attendee_name="Dana", attendee_email="d@x.com"
    )
    assert not is_error
    assert tools.proposals == []
    assert text.startswith("Thu, Dec 17, 2:00 PM PST is not available, so nothing was proposed.")
    assert offered_times(tools) == ["Thu 15:00", "Fri 14:00", "Mon 14:00"]
    [block] = tools.context.blocks
    assert block.offer is not None
    assert block.offer.note == "Thu, Dec 17, 2:00 PM PST is taken. Next open times:"
    assert block.offer.defaults is None
    assert fake_cal.writes() == []


async def test_weekend_request_shows_the_next_weekday_times(tools: Tools) -> None:
    await tools.call("propose_booking", start="2026-12-19T10:00", attendee_name="D", attendee_email="d@x.com")
    assert tools.proposals == []
    assert offered_times(tools) == ["Mon 10:00", "Tue 10:00", "Wed 10:00"]


async def test_taken_reschedule_offers_new_times_for_the_same_booking(tools: Tools, fake_cal: FakeCal) -> None:
    uid = fake_cal.add_booking("Sync with Priya", NOW.replace(hour=15), 30, "Priya Shah", "priya@x.com")
    fake_cal.add_booking("Board prep", NOW.replace(day=16, hour=11), 30, "Maya Ito", "maya@x.com")
    await tools.call("propose_reschedule", booking_uid=uid, new_start="2026-12-16T11:00")
    assert tools.proposals == []
    [block] = tools.context.blocks
    assert block.offer is not None
    assert block.offer.heading == "New time for “Sync with Priya” · Wed, Dec 16 – Tue, Dec 22"
    assert offered_times(tools)[0] == "Wed 11:30"
    assert all(call.params.get("bookingUidToReschedule") == uid for call in fake_cal.calls if call.path == "/slots")


async def test_past_time_is_rejected(tools: Tools) -> None:
    text, is_error = await tools.call(
        "propose_booking", start="2026-12-15T09:00", attendee_name="D", attendee_email="d@x.com"
    )
    assert is_error
    assert "is in the past" in text


async def test_unknown_event_type_is_an_error(tools: Tools) -> None:
    text, is_error = await tools.call(
        "propose_booking", start="2026-12-17T09:00", attendee_name="D", attendee_email="d@x.com", event_type_id=42
    )
    assert is_error
    assert "No event type with id 42" in text


async def test_list_bookings_defaults_to_next_30_days_and_shows_uids(tools: Tools, fake_cal: FakeCal) -> None:
    first = fake_cal.add_booking("Intro with Alex Chen", NOW.replace(day=16, hour=15), 30, "Alex Chen", "alex@acme.com")
    second = fake_cal.add_booking("Sync with Alex Rivera", NOW.replace(day=18, hour=11), 30, "Alex Rivera", "ar@x.com")
    text, _ = await tools.call("list_bookings")
    assert f"uid {first}" in text
    assert f"uid {second}" in text
    assert "Wed, Dec 16, 3:00–3:30 PM PST | “Intro with Alex Chen” with Alex Chen (alex@acme.com)" in text
    assert fake_cal.calls[0].params["afterStart"] == "2026-12-15T08:00:00Z"
    assert fake_cal.calls[0].params["beforeEnd"] == "2027-01-15T08:00:00Z"


async def test_list_bookings_for_one_day(tools: Tools, fake_cal: FakeCal) -> None:
    text, _ = await tools.call("list_bookings", start_date="2026-12-16", end_date="2026-12-16")
    assert text.endswith("none.")
    assert fake_cal.calls[0].params["afterStart"] == "2026-12-16T08:00:00Z"
    assert fake_cal.calls[0].params["beforeEnd"] == "2026-12-17T08:00:00Z"


async def test_propose_reschedule_frees_the_original_slot(tools: Tools, fake_cal: FakeCal) -> None:
    uid = fake_cal.add_booking("Sync with Priya", NOW.replace(hour=15), 30, "Priya Shah", "priya@x.com")
    await tools.call("propose_reschedule", booking_uid=uid, new_start="2026-12-15T15:15")
    assert tools.proposals == []
    await tools.call("propose_reschedule", booking_uid=uid, new_start="2026-12-15T16:30")
    [proposal] = tools.proposals
    assert isinstance(proposal.action, RescheduleAction)
    assert to_utc_iso(proposal.action.start) == "2026-12-16T00:30:00Z"
    assert proposal.summary == (
        "Move “Sync with Priya” with Priya Shah from Tue, Dec 15, 3:00 PM PST to Tue, Dec 15, 4:30–5:00 PM PST?"
    )
    assert all(call.params.get("bookingUidToReschedule") == uid for call in fake_cal.calls if call.path == "/slots")
    assert fake_cal.writes() == []


async def test_propose_cancellation_summarizes_the_booking(tools: Tools, fake_cal: FakeCal) -> None:
    uid = fake_cal.add_booking("Intro with Alex Chen", NOW.replace(day=16, hour=15), 30, "Alex Chen", "alex@acme.com")
    await tools.call("propose_cancellation", booking_uid=uid)
    [proposal] = tools.proposals
    assert proposal.action == CancelAction(booking_uid=uid, reason="Cancelled by the host")
    assert proposal.summary == "Cancel “Intro with Alex Chen” with Alex Chen on Wed, Dec 16, 3:00–3:30 PM PST?"


async def test_cancelled_booking_cannot_be_proposed_again(tools: Tools, fake_cal: FakeCal) -> None:
    uid = fake_cal.add_booking("Old", NOW + timedelta(days=1), 30, "A", "a@x.com")
    fake_cal.booking(uid)["status"] = "cancelled"
    text, is_error = await tools.call("propose_cancellation", booking_uid=uid)
    assert is_error
    assert "already cancelled" in text


async def test_api_errors_surface_as_tool_errors(tools: Tools) -> None:
    text, is_error = await tools.call("propose_cancellation", booking_uid="bk_missing")
    assert is_error
    assert text == "Error: cal.com returned HTTP 404: Booking bk_missing not found"


async def test_second_proposal_in_a_turn_says_it_replaces_the_first(tools: Tools) -> None:
    await tools.call("propose_booking", start="2026-12-17T09:00", attendee_name="D", attendee_email="d@x.com")
    text, _ = await tools.call("propose_booking", start="2026-12-17T10:00", attendee_name="D", attendee_email="d@x.com")
    assert len(tools.proposals) == 2
    assert "replaces the earlier proposal" in text
