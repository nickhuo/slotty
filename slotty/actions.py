import re
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, Field

from slotty.calcom import CalClient
from slotty.clock import format_span


class BookAction(BaseModel):
    kind: Literal["book"] = "book"
    event_type_id: int
    start: AwareDatetime
    attendee_name: str
    attendee_email: str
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


class Proposal(BaseModel):
    action: Action
    summary: str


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


async def execute(action: BookAction | CancelAction | RescheduleAction, cal: CalClient, timezone: ZoneInfo) -> str:
    match action:
        case BookAction():
            booking = await cal.create_booking(
                action.event_type_id,
                action.start,
                action.attendee_name,
                action.attendee_email,
                action.attendee_timezone,
            )
            return (
                f"Booked “{booking.title}” for {format_span(booking.start, booking.end, timezone)} (uid {booking.uid})."
            )
        case CancelAction():
            booking = await cal.cancel_booking(action.booking_uid, action.reason)
            return f"Cancelled “{booking.title}” that was on {format_span(booking.start, booking.end, timezone)}."
        case RescheduleAction():
            booking = await cal.reschedule_booking(action.booking_uid, action.start)
            return (
                f"Moved “{booking.title}” to {format_span(booking.start, booking.end, timezone)} "
                f"(new uid {booking.uid})."
            )
