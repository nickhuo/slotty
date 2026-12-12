from datetime import timedelta

from slotty.calcom import Booking
from slotty.suggestions import DEFAULT_SUGGESTIONS, build_suggestions
from tests.conftest import NOW, TIMEZONE


def make_booking(name: str, hours_from_now: int) -> Booking:
    start = NOW + timedelta(hours=hours_from_now)
    return Booking.model_validate(
        {
            "uid": f"uid{hours_from_now}",
            "title": "Chat",
            "status": "accepted",
            "start": start.isoformat(),
            "end": (start + timedelta(minutes=45)).isoformat(),
            "attendees": [{"name": name, "email": f"{name}@x.com", "timeZone": "UTC"}],
            "eventType": {"id": 1, "slug": "chat"},
        }
    )


def test_defaults_without_history() -> None:
    assert build_suggestions([], [], NOW, TIMEZONE) == DEFAULT_SUGGESTIONS


def test_uses_bookings() -> None:
    suggestions = build_suggestions([], [make_booking("Sam", -48), make_booking("Priya", 5)], NOW, TIMEZONE)
    assert suggestions == [
        "What's on today?",
        "Find 45 min with Sam next week",
        "Move my Tuesday 3pm to another day",
        "Cancel my call with Priya",
    ]


def test_repeated_messages_come_first() -> None:
    suggestions = build_suggestions(["Book lunch", "x", "Book lunch"], [], NOW, TIMEZONE)
    assert suggestions[0] == "Book lunch"
    assert len(suggestions) == 4
