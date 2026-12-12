from collections.abc import Awaitable
from datetime import datetime, timedelta
from itertools import groupby
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from claude_agent_sdk import SdkMcpTool, tool

from slotty.actions import BookAction, CancelAction, Proposal, RescheduleAction
from slotty.calcom import INACTIVE_STATUSES, Booking, CalApiError, CalClient, EventType
from slotty.clock import format_clock, format_moment, format_span, parse_local, parse_local_range

SERVER_NAME = "cal"
TOOL_NAMES = [
    "list_bookings",
    "list_event_types",
    "find_available_slots",
    "propose_booking",
    "propose_cancellation",
    "propose_reschedule",
]
LOCAL_FORMAT = "%Y-%m-%dT%H:%M"
MAX_LISTED_SLOTS = 60


def build_tools(
    cal: CalClient,
    timezone: ZoneInfo,
    default_event_type_id: int,
    now: datetime,
    proposals: list[Proposal],
) -> list[SdkMcpTool[Any]]:
    async def find_event_type(event_type_id: int) -> EventType:
        event_types = await cal.list_event_types()
        matches = [event_type for event_type in event_types if event_type.id == event_type_id]
        if not matches:
            raise ValueError(f"No event type with id {event_type_id}. Call list_event_types to see valid ids.")
        else:
            return matches[0]

    async def open_slots_near(
        event_type_id: int, target: datetime, booking_uid_to_reschedule: str | None = None
    ) -> list[datetime]:
        if target <= now:
            raise ValueError(
                f"{format_moment(target, timezone)} is in the past. Now is {format_moment(now, timezone)}."
            )
        else:
            return await cal.get_slots(
                event_type_id,
                max(now, target - timedelta(days=2)),
                target + timedelta(days=3),
                timezone,
                booking_uid_to_reschedule,
            )

    def unavailable(target: datetime, slots: list[datetime]) -> str:
        nearest = sorted(slots, key=lambda slot: abs(slot - target))[:3]
        if not nearest:
            return (
                f"{format_moment(target, timezone)} is not available, and there are no open slots within 3 days of it."
            )
        else:
            options = "\n".join(
                f"- {format_moment(slot, timezone)} (start={slot.astimezone(timezone):{LOCAL_FORMAT}})"
                for slot in sorted(nearest)
            )
            return (
                f"{format_moment(target, timezone)} is not available. Nothing was proposed. "
                f"Offer the user these nearest open slots:\n{options}"
            )

    def propose(proposal: Proposal) -> str:
        replaced = " It replaces the earlier proposal from this turn." if proposals else ""
        proposals.append(proposal)
        return (
            f"Proposal recorded; nothing has changed in cal.com yet.{replaced} The app now shows the user "
            f"this summary with Confirm and Cancel buttons: {proposal.summary} "
            "End your turn by asking the user to confirm, in one short sentence."
        )

    def attendee_names(booking: Booking) -> str:
        names = ", ".join(attendee.name for attendee in booking.attendees)
        return f" with {names}" if names else ""

    @tool(
        "list_bookings",
        "List the user's active cal.com bookings (not other calendar events) between two local dates, inclusive. "
        "Defaults to the next 30 days. Returns each booking's uid, time, title, and attendees.",
        {
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "Local date YYYY-MM-DD, or YYYY-MM-DDTHH:MM"},
                "end_date": {"type": "string", "description": "Local date YYYY-MM-DD (inclusive), or YYYY-MM-DDTHH:MM"},
            },
        },
    )
    async def list_bookings(args: dict[str, str]) -> dict[str, Any]:
        async def work() -> str:
            start, end = parse_local_range(
                args.get("start_date") or now.astimezone(timezone).date().isoformat(),
                args.get("end_date") or (now.astimezone(timezone) + timedelta(days=30)).date().isoformat(),
                timezone,
            )
            bookings = await cal.list_bookings(start, end)
            header = f"Bookings from {format_moment(start, timezone)} to {format_moment(end, timezone)}:"
            if not bookings:
                return f"{header} none."
            else:
                lines = [
                    f"- {format_span(booking.start, booking.end, timezone)} | “{booking.title}”"
                    f"{attendee_names(booking)} "
                    f"({', '.join(attendee.email for attendee in booking.attendees)}) | "
                    f"status {booking.status} | uid {booking.uid}"
                    for booking in bookings
                ]
                return "\n".join([header, *lines])

        return await guarded(work())

    @tool(
        "list_event_types",
        "List the user's cal.com event types (id, title, length). Use it to pick the event type for a booking.",
        {"type": "object", "properties": {}},
    )
    async def list_event_types(args: dict[str, str]) -> dict[str, Any]:
        async def work() -> str:
            event_types = await cal.list_event_types()
            return "\n".join(
                f"- id {event_type.id}: “{event_type.title}”, {event_type.length_in_minutes} min"
                f"{' (default)' if event_type.id == default_event_type_id else ''}"
                f"{' (hidden)' if event_type.hidden else ''}"
                for event_type in event_types
            )

        return await guarded(work())

    @tool(
        "find_available_slots",
        "Find open start times for an event type between two local times. Only times returned here can be "
        "offered or booked. Times are in the user's time zone.",
        {
            "type": "object",
            "properties": {
                "start": {"type": "string", "description": "Local YYYY-MM-DDTHH:MM, or a date YYYY-MM-DD"},
                "end": {"type": "string", "description": "Local YYYY-MM-DDTHH:MM, or a date YYYY-MM-DD (inclusive)"},
                "event_type_id": {"type": "integer", "description": "Defaults to the user's default event type"},
                "booking_uid_to_reschedule": {
                    "type": "string",
                    "description": "Set when looking for a new time for an existing booking",
                },
            },
            "required": ["start", "end"],
        },
    )
    async def find_available_slots(args: dict[str, Any]) -> dict[str, Any]:
        async def work() -> str:
            start, end = parse_local_range(args["start"], args["end"], timezone)
            start = max(start, now)
            if end <= start:
                raise ValueError("That range is entirely in the past.")
            booking_uid = args.get("booking_uid_to_reschedule")
            event_type_id = (
                (await cal.get_booking(booking_uid)).event_type.id
                if booking_uid
                else args.get("event_type_id") or default_event_type_id
            )
            slots = [
                slot for slot in await cal.get_slots(event_type_id, start, end, timezone, booking_uid) if slot < end
            ]
            if not slots:
                return f"No open slots between {format_moment(start, timezone)} and {format_moment(end, timezone)}."
            else:
                local_slots = [slot.astimezone(timezone) for slot in slots[:MAX_LISTED_SLOTS]]
                days = [
                    f"- {day:%a, %b %-d} ({day:%Y-%m-%d}): {', '.join(format_clock(slot) for slot in day_slots)}"
                    for day, day_slots in groupby(local_slots, key=lambda slot: slot.date())
                ]
                more = f"\n({len(slots) - MAX_LISTED_SLOTS} more not shown)" if len(slots) > MAX_LISTED_SLOTS else ""
                return f"Open slots for event type {event_type_id} ({timezone.key}):\n" + "\n".join(days) + more

        return await guarded(work())

    @tool(
        "propose_booking",
        "Check that a start time is open and prepare a booking for the user to confirm. This does not book; "
        "the app books only after the user explicitly confirms. If the time is taken it returns the nearest "
        "open slots instead.",
        {
            "type": "object",
            "properties": {
                "start": {"type": "string", "description": "Local start time YYYY-MM-DDTHH:MM"},
                "attendee_name": {"type": "string"},
                "attendee_email": {"type": "string"},
                "event_type_id": {"type": "integer", "description": "Defaults to the user's default event type"},
                "attendee_timezone": {
                    "type": "string",
                    "description": "IANA time zone of the attendee; defaults to the user's time zone",
                },
            },
            "required": ["start", "attendee_name", "attendee_email"],
        },
    )
    async def propose_booking(args: dict[str, Any]) -> dict[str, Any]:
        async def work() -> str:
            start = parse_local(args["start"], timezone)
            event_type = await find_event_type(args.get("event_type_id") or default_event_type_id)
            slots = await open_slots_near(event_type.id, start)
            if start not in slots:
                return unavailable(start, slots)
            else:
                end = start + timedelta(minutes=event_type.length_in_minutes)
                action = BookAction(
                    event_type_id=event_type.id,
                    start=start,
                    attendee_name=args["attendee_name"],
                    attendee_email=args["attendee_email"],
                    attendee_timezone=args.get("attendee_timezone") or timezone.key,
                )
                summary = (
                    f"Book “{event_type.title}” with {action.attendee_name} ({action.attendee_email}) "
                    f"on {format_span(start, end, timezone)}?"
                )
                return propose(Proposal(action=action, summary=summary))

        return await guarded(work())

    @tool(
        "propose_cancellation",
        "Prepare cancelling one booking for the user to confirm. This does not cancel; the app cancels only "
        "after the user explicitly confirms.",
        {
            "type": "object",
            "properties": {
                "booking_uid": {"type": "string"},
                "reason": {"type": "string", "description": "Short cancellation reason shown to attendees"},
            },
            "required": ["booking_uid"],
        },
    )
    async def propose_cancellation(args: dict[str, Any]) -> dict[str, Any]:
        async def work() -> str:
            booking = await cal.get_booking(args["booking_uid"])
            if booking.status in INACTIVE_STATUSES:
                raise ValueError(f"Booking {booking.uid} is already {booking.status}.")
            else:
                action = CancelAction(booking_uid=booking.uid, reason=args.get("reason") or "Cancelled by the host")
                summary = (
                    f"Cancel “{booking.title}”{attendee_names(booking)} "
                    f"on {format_span(booking.start, booking.end, timezone)}?"
                )
                return propose(Proposal(action=action, summary=summary))

        return await guarded(work())

    @tool(
        "propose_reschedule",
        "Check that a new start time is open for an existing booking and prepare the move for the user to "
        "confirm. This does not reschedule; the app reschedules only after the user explicitly confirms. If the "
        "time is taken it returns the nearest open slots instead.",
        {
            "type": "object",
            "properties": {
                "booking_uid": {"type": "string"},
                "new_start": {"type": "string", "description": "Local start time YYYY-MM-DDTHH:MM"},
            },
            "required": ["booking_uid", "new_start"],
        },
    )
    async def propose_reschedule(args: dict[str, Any]) -> dict[str, Any]:
        async def work() -> str:
            booking = await cal.get_booking(args["booking_uid"])
            new_start = parse_local(args["new_start"], timezone)
            if booking.status in INACTIVE_STATUSES:
                raise ValueError(f"Booking {booking.uid} is {booking.status} and cannot be rescheduled.")
            slots = await open_slots_near(booking.event_type.id, new_start, booking.uid)
            if new_start not in slots:
                return unavailable(new_start, slots)
            else:
                action = RescheduleAction(booking_uid=booking.uid, start=new_start)
                summary = (
                    f"Move “{booking.title}”{attendee_names(booking)} from "
                    f"{format_moment(booking.start, timezone)} to "
                    f"{format_span(new_start, new_start + (booking.end - booking.start), timezone)}?"
                )
                return propose(Proposal(action=action, summary=summary))

        return await guarded(work())

    return [
        list_bookings,
        list_event_types,
        find_available_slots,
        propose_booking,
        propose_cancellation,
        propose_reschedule,
    ]


async def guarded(work: Awaitable[str]) -> dict[str, Any]:
    try:
        return {"content": [{"type": "text", "text": await work}]}
    except (CalApiError, ValueError, httpx.HTTPError) as error:
        return {"content": [{"type": "text", "text": f"Error: {error}"}], "is_error": True}
