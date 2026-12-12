from collections.abc import Awaitable
from datetime import datetime, timedelta
from typing import Any

import httpx
from claude_agent_sdk import SdkMcpTool, tool

from slotty.actions import (
    BookingRef,
    Person,
    Proposal,
    SlotTaken,
    book_proposal,
    cancel_proposal,
    ensure_open,
    reschedule_proposal,
)
from slotty.calcom import INACTIVE_STATUSES, CalApiError
from slotty.clock import format_clock_short, format_moment, format_span, parse_local, parse_local_range
from slotty.offers import (
    DEFAULT_MINUTES,
    WORKDAY_START,
    Offered,
    OfferRequest,
    booking_row,
    event_type_by_id,
    find_contacts,
    retry_request,
    show_offer,
)
from slotty.state import BookingChoice, Preferences, TurnContext
from slotty.ui import AgendaView, ChatEvent, ChoiceView

SERVER_NAME = "cal"
TOOL_NAMES = [
    "list_bookings",
    "list_event_types",
    "offer_slots",
    "propose_booking",
    "propose_cancellation",
    "propose_reschedule",
    "offer_bookings",
    "show_agenda",
    "save_preferences",
]
TIME_OF_DAY_SCHEMA = {"type": "string", "enum": ["morning", "afternoon", "evening"]}


def describe_offer(offered: Offered, context: TurnContext) -> str:
    offer, timezone = offered.offer, context.timezone
    query = offer.query
    lines = [
        f"The app shows the user {len(offer.slots)} time buttons for {query.duration_minutes} min "
        f"({query.start_date:%a %b %-d} – {query.end_date:%a %b %-d}"
        f"{f', {query.time_of_day}' if query.time_of_day else ''}):",
        *[f"- {format_moment(slot, timezone)}" for slot in offer.slots],
        f"Defaults applied: {', '.join(offered.defaults)}." if offered.defaults else "No defaults applied.",
    ]
    if offered.note:
        lines.append(f"Shown note: {offered.note}")
    if offer.attendee_options:
        people = ", ".join(f"{person.name} ({person.email})" for person in offer.attendee_options)
        lines.append(
            f"Several contacts match “{offer.attendee_name}”: {people}. The confirm card lets the user pick one."
        )
    elif offer.attendee_name and not offer.attendee and not offer.booking:
        lines.append(f"No past booking gives an email for “{offer.attendee_name}”; the confirm card will ask for it.")
    lines.append(
        "The user already sees these times as buttons. End your turn now without writing any text. Write one "
        "short sentence only if several contacts match the name."
    )
    return "\n".join(lines)


def build_tools(context: TurnContext) -> list[SdkMcpTool[Any]]:
    cal, timezone, now = context.cal, context.timezone, context.now
    default_event_type_id = context.default_event_type_id

    def check_future(start: datetime) -> None:
        if start <= now:
            raise ValueError(f"{format_moment(start, timezone)} is in the past. Now is {format_moment(now, timezone)}.")
        else:
            return

    async def taken_instead(start: datetime, request: OfferRequest) -> str:
        offered = await show_offer(context, request, f"{format_moment(start, timezone)} is taken. Next open times:")
        return f"{format_moment(start, timezone)} is not available, so nothing was proposed.\n" + describe_offer(
            offered, context
        )

    def propose(proposal: Proposal) -> str:
        replaced = " It replaces the earlier proposal from this turn." if context.proposals else ""
        context.proposals.append(proposal)
        return (
            f"Proposal recorded; nothing has changed in cal.com yet.{replaced} The app now shows the user "
            f"a confirm card with one button: {proposal.summary} "
            "The user already sees the card. End your turn now without writing any text."
        )

    def attendee_names(booking: BookingRef) -> str:
        return f" with {booking.who}" if booking.who else ""

    @tool(
        "list_bookings",
        "List the user's active cal.com bookings (not other calendar events) between two local dates, inclusive. "
        "Defaults to the next 30 days. Returns each booking's uid, time, title, and attendees. The user does not "
        "see this output; use show_agenda to show bookings.",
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
                    f"{attendee_names(BookingRef.from_booking(booking))} "
                    f"({', '.join(attendee.email for attendee in booking.attendees)}) | "
                    f"status {booking.status} | uid {booking.uid}"
                    for booking in bookings
                ]
                return "\n".join([header, *lines])

        return await guarded(work())

    @tool(
        "list_event_types",
        "List the user's cal.com event types (id, title, length).",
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
        "offer_slots",
        "Find the 3 best open times and show them to the user as tappable buttons. Use it for every request to "
        "find time, book without an exact time, or move a booking to another day or window. Pass only what the "
        "user said; the app fills the rest with the user's defaults and tells them. Set refine=true when the user "
        "adjusts the times just offered (later, earlier, another day, another length, someone else); omitted "
        "fields then keep their current values.",
        {
            "type": "object",
            "properties": {
                "attendee_name": {"type": "string", "description": "Who the meeting is with, as the user said it"},
                "attendee_email": {"type": "string"},
                "attendee_timezone": {"type": "string", "description": "IANA zone, only if the user said it"},
                "duration_minutes": {"type": "integer"},
                "start_date": {"type": "string", "description": "First local date YYYY-MM-DD"},
                "end_date": {"type": "string", "description": "Last local date YYYY-MM-DD (inclusive)"},
                "time_of_day": TIME_OF_DAY_SCHEMA,
                "shift": {
                    "type": "string",
                    "enum": ["later", "earlier"],
                    "description": "Only with refine: move the offered times later or earlier in the day",
                },
                "booking_uid": {"type": "string", "description": "Set to find new times for an existing booking"},
                "refine": {"type": "boolean"},
            },
        },
    )
    async def offer_slots(args: dict[str, Any]) -> dict[str, Any]:
        async def work() -> str:
            return describe_offer(await show_offer(context, OfferRequest.model_validate(args)), context)

        return await guarded(work())

    @tool(
        "propose_booking",
        "For an exact start time: check that it is open and show a confirm card. This does not book; the app "
        "books only after the user taps the card. If the time is taken it shows the next open times as buttons. "
        "Without an email the app looks the name up in past bookings, and the card asks if that fails.",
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
            "required": ["start", "attendee_name"],
        },
    )
    async def propose_booking(args: dict[str, Any]) -> dict[str, Any]:
        async def work() -> str:
            start = parse_local(args["start"], timezone)
            check_future(start)
            event_type = await event_type_by_id(cal, args.get("event_type_id") or default_event_type_id)
            try:
                await ensure_open(cal, event_type.id, start, timezone, None)
            except SlotTaken:
                return await taken_instead(
                    start,
                    retry_request(start, timezone).model_copy(
                        update={
                            "event_type_id": event_type.id,
                            "attendee_name": args["attendee_name"],
                            "attendee_email": args.get("attendee_email"),
                            "attendee_timezone": args.get("attendee_timezone"),
                        }
                    ),
                )
            else:
                email = args.get("attendee_email")
                matches = [] if email else await find_contacts(cal, args["attendee_name"], now)
                attendee = (
                    Person(name=args["attendee_name"], email=email, timezone=args.get("attendee_timezone"))
                    if email
                    else matches[0]
                    if len(matches) == 1
                    else None
                )
                return propose(
                    book_proposal(
                        event_type.id,
                        event_type.title,
                        event_type.length_in_minutes,
                        start,
                        attendee,
                        matches if len(matches) > 1 else [],
                        timezone,
                    )
                )

        return await guarded(work())

    @tool(
        "propose_cancellation",
        "Show a confirm card for cancelling one booking. This does not cancel; the app cancels only after the "
        "user taps the card.",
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
                reason = args.get("reason") or "Cancelled by the host"
                return propose(cancel_proposal(BookingRef.from_booking(booking), reason, timezone))

        return await guarded(work())

    @tool(
        "propose_reschedule",
        "For an exact new start time: check it is open for an existing booking and show a confirm card. This "
        "does not reschedule; the app reschedules only after the user taps the card. If the time is taken it "
        "shows the next open times as buttons.",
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
            check_future(new_start)
            try:
                await ensure_open(cal, booking.event_type.id, new_start, timezone, booking.uid)
            except SlotTaken:
                return await taken_instead(
                    new_start, retry_request(new_start, timezone).model_copy(update={"booking_uid": booking.uid})
                )
            else:
                return propose(reschedule_proposal(BookingRef.from_booking(booking), new_start, timezone))

        return await guarded(work())

    @tool(
        "offer_bookings",
        "When a cancel or reschedule request matches more than one booking, show the matches as buttons so the "
        "user taps the right one. For reschedule, pass the requested window if the user gave one.",
        {
            "type": "object",
            "properties": {
                "booking_uids": {"type": "array", "items": {"type": "string"}, "minItems": 2},
                "intent": {"type": "string", "enum": ["cancel", "reschedule"]},
                "start_date": {"type": "string", "description": "Reschedule window start, local YYYY-MM-DD"},
                "end_date": {"type": "string", "description": "Reschedule window end, local YYYY-MM-DD"},
                "time_of_day": TIME_OF_DAY_SCHEMA,
            },
            "required": ["booking_uids", "intent"],
        },
    )
    async def offer_bookings(args: dict[str, Any]) -> dict[str, Any]:
        async def work() -> str:
            choice = BookingChoice.model_validate(args)
            bookings = [BookingRef.from_booking(await cal.get_booking(uid)) for uid in choice.booking_uids]
            context.state.choice = choice
            context.blocks.append(
                ChatEvent(
                    type="choice",
                    choice=ChoiceView(
                        intent=choice.intent, rows=[booking_row(booking, timezone) for booking in bookings]
                    ),
                )
            )
            return (
                f"The app shows {len(bookings)} bookings as buttons; a tap picks the one to {choice.intent}. "
                "Ask which one in one short sentence without listing them."
            )

        return await guarded(work())

    @tool(
        "show_agenda",
        "Show the user's bookings for a day or range as a compact timeline with Reschedule and Cancel buttons. "
        "Use it for questions like “what's on today/tomorrow/this week”.",
        {
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "Local date YYYY-MM-DD"},
                "end_date": {"type": "string", "description": "Local date YYYY-MM-DD (inclusive); defaults to start"},
            },
            "required": ["start_date"],
        },
    )
    async def show_agenda(args: dict[str, str]) -> dict[str, Any]:
        async def work() -> str:
            start, end = parse_local_range(args["start_date"], args.get("end_date") or args["start_date"], timezone)
            bookings = [BookingRef.from_booking(booking) for booking in await cal.list_bookings(start, end)]
            today = now.astimezone(timezone).date()
            first_day = start.date()
            last_day = (end - timedelta(days=1)).date()
            names = {today: "Today", today + timedelta(days=1): "Tomorrow"}
            heading = (
                f"{names[first_day] + ' · ' if first_day in names else ''}{first_day:%a, %b %-d}"
                if first_day == last_day
                else f"{first_day:%a, %b %-d} – {last_day:%a, %b %-d}"
            )
            context.blocks.append(
                ChatEvent(
                    type="agenda",
                    agenda=AgendaView(heading=heading, rows=[booking_row(booking, timezone) for booking in bookings]),
                )
            )
            listed = "\n".join(
                f"- {format_span(booking.start, booking.end, timezone)} “{booking.title}”"
                f"{attendee_names(booking)} (uid {booking.uid})"
                for booking in bookings
            )
            return (
                f"The app shows this timeline ({heading}) with Reschedule and Cancel buttons:\n{listed or 'none'}\n"
                "Don't repeat it; reply with at most one short sentence (e.g. how many meetings, or that it's free)."
            )

        return await guarded(work())

    @tool(
        "save_preferences",
        "Remember the user's scheduling preferences for future offers. Only pass what the user stated.",
        {
            "type": "object",
            "properties": {
                "duration_minutes": {"type": "integer", "description": "Usual meeting length"},
                "earliest_start": {"type": "string", "description": "Earliest meeting start, local HH:MM"},
                "buffer_minutes": {"type": "integer", "description": "Free minutes to keep around meetings"},
            },
        },
    )
    async def save_preferences(args: dict[str, Any]) -> dict[str, Any]:
        async def work() -> str:
            update = Preferences.model_validate(args).model_dump(exclude_unset=True)
            for name, value in update.items():
                setattr(context.preferences, name, value)
            context.preferences.asked = True
            saved = context.preferences
            return (
                "Saved. Preferences now: "
                f"length {saved.duration_minutes or DEFAULT_MINUTES} min, "
                f"earliest start {format_clock_short(saved.earliest_start or WORKDAY_START)}, "
                f"buffer {saved.buffer_minutes or 0} min. Confirm in one short sentence."
            )

        return await guarded(work())

    return [
        list_bookings,
        list_event_types,
        offer_slots,
        propose_booking,
        propose_cancellation,
        propose_reschedule,
        offer_bookings,
        show_agenda,
        save_preferences,
    ]


async def guarded(work: Awaitable[str]) -> dict[str, Any]:
    try:
        return {"content": [{"type": "text", "text": await work}]}
    except (CalApiError, ValueError, httpx.HTTPError) as error:
        return {"content": [{"type": "text", "text": f"Error: {error}"}], "is_error": True}
