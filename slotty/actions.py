import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, Field

from slotty.calcom import Booking, CalClient
from slotty.clock import format_moment, format_span

RECHECK_WINDOW = timedelta(days=7)


class Person(BaseModel):
    name: str
    email: str
    timezone: str | None = None


class BookingRef(BaseModel):
    uid: str
    title: str
    start: AwareDatetime
    end: AwareDatetime
    event_type_id: int
    who: str

    @classmethod
    def from_booking(cls, booking: Booking) -> "BookingRef":
        return cls(
            uid=booking.uid,
            title=booking.title,
            start=booking.start,
            end=booking.end,
            event_type_id=booking.event_type.id,
            who=", ".join(attendee.name for attendee in booking.attendees),
        )

    @property
    def minutes(self) -> int:
        return int((self.end - self.start).total_seconds() // 60)


class BookAction(BaseModel):
    kind: Literal["book"] = "book"
    event_type_id: int
    start: AwareDatetime
    attendee_name: str | None
    attendee_email: str | None
    attendee_timezone: str


class CancelAction(BaseModel):
    kind: Literal["cancel"] = "cancel"
    booking_uid: str
    reason: str


class RescheduleAction(BaseModel):
    kind: Literal["reschedule"] = "reschedule"
    booking_uid: str
    start: AwareDatetime


Action = Annotated[BookAction | CancelAction | RescheduleAction, Field(discriminator="kind")]


class Card(BaseModel):
    kind: Literal["book", "cancel", "reschedule"]
    title: str
    who: str
    when: str
    duration_minutes: int
    previous: str | None = None
    button: str
    attendee_options: list[Person] = Field(default_factory=list)
    needs_attendee: bool = False


class Proposal(BaseModel):
    action: Action
    summary: str
    card: Card


class SlotTaken(Exception):
    def __init__(self, start: datetime, open_slots: list[datetime]) -> None:
        super().__init__(f"{start.isoformat()} is no longer open")
        self.start = start
        self.open_slots = open_slots


@dataclass
class Executed:
    booking: Booking
    text: str
    undo: BookAction | CancelAction | RescheduleAction | None
    undo_label: str | None


EXPLICIT_YES = {
    "yes",
    "y",
    "yep",
    "yeah",
    "yup",
    "yes please",
    "sure",
    "ok",
    "okay",
    "confirm",
    "confirmed",
    "do it",
    "go ahead",
    "go for it",
    "sounds good",
    "book it",
    "cancel it",
    "move it",
    "please do",
    "yes do it",
    "yes go ahead",
    "yes confirm",
    "correct",
    "approve",
    "approved",
    "lgtm",
}


def is_explicit_yes(message: str) -> bool:
    normalized = re.sub(r"[^a-z ]", "", message.lower()).strip()
    return re.sub(r"\s+", " ", normalized) in EXPLICIT_YES


def book_proposal(
    event_type_id: int,
    title: str,
    minutes: int,
    start: datetime,
    attendee: Person | None,
    attendee_options: list[Person],
    timezone: ZoneInfo,
) -> Proposal:
    action = BookAction(
        event_type_id=event_type_id,
        start=start,
        attendee_name=attendee.name if attendee else None,
        attendee_email=attendee.email if attendee else None,
        attendee_timezone=(attendee.timezone if attendee else None) or timezone.key,
    )
    when = format_span(start, start + timedelta(minutes=minutes), timezone)
    who = f"{attendee.name} ({attendee.email})" if attendee else ""
    summary = f"Book “{title}”{f' with {who}' if who else ''} on {when}?"
    card = Card(
        kind="book",
        title=title,
        who=who,
        when=when,
        duration_minutes=minutes,
        button="Book",
        attendee_options=[] if attendee else attendee_options,
        needs_attendee=attendee is None,
    )
    return Proposal(action=action, summary=summary, card=card)


def cancel_proposal(booking: BookingRef, reason: str, timezone: ZoneInfo) -> Proposal:
    when = format_span(booking.start, booking.end, timezone)
    with_who = f" with {booking.who}" if booking.who else ""
    return Proposal(
        action=CancelAction(booking_uid=booking.uid, reason=reason),
        summary=f"Cancel “{booking.title}”{with_who} on {when}?",
        card=Card(
            kind="cancel",
            title=booking.title,
            who=booking.who,
            when=when,
            duration_minutes=booking.minutes,
            button="Cancel meeting",
        ),
    )


def reschedule_proposal(booking: BookingRef, new_start: datetime, timezone: ZoneInfo) -> Proposal:
    when = format_span(new_start, new_start + (booking.end - booking.start), timezone)
    with_who = f" with {booking.who}" if booking.who else ""
    previous = format_moment(booking.start, timezone)
    return Proposal(
        action=RescheduleAction(booking_uid=booking.uid, start=new_start),
        summary=f"Move “{booking.title}”{with_who} from {previous} to {when}?",
        card=Card(
            kind="reschedule",
            title=booking.title,
            who=booking.who,
            when=when,
            duration_minutes=booking.minutes,
            previous=previous,
            button="Move",
        ),
    )


async def ensure_open(
    cal: CalClient, event_type_id: int, start: datetime, timezone: ZoneInfo, booking_uid_to_reschedule: str | None
) -> None:
    slots = await cal.get_slots(event_type_id, start, start + RECHECK_WINDOW, timezone, booking_uid_to_reschedule)
    if start not in slots:
        raise SlotTaken(start, [slot for slot in slots if slot > start])
    else:
        return


async def execute(action: BookAction | CancelAction | RescheduleAction, cal: CalClient, timezone: ZoneInfo) -> Executed:
    match action:
        case BookAction():
            assert action.attendee_name and action.attendee_email, "a booking needs an attendee before it runs"
            await ensure_open(cal, action.event_type_id, action.start, timezone, None)
            booking = await cal.create_booking(
                action.event_type_id,
                action.start,
                action.attendee_name,
                action.attendee_email,
                action.attendee_timezone,
            )
            text = f"Booked “{booking.title}” for {format_span(booking.start, booking.end, timezone)}."
            return Executed(booking, text, None, None)
        case CancelAction():
            booking = await cal.cancel_booking(action.booking_uid, action.reason)
            text = f"Cancelled “{booking.title}” that was on {format_span(booking.start, booking.end, timezone)}."
            attendee = booking.attendees[0] if booking.attendees else None
            undo = (
                BookAction(
                    event_type_id=booking.event_type.id,
                    start=booking.start,
                    attendee_name=attendee.name,
                    attendee_email=attendee.email,
                    attendee_timezone=attendee.time_zone,
                )
                if attendee
                else None
            )
            return Executed(booking, text, undo, "Undo (book it again)" if undo else None)
        case RescheduleAction():
            original = await cal.get_booking(action.booking_uid)
            await ensure_open(cal, original.event_type.id, action.start, timezone, original.uid)
            booking = await cal.reschedule_booking(action.booking_uid, action.start)
            text = f"Moved “{booking.title}” to {format_span(booking.start, booking.end, timezone)}."
            undo = RescheduleAction(booking_uid=booking.uid, start=original.start)
            return Executed(booking, text, undo, f"Undo (back to {format_moment(original.start, timezone)})")
