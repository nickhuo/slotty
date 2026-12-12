from collections import Counter
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from slotty.calcom import Booking

MAX_SUGGESTIONS = 4
DEFAULT_SUGGESTIONS = [
    "Find 30 min with Alex next week, afternoons",
    "What's on today?",
    "Move my 3pm to Thursday",
    "Cancel my call with Alex",
]


def build_suggestions(
    past_messages: list[str], bookings: list[Booking], now: datetime, timezone: ZoneInfo
) -> list[str]:
    today = now.astimezone(timezone).date()
    upcoming = [booking for booking in bookings if booking.start > now]
    past = [booking for booking in reversed(bookings) if booking.end <= now and booking.attendees]
    candidates: list[str] = []

    if any(booking.start.astimezone(timezone).date() == today for booking in upcoming):
        candidates.append("What's on today?")
    elif upcoming:
        candidates.append("What's on this week?")

    for booking in past:
        minutes = int((booking.end - booking.start).total_seconds() // 60)
        candidates.append(f"Find {minutes} min with {booking.attendees[0].name} next week")

    if upcoming:
        next_booking = upcoming[0]
        local_start = next_booking.start.astimezone(timezone)
        when = f"{local_start:%A} {local_start.hour % 12 or 12}{local_start:%p}"[:-2] + f"{local_start:%p}".lower()
        candidates.append(f"Move my {when} to another day")
        if next_booking.attendees:
            candidates.append(f"Cancel my call with {next_booking.attendees[0].name}")

    repeated = [message for message, count in Counter(past_messages).most_common() if count > 1]
    candidates = repeated + candidates + past_messages + DEFAULT_SUGGESTIONS

    suggestions: list[str] = []
    for candidate in candidates:
        if candidate not in suggestions:
            suggestions.append(candidate)
    return suggestions[:MAX_SUGGESTIONS]


def suggestion_window(now: datetime) -> tuple[datetime, datetime]:
    return now - timedelta(days=30), now + timedelta(days=14)
