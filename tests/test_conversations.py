from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from slotty.actions import BookAction, CancelAction, RescheduleAction
from slotty.calcom import CalClient
from slotty.chat import ChatTurn, run_turn
from slotty.clock import to_utc_iso
from slotty.config import Settings
from slotty.db import ConversationRepository, PostgresSessionStore
from slotty.ui import ChatEvent, OfferView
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

    async def turn(self, **fields: Any) -> str:
        turn = ChatTurn.model_validate({"conversation_id": self.conversation_id} | fields)
        self.events = [event async for event in run_turn(turn, self.repo, self.store, self.cal, self.settings, NOW)]
        assert [event for event in self.events if event.type == "error"] == []
        return "".join(event.text for event in self.events if event.type == "text")

    async def say(self, message: str) -> str:
        return await self.turn(message=message)

    def of_type(self, kind: str) -> list[ChatEvent]:
        return [event for event in self.events if event.type == kind]

    def offer(self) -> OfferView:
        [event] = self.of_type("offer")
        assert event.offer is not None
        return event.offer

    def proposed(self) -> bool:
        return bool(self.of_type("proposal"))

    def outcome(self) -> ChatEvent:
        [outcome] = self.of_type("outcome")
        return outcome

    async def tap_slot(self, index: int) -> None:
        offer = self.offer()
        await self.turn(pick={"kind": "slot", "offer_id": offer.offer_id, "start": offer.slots[index].start})

    async def tap_confirm(self) -> None:
        [proposal] = self.of_type("proposal")
        await self.turn(decision="confirm", action_id=proposal.action_id)

    async def open_action(self) -> BookAction | CancelAction | RescheduleAction:
        pending = await self.repo.open_action(self.conversation_id)
        assert pending is not None, "expected an open proposal"
        return pending.action

    def list_calls(self) -> list[dict[str, str]]:
        return [call.params for call in self.fake.calls if call.path == "/bookings" and call.method == "GET"]

    def slot_calls(self) -> list[dict[str, str]]:
        return [call.params for call in self.fake.calls if call.path == "/slots"]

    def local_slots(self) -> list[tuple[str, int]]:
        return [
            (slot.start.astimezone(TIMEZONE).date().isoformat(), slot.start.astimezone(TIMEZONE).hour)
            for slot in self.offer().slots
        ]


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


async def test_demo_scenario(chat: Conversation) -> None:
    chat.fake.booking("bk_004")["status"] = "cancelled"
    await chat.say("find 30 min with Alex next week, afternoons")
    assert not chat.proposed()
    assert chat.slot_calls()[-1]["start"] == "2026-12-21T08:00:00Z"
    assert chat.slot_calls()[-1]["end"] == "2026-12-26T08:00:00Z"
    slots = chat.local_slots()
    assert len(slots) == 3
    assert len({day for day, _ in slots}) == 3
    assert all(12 <= hour < 18 for _, hour in slots)
    assert "Alex Chen" in chat.offer().heading
    assert chat.fake.writes() == []

    await chat.tap_slot(0)
    await chat.tap_confirm()
    [booking] = chat.fake.writes()
    assert booking.body is not None
    assert booking.body["attendee"] == {"name": "Alex Chen", "email": "alex@acme.com", "timeZone": "America/New_York"}

    await chat.say("move it to Thursday")
    new_uid = (await chat.repo.state(chat.conversation_id)).last_booking
    assert new_uid is not None
    assert chat.slot_calls()[-1]["bookingUidToReschedule"] == new_uid.uid
    assert {day for day, _ in chat.local_slots()} == {"2026-12-24"}
    await chat.tap_slot(0)
    await chat.tap_confirm()
    _, move = chat.fake.writes()
    assert move.path == f"/bookings/{new_uid.uid}/reschedule"


async def test_follow_up_edits_refine_the_offer(chat: Conversation) -> None:
    await chat.say("find 30 min with dana@lee.com next week, afternoons")
    first = chat.local_slots()
    await chat.say("later")
    later = chat.local_slots()
    assert min(hour for _, hour in later) > max(hour for _, hour in first)
    await chat.say("Thursday instead")
    assert {day for day, _ in chat.local_slots()} == {"2026-12-24"}
    await chat.say("make it 45 min")
    assert chat.slot_calls()[-1]["eventTypeId"] == "1002"
    assert chat.offer().heading.startswith("45 min with dana")
    assert chat.fake.writes() == []


async def test_next_friday_means_friday_of_next_week(chat: Conversation) -> None:
    await chat.say("find 30 min with dana@lee.com next Friday")
    assert {day for day, _ in chat.local_slots()} == {"2026-12-25"}
    assert "Fri, Dec 25" in chat.offer().heading


async def test_tomorrow_afternoon(chat: Conversation) -> None:
    await chat.say("grab 30 min with dana@lee.com tomorrow afternoon")
    slots = chat.local_slots()
    assert {day for day, _ in slots} == {"2026-12-16"}
    assert all(12 <= hour < 18 for _, hour in slots)
    taken = NOW.replace(day=16, hour=15)
    assert all(slot.start != taken for slot in chat.offer().slots)


async def test_lists_tomorrow_as_a_timeline(chat: Conversation) -> None:
    await chat.say("what's on tomorrow?")
    assert {"afterStart": "2026-12-16T08:00:00Z", "beforeEnd": "2026-12-17T08:00:00Z"}.items() <= chat.list_calls()[
        -1
    ].items()
    [agenda] = chat.of_type("agenda")
    assert agenda.agenda is not None
    assert [row.title for row in agenda.agenda.rows] == ["Intro with Alex Chen"]
    assert chat.fake.writes() == []


async def test_books_exact_time_only_after_confirm(chat: Conversation) -> None:
    await chat.say("Book a 30-min intro with Dana Lee (dana@lee.com) on Thursday at 11am")
    action = await chat.open_action()
    assert isinstance(action, BookAction)
    assert (to_utc_iso(action.start), action.event_type_id) == ("2026-12-17T19:00:00Z", 1001)
    assert chat.fake.writes() == []
    await chat.tap_confirm()
    assert chat.outcome().status == "confirmed"
    [write] = chat.fake.writes()
    assert write.body == {
        "eventTypeId": 1001,
        "start": "2026-12-17T19:00:00Z",
        "attendee": {"name": "Dana Lee", "email": "dana@lee.com", "timeZone": "America/Los_Angeles"},
    }


async def test_missing_email_is_asked_on_the_card(chat: Conversation) -> None:
    await chat.say("book a call with Dana Lee Thursday at 11am")
    [proposal] = chat.of_type("proposal")
    assert proposal.card is not None
    assert proposal.card.needs_attendee
    assert chat.fake.writes() == []


async def test_taken_time_shows_other_times(chat: Conversation) -> None:
    reply = await chat.say("Book Dana Lee dana@lee.com Thursday at 2pm")
    assert not chat.proposed()
    offered = (
        [slot.start.astimezone(TIMEZONE).strftime("%-I:%M") for slot in chat.offer().slots]
        if chat.of_type("offer")
        else []
    )
    assert offered or ("1:30" in reply and "3:00" in reply), reply
    assert "2:00" not in offered
    assert chat.fake.writes() == []


async def test_no_declines_and_changes_nothing(chat: Conversation) -> None:
    await chat.say("Book a 30-min intro with Dana Lee (dana@lee.com) on Thursday at 11am")
    assert chat.proposed()
    await chat.say("no")
    assert chat.outcome().status == "declined"
    assert chat.fake.writes() == []
    assert await chat.repo.open_action(chat.conversation_id) is None


async def test_cancel_after_confirm(chat: Conversation) -> None:
    await chat.say("cancel my call with Priya")
    action = await chat.open_action()
    assert isinstance(action, CancelAction)
    assert action.booking_uid == "bk_001"
    assert chat.fake.writes() == []
    await chat.tap_confirm()
    [write] = chat.fake.writes()
    assert (write.path, write.api_version) == ("/bookings/bk_001/cancel", "2026-02-25")
    assert chat.outcome().undo is not None


async def test_two_alexes_become_buttons(chat: Conversation) -> None:
    await chat.say("cancel my call with Alex")
    assert not chat.proposed()
    [choice] = chat.of_type("choice")
    assert choice.choice is not None
    assert {row.uid for row in choice.choice.rows} == {"bk_002", "bk_004"}
    await chat.turn(pick={"kind": "booking", "booking_uid": "bk_004", "intent": "cancel"})
    action = await chat.open_action()
    assert isinstance(action, CancelAction)
    assert action.booking_uid == "bk_004"
    assert chat.fake.writes() == []


async def test_my_3pm_matching_two_bookings_becomes_buttons(chat: Conversation) -> None:
    chat.fake.booking("bk_001")["status"] = "cancelled"
    chat.fake.add_booking("Board prep with Maya", NOW.replace(day=18, hour=15), 30, "Maya Ito", "maya@x.com")
    await chat.say("cancel my 3pm")
    assert not chat.proposed()
    [choice] = chat.of_type("choice")
    assert choice.choice is not None
    assert {row.title for row in choice.choice.rows} == {"Intro with Alex Chen", "Board prep with Maya"}


async def test_reschedule_exact_time_uses_reschedule(chat: Conversation) -> None:
    await chat.say("move my 3pm today to 4:30pm today")
    action = await chat.open_action()
    assert isinstance(action, RescheduleAction)
    assert action.booking_uid == "bk_001"
    assert to_utc_iso(action.start) == "2026-12-16T00:30:00Z"
    await chat.tap_confirm()
    [write] = chat.fake.writes()
    assert (write.path, write.body) == ("/bookings/bk_001/reschedule", {"start": "2026-12-16T00:30:00Z"})


async def test_event_type_follows_requested_length(chat: Conversation) -> None:
    await chat.say("Book a 60-minute deep dive with Dana Lee dana@lee.com Friday at 9am")
    action = await chat.open_action()
    assert isinstance(action, BookAction)
    assert (action.event_type_id, to_utc_iso(action.start)) == (1003, "2026-12-18T17:00:00Z")


async def test_past_time_is_not_booked(chat: Conversation) -> None:
    await chat.say("Book Dana Lee dana@lee.com today at 9am")
    assert not chat.proposed()
    assert chat.fake.writes() == []


async def test_saves_preferences(chat: Conversation) -> None:
    await chat.say("I never take meetings before 10am, and keep 15 minutes between meetings")
    preferences = await chat.repo.preferences()
    assert (preferences.earliest_start, preferences.buffer_minutes) == (NOW.replace(hour=10).time(), 15)


async def test_attendee_in_another_timezone_keeps_host_time(chat: Conversation) -> None:
    await chat.say("Book Dana Lee dana@lee.com, she's in New York, Thursday at 11am my time")
    action = await chat.open_action()
    assert isinstance(action, BookAction)
    assert (to_utc_iso(action.start), action.attendee_timezone) == ("2026-12-17T19:00:00Z", "America/New_York")
    assert NOW + timedelta(days=2) < action.start
