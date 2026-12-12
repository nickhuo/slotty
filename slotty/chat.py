import re
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing
from datetime import datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

import httpx
from claude_agent_sdk import ClaudeSDKError, SessionStore
from pydantic import AwareDatetime, BaseModel, Field

from slotty.actions import (
    BookAction,
    BookingRef,
    CancelAction,
    Person,
    RescheduleAction,
    SlotTaken,
    book_proposal,
    cancel_proposal,
    execute,
    is_explicit_yes,
    reschedule_proposal,
)
from slotty.agent import TextDelta, TextRetracted, ToolFinished, ToolStarted, build_options, stream_agent
from slotty.calcom import INACTIVE_STATUSES, CalApiError, CalClient
from slotty.clock import format_moment
from slotty.config import Settings
from slotty.db import ChatMessage, ConversationRepository, PendingAction
from slotty.offers import offer_event, rank_slots
from slotty.state import SlotOffer, SlotQuery, Undo
from slotty.tools import OfferRequest, TurnContext, create_offer
from slotty.ui import ChatEvent, UndoView

TOOL_LABELS = {
    "list_bookings": "Checking your bookings",
    "list_event_types": "Looking up your meeting types",
    "offer_slots": "Checking your open times",
    "propose_booking": "Checking that time",
    "propose_cancellation": "Preparing the cancellation",
    "propose_reschedule": "Checking the new time",
    "offer_bookings": "Finding the matching meetings",
    "show_agenda": "Loading your schedule",
    "save_preferences": "Saving your preferences",
}
UNDO_WINDOW = timedelta(seconds=30)
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class SlotPick(BaseModel):
    kind: Literal["slot"] = "slot"
    offer_id: UUID
    start: AwareDatetime


class BookingPick(BaseModel):
    kind: Literal["booking"] = "booking"
    booking_uid: str
    intent: Literal["cancel", "reschedule"]


class UndoPick(BaseModel):
    kind: Literal["undo"] = "undo"
    undo_id: UUID


Pick = Annotated[SlotPick | BookingPick | UndoPick, Field(discriminator="kind")]


class ChatTurn(BaseModel):
    conversation_id: UUID
    message: str | None = None
    decision: Literal["confirm", "decline"] | None = None
    action_id: UUID | None = None
    attendee: Person | None = None
    pick: Pick | None = None


class Turn:
    def __init__(
        self,
        turn: ChatTurn,
        repo: ConversationRepository,
        session_store: SessionStore,
        settings: Settings,
        context: TurnContext,
        resume: bool,
    ) -> None:
        self.turn, self.repo, self.session_store, self.settings = turn, repo, session_store, settings
        self.context, self.resume = context, resume
        self.conversation_id = turn.conversation_id
        self.timezone = context.timezone

    async def record(self, event: ChatEvent) -> ChatEvent:
        message = ChatMessage.model_validate({"role": event.type, "body": event.model_dump(mode="json")})
        await self.repo.add_message(self.conversation_id, message)
        return event

    def note(self, text: str) -> None:
        self.context.state.notes.append(text)

    async def show_proposal(self, proposal_summary: str, event: ChatEvent) -> ChatEvent:
        self.note(f"A confirm card is open: {proposal_summary}")
        return await self.record(event)

    async def pick(self, pick: SlotPick | BookingPick | UndoPick) -> AsyncGenerator[ChatEvent]:
        state = self.context.state
        match pick:
            case SlotPick(offer_id=offer_id, start=start):
                offer = state.offer
                if offer is None or offer.id != offer_id or start not in offer.slots:
                    yield ChatEvent(type="error", text="Those times are out of date. Ask again for fresh ones.")
                    return
                proposal = (
                    reschedule_proposal(offer.booking, start, self.timezone)
                    if offer.booking
                    else book_proposal(
                        offer.event_type_id,
                        offer.title,
                        offer.query.duration_minutes,
                        start,
                        offer.attendee,
                        offer.attendee_options,
                        self.timezone,
                    )
                )
                offer.picked = start
                action_id = await self.repo.save_proposal(self.conversation_id, proposal)
                self.note(f"The user tapped {format_moment(start, self.timezone)}.")
                yield await self.show_proposal(
                    proposal.summary,
                    ChatEvent(type="proposal", action_id=action_id, text=proposal.summary, card=proposal.card),
                )
            case BookingPick(booking_uid=uid, intent=intent):
                yield ChatEvent(type="status", text="Checking that meeting")
                booking = await self.context.cal.get_booking(uid)
                if booking.status in INACTIVE_STATUSES:
                    yield ChatEvent(type="error", text=f"That meeting is already {booking.status}.")
                    return
                ref = BookingRef.from_booking(booking)
                if intent == "cancel":
                    proposal = cancel_proposal(ref, "Cancelled by the host", self.timezone)
                    action_id = await self.repo.save_proposal(self.conversation_id, proposal)
                    yield await self.show_proposal(
                        proposal.summary,
                        ChatEvent(type="proposal", action_id=action_id, text=proposal.summary, card=proposal.card),
                    )
                else:
                    choice = state.choice if state.choice and uid in state.choice.booking_uids else None
                    yield ChatEvent(type="status", text=TOOL_LABELS["offer_slots"])
                    await create_offer(
                        self.context,
                        OfferRequest(
                            booking_uid=uid,
                            start_date=choice.start_date if choice else None,
                            end_date=choice.end_date if choice else None,
                            time_of_day=choice.time_of_day if choice else None,
                        ),
                    )
                    self.note(f"The user chose to reschedule “{ref.title}” (booking_uid {uid}); new times are shown.")
                    for block in self.context.blocks:
                        yield await self.record(block)
            case UndoPick(undo_id=undo_id):
                undo = state.undo
                if undo is None or undo.id != undo_id or self.context.now > undo.expires_at:
                    yield ChatEvent(type="error", text="The undo window has closed.")
                    return
                state.undo = None
                yield ChatEvent(type="status", text="Undoing")
                try:
                    executed = await execute(undo.action, self.context.cal, self.timezone)
                except SlotTaken:
                    result = "Couldn't undo: the original time is no longer free."
                    yield await self.record(
                        ChatEvent(type="undone", action_id=undo.action_id, status="failed", text=result)
                    )
                    self.note(f"The user tapped Undo, but it failed: {result}")
                    return
                state.last_booking = BookingRef.from_booking(executed.booking)
                self.note(f"The user tapped Undo and cal.com accepted it: {executed.text}")
                yield await self.record(
                    ChatEvent(type="undone", action_id=undo.action_id, status="confirmed", text=executed.text)
                )

    def alternatives(self, pending: PendingAction, taken: SlotTaken, booking: BookingRef | None) -> SlotOffer:
        action = pending.action
        assert not isinstance(action, CancelAction)
        base = self.context.state.offer
        start_date = taken.start.astimezone(self.timezone).date()
        query = SlotQuery(
            duration_minutes=pending.card.duration_minutes,
            start_date=start_date,
            end_date=start_date + timedelta(days=6),
            time_of_day=base.query.time_of_day if base else None,
        )
        slots, _ = rank_slots(taken.open_slots, [], query, self.context.preferences, self.timezone)
        if isinstance(action, BookAction):
            event_type_id = action.event_type_id
        else:
            assert booking is not None
            event_type_id = booking.event_type_id
        attendee = (
            Person(name=action.attendee_name, email=action.attendee_email, timezone=action.attendee_timezone)
            if isinstance(action, BookAction) and action.attendee_name and action.attendee_email
            else None
        )
        return SlotOffer(
            query=query,
            event_type_id=event_type_id,
            title=pending.card.title,
            attendee_name=attendee.name if attendee else (booking.who if booking else None),
            attendee=attendee,
            attendee_options=pending.card.attendee_options if attendee is None else [],
            booking=booking,
            slots=slots,
        )

    async def confirm(self, pending: PendingAction) -> AsyncGenerator[ChatEvent]:
        state = self.context.state
        action = pending.action
        if isinstance(action, BookAction) and action.attendee_email is None:
            attendee = self.turn.attendee
            if attendee is None:
                yield ChatEvent(type="error", text="Choose who the meeting is with on the card first.")
                return
            elif not EMAIL_PATTERN.match(attendee.email):
                yield ChatEvent(type="error", text=f"“{attendee.email}” doesn't look like an email address.")
                return
            else:
                action = action.model_copy(
                    update={
                        "attendee_name": attendee.name.strip() or attendee.email.split("@")[0],
                        "attendee_email": attendee.email.strip(),
                        "attendee_timezone": attendee.timezone or action.attendee_timezone,
                    }
                )
                await self.repo.update_action(pending.id, action)
        yield ChatEvent(
            type="status", text="Cancelling" if isinstance(action, CancelAction) else "Making sure it's still free"
        )
        try:
            executed = await execute(action, self.context.cal, self.timezone)
        except SlotTaken as taken:
            result = "That time was just taken, so nothing changed."
            await self.repo.resolve_action(pending.id, "failed", result)
            yield await self.record(ChatEvent(type="outcome", action_id=pending.id, status="failed", text=result))
            booking = (
                BookingRef.from_booking(await self.context.cal.get_booking(action.booking_uid))
                if isinstance(action, RescheduleAction)
                else None
            )
            offer = self.alternatives(pending, taken, booking)
            state.offer = offer
            self.note(f"The user confirmed “{pending.summary}” but the time had just been taken; new times are shown.")
            yield await self.record(
                offer_event(offer, self.timezone, None, "That time was just taken. Next open times:")
            )
            return
        except (CalApiError, httpx.HTTPError) as error:
            await self.repo.resolve_action(pending.id, "failed", str(error))
            self.note(f"The user confirmed “{pending.summary}” but cal.com rejected it: {error}")
            yield await self.record(ChatEvent(type="outcome", action_id=pending.id, status="failed", text=str(error)))
            return
        await self.repo.resolve_action(pending.id, "confirmed", executed.text)
        state.offer = None
        state.choice = None
        state.last_booking = None if isinstance(action, CancelAction) else BookingRef.from_booking(executed.booking)
        state.undo = (
            Undo(
                action_id=pending.id,
                action=executed.undo,
                label=executed.undo_label or "Undo",
                expires_at=self.context.now + UNDO_WINDOW,
            )
            if executed.undo
            else None
        )
        self.note(f"The user confirmed: {pending.summary} cal.com accepted it: {executed.text}")
        undo_view = (
            UndoView(undo_id=state.undo.id, label=state.undo.label, expires_at=state.undo.expires_at)
            if state.undo
            else None
        )
        yield await self.record(
            ChatEvent(type="outcome", action_id=pending.id, status="confirmed", text=executed.text, undo=undo_view)
        )

    async def decline(self, pending: PendingAction) -> ChatEvent:
        await self.repo.resolve_action(pending.id, "declined", None)
        return await self.record(
            ChatEvent(type="outcome", action_id=pending.id, status="declined", text="Not confirmed. Nothing changed.")
        )

    async def converse(self, prompt: str) -> AsyncGenerator[ChatEvent]:
        notes = self.context.state.notes
        if notes:
            prompt = "[Slotty] Since your last reply:\n" + "\n".join(f"- {note}" for note in notes) + f"\n\n{prompt}"
            self.context.state.notes = []
        options = build_options(self.settings, self.session_store, self.conversation_id, self.resume, self.context)
        reply = ""
        flushed = 0
        proposal_event: ChatEvent | None = None
        yield ChatEvent(type="status", text="Reading your request")
        try:
            async for event in stream_agent(prompt, options):
                match event:
                    case TextDelta(text=text) if self.context.blocks or self.context.proposals:
                        continue
                    case TextDelta(text=text):
                        reply += text
                        yield ChatEvent(type="text", text=text)
                    case TextRetracted():
                        reply = ""
                        yield ChatEvent(type="retract")
                    case ToolStarted(name=name):
                        yield ChatEvent(type="status", text=TOOL_LABELS.get(name, "Working"))
                    case ToolFinished():
                        for block in self.context.blocks[flushed:]:
                            yield await self.record(block)
                        flushed = len(self.context.blocks)
            for block in self.context.blocks[flushed:]:
                yield await self.record(block)
            flushed = len(self.context.blocks)
        except ClaudeSDKError as error:
            yield ChatEvent(type="error", text=f"The assistant hit an error: {error}")
        finally:
            if reply:
                await self.repo.add_message(self.conversation_id, ChatMessage(role="assistant", body={"text": reply}))
            if self.context.proposals:
                proposal = self.context.proposals[-1]
                action_id = await self.repo.save_proposal(self.conversation_id, proposal)
                proposal_event = await self.show_proposal(
                    proposal.summary,
                    ChatEvent(type="proposal", action_id=action_id, text=proposal.summary, card=proposal.card),
                )
        if proposal_event:
            yield proposal_event

    async def run(self, pending: PendingAction | None) -> AsyncGenerator[ChatEvent]:
        turn = self.turn
        message = (turn.message or "").strip()
        if turn.pick:
            try:
                async with aclosing(self.pick(turn.pick)) as events:
                    async for event in events:
                        yield event
            except (CalApiError, ValueError, httpx.HTTPError) as error:
                yield ChatEvent(type="error", text=str(error))
        elif turn.decision and (pending is None or pending.id != turn.action_id):
            yield ChatEvent(type="error", text="That request is no longer open, so nothing was changed.")
        elif pending and (turn.decision == "confirm" or (turn.decision is None and is_explicit_yes(message))):
            async with aclosing(self.confirm(pending)) as events:
                async for event in events:
                    yield event
        elif pending and turn.decision == "decline":
            self.note(f"The user dismissed the card, so nothing changed: {pending.summary}")
            yield await self.decline(pending)
        elif pending:
            yield await self.decline(pending)
            prompt = f"[Slotty] The user did not confirm this, so nothing changed: {pending.summary}\n"
            async with aclosing(self.converse(prompt + f"The user's reply: {message}")) as events:
                async for event in events:
                    yield event
        else:
            async with aclosing(self.converse(message)) as events:
                async for event in events:
                    yield event


async def run_turn(
    turn: ChatTurn,
    repo: ConversationRepository,
    session_store: SessionStore,
    cal: CalClient,
    settings: Settings,
    now: datetime,
) -> AsyncIterator[ChatEvent]:
    conversation_id = turn.conversation_id
    resume = await repo.ensure(conversation_id)
    context = TurnContext(
        cal=cal,
        timezone=settings.timezone,
        default_event_type_id=settings.cal_event_type_id,
        now=now,
        state=await repo.state(conversation_id),
        preferences=await repo.preferences(),
    )
    preferences_before = context.preferences.model_copy()
    pending = await repo.open_action(conversation_id)
    message = (turn.message or "").strip()
    if message:
        await repo.add_message(conversation_id, ChatMessage(role="user", body={"text": message}))
    else:
        assert turn.decision is not None or turn.pick is not None, "a turn needs a message, a decision or a pick"
    try:
        async with aclosing(Turn(turn, repo, session_store, settings, context, resume).run(pending)) as events:
            async for event in events:
                yield event
    finally:
        await repo.save_state(conversation_id, context.state)
        if context.preferences != preferences_before:
            await repo.save_preferences(context.preferences)
    yield ChatEvent(type="done")
