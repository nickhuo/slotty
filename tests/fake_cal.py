import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

import httpx
import respx

BASE_URL = "https://cal.test/v2"
API_KEY = "test-key"
CLIENT_ID = "slotty-client"
CLIENT_SECRET = "slotty-secret"
AUTH_CODE = "good-code"
REDIRECT_URI = "http://slotty.test/api/oauth/callback"
HOST_TIMEZONE = ZoneInfo("America/Los_Angeles")
EVENT_TYPES = [
    {"id": 1001, "title": "30 Min Meeting", "slug": "30min", "lengthInMinutes": 30, "hidden": False},
    {"id": 1002, "title": "Intro Call", "slug": "intro", "lengthInMinutes": 45, "hidden": False},
    {"id": 1003, "title": "Deep Dive", "slug": "deep-dive", "lengthInMinutes": 60, "hidden": False},
]
PAGE_SIZE = 2


@dataclass
class RecordedCall:
    method: str
    path: str
    api_version: str
    params: dict[str, str]
    body: dict[str, object] | None


@dataclass
class FakeCal:
    bookings: list[dict[str, object]] = field(default_factory=list)
    calls: list[RecordedCall] = field(default_factory=list)
    fail_next_write: tuple[int, str] | None = None
    counter: int = 0
    refresh_token: str | None = None
    token_grants: list[dict[str, object]] = field(default_factory=list)

    def add_booking(
        self, title: str, start: datetime, minutes: int, attendee: str, email: str, event_type_id: int = 1001
    ) -> str:
        self.counter += 1
        uid = f"bk_{self.counter:03d}"
        self.bookings.append(
            {
                "id": self.counter,
                "uid": uid,
                "title": title,
                "status": "accepted",
                "start": iso(start),
                "end": iso(start + timedelta(minutes=minutes)),
                "duration": minutes,
                "attendees": [{"name": attendee, "email": email, "timeZone": "America/New_York"}],
                "eventType": {"id": event_type_id, "slug": event_slug(event_type_id)},
            }
        )
        return uid

    def writes(self) -> list[RecordedCall]:
        return [call for call in self.calls if call.method == "POST"]

    def booking(self, uid: str) -> dict[str, object]:
        return next(booking for booking in self.bookings if booking["uid"] == uid)

    def busy(self, ignore_uid: str | None) -> list[tuple[datetime, datetime]]:
        return [
            (parse(str(booking["start"])), parse(str(booking["end"])))
            for booking in self.bookings
            if booking["status"] == "accepted" and booking["uid"] != ignore_uid
        ]

    def open_slots(self, event_type_id: int, start: datetime, end: datetime, ignore_uid: str | None) -> list[datetime]:
        minutes = event_length(event_type_id)
        busy = self.busy(ignore_uid)
        slots: list[datetime] = []
        day = start.astimezone(HOST_TIMEZONE).date()
        while datetime.combine(day, time.min, tzinfo=HOST_TIMEZONE) < end:
            if day.weekday() < 5:
                slot = datetime.combine(day, time(9), tzinfo=HOST_TIMEZONE)
                while slot + timedelta(minutes=minutes) <= datetime.combine(day, time(17), tzinfo=HOST_TIMEZONE):
                    slot_end = slot + timedelta(minutes=minutes)
                    is_free = all(slot_end <= busy_start or slot >= busy_end for busy_start, busy_end in busy)
                    if start <= slot < end and is_free:
                        slots.append(slot)
                    slot += timedelta(minutes=30)
            day += timedelta(days=1)
        return slots

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v2")
        params = dict(request.url.params)
        body = json.loads(request.content) if request.content else None
        if path == "/auth/oauth2/token":
            assert body is not None
            return self.token(body)
        self.calls.append(RecordedCall(request.method, path, request.headers["cal-api-version"], params, body))
        if request.headers["authorization"] != f"Bearer {API_KEY}":
            return httpx.Response(401, json={"status": "error", "error": {"message": "Invalid API Key"}})
        match request.method, path.strip("/").split("/"):
            case "GET", ["bookings"]:
                return self.list_bookings(params)
            case "GET", ["bookings", uid]:
                return self.with_booking(uid, lambda booking: ok(booking))
            case "GET", ["event-types"]:
                return ok(EVENT_TYPES)
            case "GET", ["slots"]:
                return self.slots(params)
            case "POST", ["bookings"]:
                assert body is not None
                return self.write_or_fail(lambda: self.create(body))
            case "POST", ["bookings", uid, "cancel"]:
                return self.write_or_fail(lambda: self.with_booking(uid, lambda booking: self.cancel(booking)))
            case "POST", ["bookings", uid, "reschedule"]:
                assert body is not None
                return self.write_or_fail(
                    lambda: self.with_booking(uid, lambda booking: self.reschedule(booking, body))
                )
            case _:
                return httpx.Response(404, json={"status": "error", "error": {"message": f"no route {path}"}})

    def token(self, body: dict[str, object]) -> httpx.Response:
        self.token_grants.append(body)
        if (body.get("client_id"), body.get("client_secret")) != (CLIENT_ID, CLIENT_SECRET):
            return httpx.Response(
                401, json={"error": "invalid_client", "error_description": "invalid_client_credentials"}
            )
        match body.get("grant_type"):
            case "authorization_code" if (body.get("code"), body.get("redirect_uri")) == (AUTH_CODE, REDIRECT_URI):
                pass
            case "refresh_token" if self.refresh_token and body.get("refresh_token") == self.refresh_token:
                pass
            case "authorization_code":
                return httpx.Response(
                    400, json={"error": "invalid_grant", "error_description": "code_invalid_or_expired"}
                )
            case _:
                return httpx.Response(
                    400, json={"error": "invalid_grant", "error_description": "invalid_refresh_token"}
                )
        self.refresh_token = f"refresh-{len(self.token_grants)}"
        return httpx.Response(
            200,
            json={
                "access_token": API_KEY,
                "token_type": "bearer",
                "refresh_token": self.refresh_token,
                "expires_in": 1800,
                "scope": "BOOKING_READ BOOKING_WRITE EVENT_TYPE_READ",
            },
        )

    def write_or_fail(self, write: Callable[[], httpx.Response]) -> httpx.Response:
        if self.fail_next_write:
            status, message = self.fail_next_write
            self.fail_next_write = None
            return httpx.Response(status, json={"status": "error", "error": {"code": "BadRequest", "message": message}})
        else:
            return write()

    def with_booking(self, uid: str, respond: Callable[[dict[str, object]], httpx.Response]) -> httpx.Response:
        matches = [booking for booking in self.bookings if booking["uid"] == uid]
        if not matches:
            return httpx.Response(404, json={"status": "error", "error": {"message": f"Booking {uid} not found"}})
        else:
            return respond(matches[0])

    def list_bookings(self, params: dict[str, str]) -> httpx.Response:
        after = parse(params["afterStart"])
        before = parse(params["beforeEnd"])
        matching = [
            booking
            for booking in self.bookings
            if parse(str(booking["start"])) >= after and parse(str(booking["end"])) <= before
        ]
        offset = int(params.get("cursor", "0"))
        page = matching[offset : offset + PAGE_SIZE]
        has_more = offset + PAGE_SIZE < len(matching)
        return httpx.Response(
            200,
            json={
                "status": "success",
                "data": page,
                "pagination": {"nextCursor": str(offset + PAGE_SIZE) if has_more else None, "hasMore": has_more},
            },
        )

    def slots(self, params: dict[str, str]) -> httpx.Response:
        timezone = ZoneInfo(params.get("timeZone", "UTC"))
        slots = self.open_slots(
            int(params["eventTypeId"]),
            parse(params["start"]),
            parse(params["end"]),
            params.get("bookingUidToReschedule"),
        )
        days: dict[str, list[dict[str, str]]] = {}
        for slot in slots:
            local = slot.astimezone(timezone)
            days.setdefault(local.date().isoformat(), []).append({"start": local.isoformat(timespec="milliseconds")})
        return ok(days)

    def create(self, body: dict[str, object]) -> httpx.Response:
        start = parse(str(body["start"]))
        event_type_id = int(str(body["eventTypeId"]))
        if start not in self.open_slots(event_type_id, start, start + timedelta(minutes=1), None):
            return httpx.Response(
                400,
                json={
                    "status": "error",
                    "error": {"message": "User either already has booking at this time or is not available"},
                },
            )
        else:
            attendee = body["attendee"]
            assert isinstance(attendee, dict)
            uid = self.add_booking(
                f"{event_title(event_type_id)} between Nick and {attendee['name']}",
                start,
                event_length(event_type_id),
                str(attendee["name"]),
                str(attendee["email"]),
                event_type_id,
            )
            return httpx.Response(201, json={"status": "success", "data": self.booking(uid)})

    def cancel(self, booking: dict[str, object]) -> httpx.Response:
        booking["status"] = "cancelled"
        return ok(booking)

    def reschedule(self, booking: dict[str, object], body: dict[str, object]) -> httpx.Response:
        start = parse(str(body["start"]))
        minutes = int(str(booking["duration"]))
        booking["status"] = "cancelled"
        attendee = booking["attendees"][0]  # pyright: ignore[reportIndexIssue]
        uid = self.add_booking(str(booking["title"]), start, minutes, attendee["name"], attendee["email"])  # pyright: ignore[reportIndexIssue]
        new_booking = self.booking(uid)
        new_booking["rescheduledFromUid"] = booking["uid"]
        return httpx.Response(201, json={"status": "success", "data": new_booking})


def ok(data: object) -> httpx.Response:
    return httpx.Response(200, json={"status": "success", "data": data})


def iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def parse(text: str) -> datetime:
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def event_length(event_type_id: int) -> int:
    return next(int(str(event["lengthInMinutes"])) for event in EVENT_TYPES if event["id"] == event_type_id)


def event_title(event_type_id: int) -> str:
    return next(str(event["title"]) for event in EVENT_TYPES if event["id"] == event_type_id)


def event_slug(event_type_id: int) -> str:
    return next(str(event["slug"]) for event in EVENT_TYPES if event["id"] == event_type_id)


def mount(router: respx.MockRouter, fake: FakeCal) -> None:
    router.route(host="cal.test").mock(side_effect=fake.handle)
