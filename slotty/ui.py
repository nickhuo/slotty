from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel

from slotty.actions import Card


class SlotButton(BaseModel):
    start: AwareDatetime
    day: str
    clock: str


class OfferView(BaseModel):
    offer_id: UUID
    heading: str
    defaults: str | None
    note: str | None
    slots: list[SlotButton]
    copy_text: str | None


class BookingRow(BaseModel):
    uid: str
    day: str
    clock: str
    title: str
    who: str


class ChoiceView(BaseModel):
    intent: Literal["cancel", "reschedule"]
    rows: list[BookingRow]


class AgendaView(BaseModel):
    heading: str
    rows: list[BookingRow]


class UndoView(BaseModel):
    undo_id: UUID
    label: str
    expires_at: AwareDatetime


EventType = Literal[
    "text", "retract", "status", "proposal", "outcome", "offer", "choice", "agenda", "undone", "error", "done"
]


class ChatEvent(BaseModel):
    type: EventType
    text: str = ""
    action_id: UUID | None = None
    status: Literal["confirmed", "failed", "declined"] | None = None
    card: Card | None = None
    offer: OfferView | None = None
    choice: ChoiceView | None = None
    agenda: AgendaView | None = None
    undo: UndoView | None = None
