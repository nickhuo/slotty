from datetime import timedelta

from slotty.clock import calendar_context
from slotty.state import Preferences
from tests.conftest import NOW, TIMEZONE
from tests.scripted import Harness

NEXT_WEEK_AFTERNOONS = {
    "attendee_name": "Alex",
    "duration_minutes": 30,
    "start_date": "2026-12-21",
    "end_date": "2026-12-25",
    "time_of_day": "afternoon",
}


def add_alex_chen(harness: Harness) -> None:
    harness.fake.add_booking("Coffee with Alex Chen", NOW - timedelta(days=10), 30, "Alex Chen", "alex@acme.com")


def times(harness: Harness) -> list[tuple[str, str]]:
    return [(slot.day, slot.clock) for slot in harness.offer().slots]


async def test_demo_find_tap_book_then_move_it_to_thursday(harness: Harness) -> None:
    add_alex_chen(harness)
    await harness.say("find 30 min with Alex next week, afternoons", ("offer_slots", NEXT_WEEK_AFTERNOONS))
    offer = harness.offer()
    assert times(harness) == [
        ("Mon, Dec 21", "2:00 PM PST"),
        ("Tue, Dec 22", "2:00 PM PST"),
        ("Wed, Dec 23", "2:00 PM PST"),
    ]
    assert offer.heading == "30 min with Alex Chen · Mon, Dec 21 – Fri, Dec 25 · afternoons · times in PST"
    assert offer.defaults is None
    assert offer.copy_text is not None
    assert offer.copy_text.splitlines() == [
        "Hi Alex,",
        "Would any of these work for a 30-min call?",
        "- Mon, Dec 21, 2:00 PM PST (5:00 PM EST for you)",
        "- Tue, Dec 22, 2:00 PM PST (5:00 PM EST for you)",
        "- Wed, Dec 23, 2:00 PM PST (5:00 PM EST for you)",
        "Happy to find another time if none of these fit.",
    ]
    [slots_call] = harness.slot_calls()
    assert slots_call == {
        "eventTypeId": "1001",
        "start": "2026-12-21T08:00:00Z",
        "end": "2026-12-26T08:00:00Z",
        "timeZone": "America/Los_Angeles",
    }
    assert [status.text for status in harness.of_type("status")] == ["Reading your request", "Checking your open times"]
    assert harness.writes() == []

    await harness.tap_slot(0)
    card = harness.proposal().card
    assert card is not None
    assert (card.kind, card.title, card.who, card.when, card.duration_minutes, card.button) == (
        "book",
        "30 Min Meeting",
        "Alex Chen (alex@acme.com)",
        "Mon, Dec 21, 2:00–2:30 PM PST",
        30,
        "Book",
    )
    assert len(harness.agent.prompts) == 1
    assert harness.writes() == []

    calls_before = len(harness.fake.calls)
    await harness.tap_confirm()
    recheck = harness.fake.calls[calls_before]
    assert (recheck.method, recheck.path, recheck.params["start"]) == ("GET", "/slots", "2026-12-21T22:00:00Z")
    [write] = harness.writes()
    assert (write.path, write.body) == (
        "/bookings",
        {
            "eventTypeId": 1001,
            "start": "2026-12-21T22:00:00Z",
            "attendee": {"name": "Alex Chen", "email": "alex@acme.com", "timeZone": "America/New_York"},
        },
    )
    assert harness.outcome().status == "confirmed"
    assert harness.outcome().undo is None
    booked = (await harness.state()).last_booking
    assert booked is not None

    await harness.say("move it to Thursday", ("offer_slots", {"booking_uid": booked.uid, "start_date": "2026-12-24"}))
    assert (
        f"Last booked or moved: “{booked.title}” with Alex Chen, Mon, Dec 21, 2:00–2:30 PM PST "
        f"(booking_uid {booked.uid})."
    ) in harness.agent.states[-1]
    assert harness.offer().heading == f"New time for “{booked.title}” · Thu, Dec 24 · times in PST"
    assert times(harness) == [
        ("Thu, Dec 24", "1:00 PM PST"),
        ("Thu, Dec 24", "2:00 PM PST"),
        ("Thu, Dec 24", "3:00 PM PST"),
    ]
    assert harness.slot_calls()[-1]["bookingUidToReschedule"] == booked.uid

    await harness.tap_slot(1)
    card = harness.proposal().card
    assert card is not None
    assert (card.kind, card.when, card.previous, card.button) == (
        "reschedule",
        "Thu, Dec 24, 2:00–2:30 PM PST",
        "Mon, Dec 21, 2:00 PM PST",
        "Move",
    )
    assert len(harness.writes()) == 1

    await harness.tap_confirm()
    _, move = harness.writes()
    assert (move.path, move.body) == (f"/bookings/{booked.uid}/reschedule", {"start": "2026-12-24T22:00:00Z"})
    assert not any(call.path.endswith("/cancel") for call in harness.writes())
    undo = harness.outcome().undo
    assert undo is not None
    assert undo.label == "Undo (back to Mon, Dec 21, 2:00 PM PST)"

    moved = (await harness.state()).last_booking
    assert moved is not None
    await harness.tap_undo()
    back = harness.writes()[-1]
    assert (back.path, back.body) == (f"/bookings/{moved.uid}/reschedule", {"start": "2026-12-21T22:00:00Z"})
    [undone] = harness.of_type("undone")
    assert undone.status == "confirmed"


async def test_follow_up_edits_change_the_offer_without_restating(harness: Harness) -> None:
    add_alex_chen(harness)
    await harness.say("find 30 min with Alex next week, afternoons", ("offer_slots", NEXT_WEEK_AFTERNOONS))

    await harness.say("later", ("offer_slots", {"refine": True, "shift": "later"}))
    assert times(harness) == [
        ("Mon, Dec 21", "3:00 PM PST"),
        ("Tue, Dec 22", "3:00 PM PST"),
        ("Wed, Dec 23", "3:00 PM PST"),
    ]
    assert harness.offer().heading.startswith("30 min with Alex Chen · Mon, Dec 21 – Fri, Dec 25")

    await harness.say("earlier", ("offer_slots", {"refine": True, "shift": "earlier"}))
    assert times(harness) == [
        ("Mon, Dec 21", "2:00 PM PST"),
        ("Tue, Dec 22", "2:00 PM PST"),
        ("Wed, Dec 23", "2:00 PM PST"),
    ]

    await harness.say("Thursday instead", ("offer_slots", {"refine": True, "start_date": "2026-12-24"}))
    assert times(harness) == [
        ("Thu, Dec 24", "1:00 PM PST"),
        ("Thu, Dec 24", "2:00 PM PST"),
        ("Thu, Dec 24", "3:00 PM PST"),
    ]
    assert harness.offer().heading == "30 min with Alex Chen · Thu, Dec 24 · afternoon · times in PST"

    await harness.tap_slot(1)
    await harness.say("make it 45 min", ("offer_slots", {"refine": True, "duration_minutes": 45}))
    assert [event.status for event in harness.of_type("outcome")] == ["declined"]
    assert harness.slot_calls()[-1]["eventTypeId"] == "1002"
    assert harness.offer().heading == "45 min with Alex Chen · Thu, Dec 24 · afternoon · times in PST"

    await harness.tap_slot(0)
    card = harness.proposal().card
    assert card is not None
    assert (card.title, card.who, card.duration_minutes, card.when) == (
        "Intro Call",
        "Alex Chen (alex@acme.com)",
        45,
        "Thu, Dec 24, 1:00–1:45 PM PST",
    )
    assert harness.writes() == []


async def test_slot_taken_before_booking_offers_the_next_three(harness: Harness) -> None:
    add_alex_chen(harness)
    await harness.say("find 30 min with Alex next week, afternoons", ("offer_slots", NEXT_WEEK_AFTERNOONS))
    await harness.tap_slot(0)
    harness.fake.add_booking("Board call", NOW.replace(day=21, hour=14), 30, "Maya Ito", "maya@x.com")

    await harness.tap_confirm()
    assert harness.writes() == []
    assert (harness.outcome().status, harness.outcome().text) == (
        "failed",
        "That time was just taken, so nothing changed.",
    )
    offer = harness.offer()
    assert offer.note == "That time was just taken. Next open times:"
    assert times(harness) == [
        ("Mon, Dec 21", "2:30 PM PST"),
        ("Tue, Dec 22", "2:00 PM PST"),
        ("Wed, Dec 23", "2:00 PM PST"),
    ]

    await harness.tap_slot(0)
    await harness.tap_confirm()
    [write] = harness.writes()
    assert write.body is not None
    assert write.body["start"] == "2026-12-21T22:30:00Z"


async def test_several_matching_bookings_become_buttons_then_cancel_and_undo(harness: Harness) -> None:
    chen = harness.fake.add_booking("Intro with Alex Chen", NOW.replace(day=16, hour=15), 30, "Alex Chen", "a@acme.com")
    rivera = harness.fake.add_booking(
        "Coffee with Alex Rivera", NOW.replace(day=18, hour=11), 30, "Alex Rivera", "ar@x.com"
    )
    await harness.say(
        "cancel my call with Alex",
        ("list_bookings", {}),
        ("offer_bookings", {"booking_uids": [chen, rivera], "intent": "cancel"}),
    )
    [choice] = harness.of_type("choice")
    assert choice.choice is not None
    assert [(row.uid, row.day, row.clock, row.title) for row in choice.choice.rows] == [
        (chen, "Wed, Dec 16", "3:00 PM–3:30 PM PST", "Intro with Alex Chen"),
        (rivera, "Fri, Dec 18", "11:00 AM–11:30 AM PST", "Coffee with Alex Rivera"),
    ]
    assert harness.writes() == []

    await harness.tap_booking(rivera, "cancel")
    card = harness.proposal().card
    assert card is not None
    assert (card.kind, card.title, card.who, card.button) == (
        "cancel",
        "Coffee with Alex Rivera",
        "Alex Rivera",
        "Cancel meeting",
    )
    assert harness.writes() == []

    await harness.tap_confirm()
    [cancel] = harness.writes()
    assert cancel.path == f"/bookings/{rivera}/cancel"
    undo = harness.outcome().undo
    assert undo is not None
    assert undo.label == "Undo (book it again)"

    await harness.tap_undo()
    rebook = harness.writes()[-1]
    assert (rebook.path, rebook.body) == (
        "/bookings",
        {
            "eventTypeId": 1001,
            "start": "2026-12-18T19:00:00Z",
            "attendee": {"name": "Alex Rivera", "email": "ar@x.com", "timeZone": "America/New_York"},
        },
    )


async def test_reschedule_choice_keeps_the_requested_window(harness: Harness) -> None:
    first = harness.fake.add_booking("Sync with Priya", NOW.replace(day=16, hour=15), 30, "Priya Shah", "p@x.com")
    second = harness.fake.add_booking("Board prep", NOW.replace(day=17, hour=15), 30, "Maya Ito", "maya@x.com")
    await harness.say(
        "move my 3pm to Friday morning",
        (
            "offer_bookings",
            {
                "booking_uids": [first, second],
                "intent": "reschedule",
                "start_date": "2026-12-18",
                "time_of_day": "morning",
            },
        ),
    )
    await harness.tap_booking(second, "reschedule")
    assert harness.offer().heading == "New time for “Board prep” · Fri, Dec 18 · morning · times in PST"
    assert all(clock.endswith("AM PST") for _, clock in times(harness))
    assert harness.slot_calls()[-1]["bookingUidToReschedule"] == second
    assert harness.writes() == []


async def test_ambiguous_dates_resolve_to_stated_dates(harness: Harness) -> None:
    context = calendar_context(NOW, TIMEZONE)
    assert "- “next week” = 2026-12-21 to 2026-12-25 (Monday–Friday)" in context
    assert "next Friday = 2026-12-25" in context
    assert "- Wednesday 2026-12-16 tomorrow" in context

    await harness.say(
        "tomorrow afternoon with dana@lee.com",
        ("offer_slots", {"attendee_email": "dana@lee.com", "start_date": "2026-12-16", "time_of_day": "afternoon"}),
    )
    assert harness.offer().heading == "30 min with dana · Wed, Dec 16 · afternoon · times in PST"
    assert times(harness) == [
        ("Wed, Dec 16", "1:00 PM PST"),
        ("Wed, Dec 16", "2:00 PM PST"),
        ("Wed, Dec 16", "3:00 PM PST"),
    ]

    await harness.say("next Friday instead", ("offer_slots", {"refine": True, "start_date": "2026-12-25"}))
    assert {day for day, _ in times(harness)} == {"Fri, Dec 25"}


async def test_defaults_are_stated_in_one_line_and_preferences_asked_once(harness: Harness) -> None:
    await harness.say("find time with dana@lee.com", ("offer_slots", {"attendee_email": "dana@lee.com"}))
    assert harness.offer().defaults == (
        "Assumed 30 min, the next 5 business days, 9 AM–6 PM. Tell me your usual length, earliest start or buffer "
        "between meetings and I'll remember it."
    )
    assert harness.offer().heading.startswith("30 min with dana · Wed, Dec 16 – Tue, Dec 22")
    assert times(harness) == [
        ("Wed, Dec 16", "9:00 AM PST"),
        ("Thu, Dec 17", "9:00 AM PST"),
        ("Fri, Dec 18", "9:00 AM PST"),
    ]
    assert (await harness.repo.preferences()).asked

    await harness.say("find time with sam@x.com", ("offer_slots", {"attendee_email": "sam@x.com"}))
    assert harness.offer().defaults == "Assumed 30 min, the next 5 business days, 9 AM–6 PM."


async def test_saved_preferences_apply_to_later_offers(harness: Harness) -> None:
    await harness.say(
        "I never meet before 10, default to 30 min and keep 15 min between meetings",
        ("save_preferences", {"earliest_start": "10:00", "buffer_minutes": 15, "duration_minutes": 30}),
    )
    assert await harness.repo.preferences() == Preferences(
        duration_minutes=30, earliest_start=NOW.replace(hour=10).time(), buffer_minutes=15, asked=True
    )
    harness.fake.add_booking("Standup", NOW.replace(day=16, hour=11), 30, "Team", "team@x.com")
    await harness.say(
        "find time tomorrow with dana@lee.com",
        ("offer_slots", {"attendee_email": "dana@lee.com", "start_date": "2026-12-16"}),
    )
    assert harness.offer().defaults == "Assumed 30 min (your usual), 10 AM–6 PM."
    assert times(harness) == [
        ("Wed, Dec 16", "10:00 AM PST"),
        ("Wed, Dec 16", "12:00 PM PST"),
        ("Wed, Dec 16", "1:00 PM PST"),
    ]
    assert "Preferences: length 30 min, earliest start 10 AM, buffer 15 min." in harness.agent.states[-1]


async def test_time_of_day_is_preferred_not_required(harness: Harness) -> None:
    harness.fake.add_booking("Offsite", NOW.replace(day=16, hour=9), 180, "Team", "team@x.com")
    await harness.say(
        "tomorrow morning with dana@lee.com",
        ("offer_slots", {"attendee_email": "dana@lee.com", "start_date": "2026-12-16", "time_of_day": "morning"}),
    )
    assert harness.offer().note == "Not enough morning times, so I added the closest others."
    assert times(harness) == [
        ("Wed, Dec 16", "12:00 PM PST"),
        ("Wed, Dec 16", "1:00 PM PST"),
        ("Wed, Dec 16", "2:00 PM PST"),
    ]


async def test_agenda_has_reschedule_and_cancel_buttons(harness: Harness) -> None:
    today = harness.fake.add_booking("Sync with Priya", NOW.replace(hour=15), 30, "Priya Shah", "p@x.com")
    harness.fake.add_booking("Intro with Alex Chen", NOW.replace(day=16, hour=15), 30, "Alex Chen", "a@acme.com")
    await harness.say("what's on today?", ("show_agenda", {"start_date": "2026-12-15"}))
    [agenda] = harness.of_type("agenda")
    assert agenda.agenda is not None
    assert agenda.agenda.heading == "Today · Tue, Dec 15"
    assert [(row.uid, row.clock, row.title, row.who) for row in agenda.agenda.rows] == [
        (today, "3:00 PM–3:30 PM PST", "Sync with Priya", "Priya Shah")
    ]

    await harness.tap_booking(today, "reschedule")
    assert harness.offer().heading == "New time for “Sync with Priya” · Wed, Dec 16 – Tue, Dec 22 · times in PST"
    assert times(harness) == [
        ("Wed, Dec 16", "2:30 PM PST"),
        ("Thu, Dec 17", "3:00 PM PST"),
        ("Fri, Dec 18", "3:00 PM PST"),
    ]
    assert harness.slot_calls()[-1]["bookingUidToReschedule"] == today
    assert harness.writes() == []


async def test_unknown_attendee_is_asked_on_the_card(harness: Harness) -> None:
    await harness.say(
        "find 30 min with Dana next week",
        ("offer_slots", {"attendee_name": "Dana", "start_date": "2026-12-21", "end_date": "2026-12-25"}),
    )
    assert "No past booking gives an email for “Dana”" in harness.agent.results[-1]
    await harness.tap_slot(0)
    card = harness.proposal().card
    assert card is not None
    assert (card.needs_attendee, card.who) == (True, "")

    await harness.tap_confirm()
    assert [event.text for event in harness.of_type("error")] == ["Choose who the meeting is with on the card first."]
    await harness.tap_confirm({"name": "Dana Lee", "email": "not-an-email"})
    assert harness.writes() == []

    await harness.tap_confirm({"name": "Dana Lee", "email": "dana@lee.com"})
    [write] = harness.writes()
    assert write.body is not None
    assert write.body["attendee"] == {"name": "Dana Lee", "email": "dana@lee.com", "timeZone": "America/Los_Angeles"}


async def test_two_contacts_with_the_same_name_are_offered_on_the_card(harness: Harness) -> None:
    add_alex_chen(harness)
    harness.fake.add_booking("Coffee", NOW - timedelta(days=3), 30, "Alex Rivera", "ar@x.com")
    await harness.say("find 30 min with Alex next week, afternoons", ("offer_slots", NEXT_WEEK_AFTERNOONS))
    assert "Several contacts match “Alex”" in harness.agent.results[-1]
    assert harness.offer().heading.startswith("30 min with Alex ·")
    await harness.tap_slot(0)
    card = harness.proposal().card
    assert card is not None
    assert [person.email for person in card.attendee_options] == ["alex@acme.com", "ar@x.com"]
    await harness.tap_confirm({"name": "Alex Rivera", "email": "ar@x.com"})
    [write] = harness.writes()
    assert write.body is not None
    assert write.body["attendee"] == {"name": "Alex Rivera", "email": "ar@x.com", "timeZone": "America/Los_Angeles"}


async def test_undo_window_closes(harness: Harness) -> None:
    uid = harness.fake.add_booking("Sync with Priya", NOW.replace(day=16, hour=15), 30, "Priya Shah", "p@x.com")
    await harness.say("cancel my call with Priya", ("propose_cancellation", {"booking_uid": uid}))
    await harness.tap_confirm()
    harness.now = NOW + timedelta(seconds=31)
    await harness.tap_undo()
    assert [event.text for event in harness.of_type("error")] == ["The undo window has closed."]
    assert len(harness.writes()) == 1


async def test_buttons_from_an_older_offer_are_rejected(harness: Harness) -> None:
    add_alex_chen(harness)
    await harness.say("find 30 min with Alex next week, afternoons", ("offer_slots", NEXT_WEEK_AFTERNOONS))
    old = harness.offer()
    await harness.say("later", ("offer_slots", {"refine": True, "shift": "later"}))
    await harness.turn(pick={"kind": "slot", "offer_id": old.offer_id, "start": old.slots[0].start})
    assert [event.text for event in harness.of_type("error")] == [
        "Those times are out of date. Ask again for fresh ones."
    ]
    assert harness.of_type("proposal") == []


async def test_taps_are_reported_to_the_model_on_its_next_turn(harness: Harness) -> None:
    add_alex_chen(harness)
    await harness.say("find 30 min with Alex next week, afternoons", ("offer_slots", NEXT_WEEK_AFTERNOONS))
    await harness.tap_slot(0)
    await harness.tap_confirm()
    await harness.say("thanks")
    prompt = harness.agent.prompts[-1]
    assert prompt.startswith("[Slotty] Since your last reply:\n- The user tapped Mon, Dec 21, 2:00 PM PST.\n")
    assert "- The user confirmed: Book “30 Min Meeting” with Alex Chen (alex@acme.com)" in prompt
    assert prompt.endswith("\n\nthanks")
    assert (await harness.state()).notes == []
