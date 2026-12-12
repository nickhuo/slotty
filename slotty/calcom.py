from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from slotty.clock import to_utc_iso
from slotty.config import Settings

BOOKINGS_LIST_VERSION = "2026-05-01"
BOOKINGS_VERSION = "2026-02-25"
SLOTS_VERSION = "2024-09-04"
EVENT_TYPES_VERSION = "2026-06-12"
INACTIVE_STATUSES = {"cancelled", "rejected"}


class CalModel(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="ignore")


class Attendee(CalModel):
    name: str
    email: str
    time_zone: str


class EventTypeRef(CalModel):
    id: int
    slug: str


class Booking(CalModel):
    uid: str
    title: str
    status: Literal["cancelled", "accepted", "rejected", "pending", "awaiting_host"]
    start: datetime
    end: datetime
    attendees: list[Attendee]
    event_type: EventTypeRef


class EventType(CalModel):
    id: int
    title: str
    slug: str
    length_in_minutes: int
    hidden: bool = False


class CalApiError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(f"cal.com returned HTTP {status_code}: {message}")
        self.status_code = status_code
        self.message = message


class CalClient:
    def __init__(self, http: httpx.AsyncClient) -> None:
        self.http = http

    @classmethod
    def from_settings(cls, settings: Settings) -> "CalClient":
        return cls(
            httpx.AsyncClient(
                base_url=settings.cal_api_base_url,
                headers={"Authorization": f"Bearer {settings.cal_api_key}"},
                timeout=20,
            )
        )

    async def send(
        self,
        method: str,
        path: str,
        api_version: str,
        params: dict[str, str | int] | None = None,
        json: dict[str, object] | None = None,
    ) -> httpx.Response:
        response = await self.http.request(
            method, path, headers={"cal-api-version": api_version}, params=params, json=json
        )
        if response.is_success:
            return response
        else:
            raise CalApiError(response.status_code, error_message(response))

    async def list_bookings(self, after_start: datetime, before_end: datetime) -> list[Booking]:
        bookings: list[Booking] = []
        cursor: str | None = None
        while True:
            params: dict[str, str | int] = {
                "afterStart": to_utc_iso(after_start),
                "beforeEnd": to_utc_iso(before_end),
                "sortStart": "asc",
                "limit": 100,
            }
            response = await self.send(
                "GET", "/bookings", BOOKINGS_LIST_VERSION, params=params | ({"cursor": cursor} if cursor else {})
            )
            body = response.json()
            bookings.extend(Booking.model_validate(item) for item in body["data"])
            cursor = body["pagination"]["nextCursor"]
            if not body["pagination"]["hasMore"] or cursor is None:
                break
            else:
                continue
        active = [booking for booking in bookings if booking.status not in INACTIVE_STATUSES]
        return sorted(active, key=lambda booking: booking.start)

    async def get_booking(self, uid: str) -> Booking:
        response = await self.send("GET", f"/bookings/{uid}", BOOKINGS_VERSION)
        return Booking.model_validate(response.json()["data"])

    async def list_event_types(self) -> list[EventType]:
        response = await self.send("GET", "/event-types", EVENT_TYPES_VERSION)
        return [EventType.model_validate(item) for item in response.json()["data"]]

    async def get_slots(
        self,
        event_type_id: int,
        start: datetime,
        end: datetime,
        timezone: ZoneInfo,
        booking_uid_to_reschedule: str | None = None,
    ) -> list[datetime]:
        params: dict[str, str | int] = {
            "eventTypeId": event_type_id,
            "start": to_utc_iso(start),
            "end": to_utc_iso(end),
            "timeZone": timezone.key,
        } | ({"bookingUidToReschedule": booking_uid_to_reschedule} if booking_uid_to_reschedule else {})
        response = await self.send("GET", "/slots", SLOTS_VERSION, params=params)
        days: dict[str, list[dict[str, str] | str]] = response.json()["data"]
        starts = [
            datetime.fromisoformat(slot if isinstance(slot, str) else slot["start"])
            for day_slots in days.values()
            for slot in day_slots
        ]
        return sorted(starts)

    async def create_booking(
        self, event_type_id: int, start: datetime, attendee_name: str, attendee_email: str, attendee_timezone: str
    ) -> Booking:
        payload: dict[str, object] = {
            "eventTypeId": event_type_id,
            "start": to_utc_iso(start),
            "attendee": {"name": attendee_name, "email": attendee_email, "timeZone": attendee_timezone},
        }
        response = await self.send("POST", "/bookings", BOOKINGS_VERSION, json=payload)
        return Booking.model_validate(response.json()["data"])

    async def cancel_booking(self, uid: str, reason: str) -> Booking:
        response = await self.send(
            "POST", f"/bookings/{uid}/cancel", BOOKINGS_VERSION, json={"cancellationReason": reason}
        )
        return Booking.model_validate(response.json()["data"])

    async def reschedule_booking(self, uid: str, start: datetime) -> Booking:
        response = await self.send(
            "POST", f"/bookings/{uid}/reschedule", BOOKINGS_VERSION, json={"start": to_utc_iso(start)}
        )
        return Booking.model_validate(response.json()["data"])


def error_message(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text[:300] or response.reason_phrase
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict) and error.get("message"):
        return str(error["message"])
    elif isinstance(body, dict) and body.get("message"):
        return str(body["message"])
    else:
        return str(body)[:300]
