from dataclasses import dataclass, field
from datetime import date, datetime, time
from typing import Literal
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, Field

from slotty.actions import Action, BookingRef, Person, Proposal
from slotty.calcom import CalClient
from slotty.ui import ChatEvent

TimeOfDay = Literal["morning", "afternoon", "evening"]


class SlotQuery(BaseModel):
    duration_minutes: int
    start_date: date
    end_date: date
    time_of_day: TimeOfDay | None = None
    not_before: time | None = None
    not_after: time | None = None
    prefer_time: time | None = None
    after: AwareDatetime | None = None


class SlotOffer(BaseModel):
    id: UUID = Field(default_factory=uuid4)
    query: SlotQuery
    event_type_id: int
    title: str
    attendee_name: str | None = None
    attendee: Person | None = None
    attendee_options: list[Person] = Field(default_factory=list)
    booking: BookingRef | None = None
    slots: list[AwareDatetime]
    picked: AwareDatetime | None = None


class BookingChoice(BaseModel):
    intent: Literal["cancel", "reschedule"]
    booking_uids: list[str]
    start_date: date | None = None
    end_date: date | None = None
    time_of_day: TimeOfDay | None = None


class Undo(BaseModel):
    id: UUID = Field(default_factory=uuid4)
    action_id: UUID
    action: Action
    label: str
    expires_at: AwareDatetime


class ConversationState(BaseModel):
    offer: SlotOffer | None = None
    choice: BookingChoice | None = None
    last_booking: BookingRef | None = None
    undo: Undo | None = None
    notes: list[str] = Field(default_factory=list)


class Preferences(BaseModel):
    duration_minutes: int | None = None
    earliest_start: time | None = None
    buffer_minutes: int | None = None
    asked: bool = False


@dataclass
class TurnContext:
    cal: CalClient
    timezone: ZoneInfo
    default_event_type_id: int
    now: datetime
    state: ConversationState
    preferences: Preferences
    proposals: list[Proposal] = field(default_factory=list)
    blocks: list[ChatEvent] = field(default_factory=list)
