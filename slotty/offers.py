from datetime import date, datetime, time, timedelta
from itertools import groupby
from zoneinfo import ZoneInfo

from slotty.actions import BookingRef, Person
from slotty.calcom import CalClient, EventType
from slotty.clock import day_start, format_clock, format_moment
from slotty.state import Preferences, SlotOffer, SlotQuery, TimeOfDay
from slotty.ui import BookingRow, ChatEvent, OfferView, SlotButton

TIME_OF_DAY_WINDOWS: dict[TimeOfDay, tuple[time, time]] = {
    "morning": (time(9), time(12)),
    "afternoon": (time(12), time(18)),
    "evening": (time(17), time(20)),
}
TIME_OF_DAY_ANCHORS: dict[TimeOfDay, time] = {"morning": time(10), "afternoon": time(14), "evening": time(17, 30)}
WORKDAY_START = time(9)
WORKDAY_END = time(18)
DEFAULT_MINUTES = 30
DEFAULT_BUSINESS_DAYS = 5
OFFER_SIZE = 3
SAME_DAY_GAP = timedelta(hours=1)


def next_business_days(today: date, count: int) -> tuple[date, date]:
    days: list[date] = []
    day = today
    while len(days) < count:
        day += timedelta(days=1)
        if day.weekday() < 5:
            days.append(day)
        else:
            continue
    return days[0], days[-1]


def minutes_of_day(moment: time) -> int:
    return moment.hour * 60 + moment.minute


def spread(slots: list[datetime], anchor: time, timezone: ZoneInfo, count: int) -> list[datetime]:
    by_day = [
        sorted(
            day_slots,
            key=lambda slot: (
                abs(minutes_of_day(slot.astimezone(timezone).time()) - minutes_of_day(anchor)),
                slot,
            ),
        )
        for _, day_slots in groupby(slots, key=lambda slot: slot.astimezone(timezone).date())
    ]
    picked: list[datetime] = []
    while len(picked) < count and any(by_day):
        for day_slots in by_day:
            usable = [slot for slot in day_slots if all(abs(slot - other) >= SAME_DAY_GAP for other in picked)]
            day_slots[:] = usable[1:]
            if usable and len(picked) < count:
                picked.append(usable[0])
            else:
                continue
    return picked


def rank_slots(
    slots: list[datetime],
    busy: list[tuple[datetime, datetime]],
    query: SlotQuery,
    preferences: Preferences,
    timezone: ZoneInfo,
) -> tuple[list[datetime], bool]:
    length = timedelta(minutes=query.duration_minutes)
    buffer = timedelta(minutes=preferences.buffer_minutes or 0)
    window = TIME_OF_DAY_WINDOWS[query.time_of_day] if query.time_of_day else None
    day_open = preferences.earliest_start or WORKDAY_START
    day_close = max(WORKDAY_END, window[1]) if window else WORKDAY_END

    def fits(slot: datetime) -> bool:
        local = slot.astimezone(timezone)
        local_end = local + length
        return (
            query.start_date <= local.date() <= query.end_date
            and local.time() >= day_open
            and local_end.date() == local.date()
            and local_end.time() <= day_close
            and (query.not_before is None or local.time() >= query.not_before)
            and (query.not_after is None or local.time() <= query.not_after)
            and all(slot + length + buffer <= busy_start or slot - buffer >= busy_end for busy_start, busy_end in busy)
        )

    candidates = [slot for slot in sorted(set(slots)) if fits(slot)]
    preferred = [
        slot for slot in candidates if window is None or window[0] <= slot.astimezone(timezone).time() < window[1]
    ]
    others = [slot for slot in candidates if slot not in preferred]
    anchor = TIME_OF_DAY_ANCHORS[query.time_of_day] if query.time_of_day else query.prefer_time or day_open
    picked = spread(preferred, anchor, timezone, OFFER_SIZE)
    extra = spread(others, anchor, timezone, OFFER_SIZE - len(picked))
    return sorted(picked + extra), bool(extra)


async def open_slots(
    cal: CalClient,
    query: SlotQuery,
    event_type_id: int,
    booking_uid: str | None,
    preferences: Preferences,
    now: datetime,
    timezone: ZoneInfo,
) -> tuple[list[datetime], bool]:
    range_start = max(now, day_start(query.start_date, timezone))
    range_end = day_start(query.end_date + timedelta(days=1), timezone)
    if range_end <= range_start:
        raise ValueError(f"{query.start_date:%a, %b %-d} – {query.end_date:%a, %b %-d} is in the past.")
    else:
        slots = await cal.get_slots(event_type_id, range_start, range_end, timezone, booking_uid)
        buffer = timedelta(minutes=preferences.buffer_minutes or 0)
        busy = (
            [
                (booking.start, booking.end)
                for booking in await cal.list_bookings(range_start - buffer, range_end + buffer)
                if booking.uid != booking_uid
            ]
            if buffer
            else []
        )
        return rank_slots(slots, busy, query, preferences, timezone)


async def event_type_for_length(cal: CalClient, minutes: int, default_event_type_id: int) -> EventType:
    event_types = await cal.list_event_types()
    matches = sorted(
        (event_type for event_type in event_types if event_type.length_in_minutes == minutes),
        key=lambda event_type: (event_type.id != default_event_type_id, event_type.hidden),
    )
    if not matches:
        lengths = ", ".join(str(length) for length in sorted({event.length_in_minutes for event in event_types}))
        raise ValueError(f"No event type is {minutes} min long. Available lengths: {lengths} min.")
    else:
        return matches[0]


async def find_contacts(cal: CalClient, name: str, now: datetime) -> list[Person]:
    bookings = await cal.list_bookings(now - timedelta(days=180), now + timedelta(days=60))
    tokens = name.lower().split()
    people: dict[str, Person] = {}
    for booking in bookings:
        for attendee in booking.attendees:
            words = attendee.name.lower().split()
            if all(any(word.startswith(token) for word in words) for token in tokens):
                people[attendee.email.lower()] = Person(
                    name=attendee.name, email=attendee.email, timezone=attendee.time_zone
                )
            else:
                continue
    return list(people.values())


def zone_label(moment: datetime, timezone: ZoneInfo) -> str:
    return f"{moment.astimezone(timezone):%Z}"


def range_label(query: SlotQuery) -> str:
    if query.start_date == query.end_date:
        return f"{query.start_date:%a, %b %-d}"
    else:
        return f"{query.start_date:%a, %b %-d} – {query.end_date:%a, %b %-d}"


def copy_text(offer: SlotOffer, timezone: ZoneInfo) -> str | None:
    if not offer.slots:
        return None
    else:
        name = offer.attendee.name if offer.attendee else offer.attendee_name or ""
        first_name = name.split(" ")[0]
        other_zone = (
            ZoneInfo(offer.attendee.timezone)
            if offer.attendee and offer.attendee.timezone and offer.attendee.timezone != timezone.key
            else None
        )
        ask = (
            f"Could we move “{offer.booking.title}” to one of these?"
            if offer.booking
            else f"Would any of these work for a {offer.query.duration_minutes}-min call?"
        )
        lines = [f"Hi {first_name}," if first_name else "Hi,", ask]
        for slot in offer.slots:
            theirs = (
                f" ({format_clock(slot.astimezone(other_zone))} {zone_label(slot, other_zone)} for you)"
                if other_zone
                else ""
            )
            lines.append(f"- {format_moment(slot, timezone)}{theirs}")
        lines.append("Happy to find another time if none of these fit.")
        return "\n".join(lines)


def offer_event(
    offer: SlotOffer, timezone: ZoneInfo, now: datetime, defaults: str | None, note: str | None
) -> ChatEvent:
    who = offer.attendee.name if offer.attendee else offer.attendee_name
    subject = (
        f"New time for “{offer.booking.title}”"
        if offer.booking
        else f"{offer.query.duration_minutes} min{f' with {who}' if who else ''}"
    )
    time_of_day = offer.query.time_of_day
    plural = "" if offer.query.start_date == offer.query.end_date else "s"
    parts = [
        subject,
        range_label(offer.query),
        *([time_of_day + plural] if time_of_day else []),
        f"times in {zone_label(now, timezone)}",
    ]
    view = OfferView(
        offer_id=offer.id,
        heading=" · ".join(parts),
        defaults=defaults,
        note=note,
        slots=[
            SlotButton(
                start=slot,
                day=f"{slot.astimezone(timezone):%a, %b %-d}",
                clock=f"{format_clock(slot.astimezone(timezone))} {zone_label(slot, timezone)}",
            )
            for slot in offer.slots
        ],
        copy_text=copy_text(offer, timezone),
    )
    return ChatEvent(type="offer", offer=view)


def booking_row(booking: BookingRef, timezone: ZoneInfo) -> BookingRow:
    start = booking.start.astimezone(timezone)
    return BookingRow(
        uid=booking.uid,
        day=f"{start:%a, %b %-d}",
        clock=f"{format_clock(start)}–{format_clock(booking.end.astimezone(timezone))} {zone_label(start, timezone)}",
        title=booking.title,
        who=booking.who,
    )
