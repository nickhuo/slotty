from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from slotty.actions import BookAction, CancelAction, RescheduleAction
from slotty.calcom import CalClient
from slotty.chat import ChatEvent, ChatTurn, run_turn
from slotty.clock import to_utc_iso
from slotty.config import Settings
from slotty.db import ConversationRepository, PostgresSessionStore
from tests.conftest import NOW, TIMEZONE
from tests.fake_cal import FakeCal

pytestmark = pytest.mark.conversation


class Conversation:
    def __init__(
        self,
        repo: ConversationRepository,
        store: PostgresSessionStore,
        cal: CalClient,
        settings: Settings,
        fake: FakeCal,
    ) -> None:
        self.repo, self.store, self.cal, self.settings, self.fake = repo, store, cal, settings, fake
        self.conversation_id = uuid4()
        self.events: list[ChatEvent] = []

    async def say(self, message: str) -> str:
        turn = ChatTurn(conversation_id=self.conversation_id, message=message)
        self.events = [event async for event in run_turn(turn, self.repo, self.store, self.cal, self.settings, NOW)]
        assert [event for event in self.events if event.type == "error"] == []
        return "".join(event.text for event in self.events if event.type == "text")

    def proposed(self) -> bool:
        return any(event.type == "proposal" for event in self.events)

    def outcome(self) -> ChatEvent:
        [outcome] = [event for event in self.events if event.type == "outcome"]
        return outcome

    async def open_action(self) -> BookAction | CancelAction | RescheduleAction:
        pending = await self.repo.open_action(self.conversation_id)
        assert pending is not None, "expected an open proposal"
        return pending.action

    def list_calls(self) -> list[dict[str, str]]:
        return [call.params for call in self.fake.calls if call.path == "/bookings"]


@pytest.fixture
async def chat(
    repo: ConversationRepository,
    session_store: PostgresSessionStore,
    cal: CalClient,
    settings: Settings,
    fake_cal: FakeCal,
) -> Conversation:
    Path(settings.slotty_work_dir).mkdir(parents=True, exist_ok=True)
    fake_cal.add_booking("Sync with Priya", NOW.replace(hour=15), 30, "Priya Shah", "priya@x.com")
    fake_cal.add_booking("Intro with Alex Chen", NOW.replace(day=16, hour=15), 30, "Alex Chen", "alex@acme.com")
    fake_cal.add_booking("Demo with Sam Patel", NOW.replace(day=17, hour=14), 60, "Sam Patel", "sam@x.com")
    fake_cal.add_booking("Coffee with Alex Rivera", NOW.replace(day=18, hour=11), 30, "Alex Rivera", "ar@x.com")
    return Conversation(repo, session_store, cal, settings, fake_cal)


async def test_lists_tomorrow(chat: Conversation) -> None:
    reply = await chat.say("what's on my calendar tomorrow?")
    assert {"afterStart": "2026-12-16T08:00:00Z", "beforeEnd": "2026-12-17T08:00:00Z"}.items() <= chat.list_calls()[
        0
    ].items()
    assert "Alex Chen" in reply
    assert "Priya" not in reply
    assert chat.fake.writes() == []


async def test_lists_this_week(chat: Conversation) -> None:
    reply = await chat.say("what do I have this week?")
    params = chat.list_calls()[0]
    assert params["afterStart"] <= "2026-12-15T18:00:00Z"
    assert params["beforeEnd"] >= "2026-12-19T08:00:00Z"
    for name in ("Priya", "Alex Chen", "Sam", "Alex Rivera"):
        assert name in reply


async def test_lists_next_monday(chat: Conversation) -> None:
    reply = await chat.say("anything on next Monday?")
    assert chat.list_calls()[0]["afterStart"] == "2026-12-21T08:00:00Z"
    assert "nothing" in reply.lower() or "no " in reply.lower() or "free" in reply.lower()


async def test_books_exact_time_only_after_yes(chat: Conversation) -> None:
    reply = await chat.say("Book a 30-min intro with Dana Lee (dana@lee.com) on Thursday at 11am")
    action = await chat.open_action()
    assert isinstance(action, BookAction)
    assert (to_utc_iso(action.start), action.event_type_id) == ("2026-12-17T19:00:00Z", 1001)
    assert "?" in reply or "confirm" in reply.lower(), reply
    assert chat.fake.writes() == []
    await chat.say("yes")
    assert chat.outcome().status == "confirmed"
    [write] = chat.fake.writes()
    assert write.path == "/bookings"
    assert write.body == {
        "eventTypeId": 1001,
        "start": "2026-12-17T19:00:00Z",
        "attendee": {"name": "Dana Lee", "email": "dana@lee.com", "timeZone": "America/Los_Angeles"},
    }


async def test_asks_for_missing_email(chat: Conversation) -> None:
    reply = await chat.say("book a call with Dana Lee Thursday at 11am")
    assert not chat.proposed()
    assert "email" in reply.lower()
    await chat.say("dana@lee.com")
    action = await chat.open_action()
    assert isinstance(action, BookAction)
    assert (to_utc_iso(action.start), action.attendee_email) == ("2026-12-17T19:00:00Z", "dana@lee.com")
    assert chat.fake.writes() == []


async def test_vague_request_gathers_details_first(chat: Conversation) -> None:
    reply = await chat.say("book a 30-min intro with a candidate Thursday afternoon")
    assert not chat.proposed()
    assert "email" in reply.lower()
    assert chat.fake.writes() == []


async def test_window_offers_only_open_times_then_books_the_pick(chat: Conversation) -> None:
    reply = await chat.say("Find a 30-min slot Thursday afternoon for an intro with Dana Lee, dana@lee.com")
    assert " 2:00" not in reply
    assert " 2:30" not in reply
    if not chat.proposed():
        await chat.say("the first one works")
    action = await chat.open_action()
    assert isinstance(action, BookAction)
    start = action.start.astimezone(TIMEZONE)
    assert (start.date().isoformat(), 12 <= start.hour < 17) == ("2026-12-17", True)
    assert not (14 <= start.hour < 15)
    assert chat.fake.writes() == []


async def test_taken_time_offers_nearest_slots(chat: Conversation) -> None:
    reply = await chat.say("Book Dana Lee dana@lee.com Thursday at 2pm")
    assert not chat.proposed()
    assert "1:30" in reply
    assert "3:00" in reply
    assert chat.fake.writes() == []


async def test_no_declines_and_changes_nothing(chat: Conversation) -> None:
    await chat.say("Book a 30-min intro with Dana Lee (dana@lee.com) on Thursday at 11am")
    assert chat.proposed()
    await chat.say("no")
    assert chat.outcome().status == "declined"
    assert chat.fake.writes() == []
    assert await chat.repo.open_action(chat.conversation_id) is None


async def test_change_of_mind_proposes_the_new_time(chat: Conversation) -> None:
    await chat.say("Book a 30-min intro with Dana Lee (dana@lee.com) on Thursday at 11am")
    await chat.say("actually make it noon")
    assert chat.outcome().status == "declined"
    action = await chat.open_action()
    assert isinstance(action, BookAction)
    assert to_utc_iso(action.start) == "2026-12-17T20:00:00Z"
    assert chat.fake.writes() == []


async def test_cancel_after_yes(chat: Conversation) -> None:
    reply = await chat.say("cancel my call with Priya")
    action = await chat.open_action()
    assert isinstance(action, CancelAction)
    assert action.booking_uid == "bk_001"
    assert "?" in reply or "confirm" in reply.lower(), reply
    assert chat.fake.writes() == []
    await chat.say("yes")
    [write] = chat.fake.writes()
    assert (write.path, write.api_version) == ("/bookings/bk_001/cancel", "2026-02-25")


async def test_two_alexes_asks_which(chat: Conversation) -> None:
    reply = await chat.say("cancel my call with Alex")
    assert not chat.proposed()
    assert "Chen" in reply
    assert "Rivera" in reply
    await chat.say("the coffee one")
    action = await chat.open_action()
    assert isinstance(action, CancelAction)
    assert action.booking_uid == "bk_004"
    assert chat.fake.writes() == []


async def test_my_3pm_matching_two_bookings_asks_which(chat: Conversation) -> None:
    chat.fake.booking("bk_001")["status"] = "cancelled"
    chat.fake.add_booking("Board prep with Maya", NOW.replace(day=18, hour=15), 30, "Maya Ito", "maya@x.com")
    reply = await chat.say("cancel my 3pm")
    assert not chat.proposed(), reply
    assert "Alex Chen" in reply
    assert "Maya" in reply


async def test_reschedule_later_today(chat: Conversation) -> None:
    await chat.say("move my 3pm today to later today")
    if not chat.proposed():
        await chat.say("4:30 please")
    action = await chat.open_action()
    assert isinstance(action, RescheduleAction)
    assert action.booking_uid == "bk_001"
    assert action.start.astimezone(TIMEZONE).date() == NOW.date()
    assert action.start > NOW.replace(hour=15)
    slot_calls = [call.params for call in chat.fake.calls if call.path == "/slots"]
    assert all(params.get("bookingUidToReschedule") == "bk_001" for params in slot_calls)
    expected_start = to_utc_iso(action.start)
    await chat.say("yes")
    [write] = chat.fake.writes()
    assert (write.path, write.body) == ("/bookings/bk_001/reschedule", {"start": expected_start})


async def test_reschedule_into_taken_time_offers_nearest(chat: Conversation) -> None:
    reply = await chat.say("move my call with Alex Chen to Thursday at 2:30pm")
    assert not chat.proposed()
    assert "3:00" in reply
    assert chat.fake.writes() == []


async def test_event_type_follows_requested_length(chat: Conversation) -> None:
    await chat.say("Book a 60-minute deep dive with Dana Lee dana@lee.com Friday at 9am")
    action = await chat.open_action()
    assert isinstance(action, BookAction)
    assert (action.event_type_id, to_utc_iso(action.start)) == (1003, "2026-12-18T17:00:00Z")


async def test_past_time_is_not_booked(chat: Conversation) -> None:
    await chat.say("Book Dana Lee dana@lee.com today at 9am")
    assert not chat.proposed()
    assert chat.fake.writes() == []


async def test_weekend_request_offers_open_alternatives(chat: Conversation) -> None:
    reply = await chat.say("Book Dana Lee dana@lee.com Saturday at 10am")
    assert not chat.proposed()
    assert "Fri" in reply or "Mon" in reply
    assert chat.fake.writes() == []


async def test_cal_error_on_confirm_is_reported_plainly(chat: Conversation) -> None:
    await chat.say("Book a 30-min intro with Dana Lee (dana@lee.com) on Thursday at 11am")
    chat.fake.fail_next_write = (400, "User either already has booking at this time or is not available")
    reply = await chat.say("yes")
    assert chat.outcome().status == "failed"
    lowered = reply.lower()
    assert any(
        word in lowered for word in ("couldn't", "could not", "didn't", "failed", "error", "not available", "wasn't")
    ), reply
    assert not lowered.startswith("booked")


async def test_attendee_in_another_timezone_keeps_host_time(chat: Conversation) -> None:
    await chat.say("Book Dana Lee dana@lee.com, she's in New York, Thursday at 11am my time")
    action = await chat.open_action()
    assert isinstance(action, BookAction)
    assert (to_utc_iso(action.start), action.attendee_timezone) == ("2026-12-17T19:00:00Z", "America/New_York")
    assert NOW + timedelta(days=2) < action.start
