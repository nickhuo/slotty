from datetime import timedelta

import httpx
import pytest
import respx

from slotty.calcom import CalApiError, CalClient
from slotty.config import Settings
from tests.conftest import NOW, TIMEZONE
from tests.fake_cal import API_KEY, FakeCal


async def test_each_endpoint_sends_its_own_api_version(cal: CalClient, fake_cal: FakeCal) -> None:
    uid = fake_cal.add_booking("Sync", NOW + timedelta(hours=5), 30, "Priya", "priya@x.com")
    await cal.list_bookings(NOW, NOW + timedelta(days=1))
    await cal.get_booking(uid)
    await cal.list_event_types()
    await cal.get_slots(1001, NOW, NOW + timedelta(days=1), TIMEZONE)
    await cal.create_booking(1001, NOW.replace(hour=11), "Dana", "dana@x.com", "America/Los_Angeles")
    await cal.reschedule_booking(uid, NOW.replace(hour=16))
    await cal.cancel_booking(uid, "conflict")
    assert [(call.method, call.path, call.api_version) for call in fake_cal.calls] == [
        ("GET", "/bookings", "2026-05-01"),
        ("GET", f"/bookings/{uid}", "2026-02-25"),
        ("GET", "/event-types", "2026-06-12"),
        ("GET", "/slots", "2024-09-04"),
        ("POST", "/bookings", "2026-02-25"),
        ("POST", f"/bookings/{uid}/reschedule", "2026-02-25"),
        ("POST", f"/bookings/{uid}/cancel", "2026-02-25"),
    ]


async def test_list_bookings_follows_cursor_and_drops_cancelled(cal: CalClient, fake_cal: FakeCal) -> None:
    for hour in (16, 9, 13, 11, 15):
        fake_cal.add_booking(f"Meeting at {hour}", NOW.replace(hour=hour) + timedelta(days=1), 30, "A", "a@x.com")
    fake_cal.bookings[1]["status"] = "cancelled"
    bookings = await cal.list_bookings(NOW, NOW + timedelta(days=2))
    assert [booking.title for booking in bookings] == [
        "Meeting at 11",
        "Meeting at 13",
        "Meeting at 15",
        "Meeting at 16",
    ]
    list_calls = [call for call in fake_cal.calls if call.path == "/bookings"]
    assert [call.params.get("cursor") for call in list_calls] == [None, "2", "4"]
    assert list_calls[0].params["afterStart"] == "2026-12-15T18:00:00Z"
    assert list_calls[0].params["beforeEnd"] == "2026-12-17T18:00:00Z"


async def test_create_booking_sends_utc_start_and_attendee_timezone(cal: CalClient, fake_cal: FakeCal) -> None:
    booking = await cal.create_booking(1001, NOW.replace(hour=14), "Dana Lee", "dana@lee.com", "Europe/London")
    assert fake_cal.writes()[0].body == {
        "eventTypeId": 1001,
        "start": "2026-12-15T22:00:00Z",
        "attendee": {"name": "Dana Lee", "email": "dana@lee.com", "timeZone": "Europe/London"},
    }
    assert booking.start == NOW.replace(hour=14)


async def test_slots_query_uses_utc_bounds_and_reschedule_uid(cal: CalClient, fake_cal: FakeCal) -> None:
    slots = await cal.get_slots(1001, NOW, NOW.replace(hour=12), TIMEZONE, booking_uid_to_reschedule="bk_9")
    assert fake_cal.calls[0].params == {
        "eventTypeId": "1001",
        "start": "2026-12-15T18:00:00Z",
        "end": "2026-12-15T20:00:00Z",
        "timeZone": "America/Los_Angeles",
        "bookingUidToReschedule": "bk_9",
    }
    assert [slot.astimezone(TIMEZONE).strftime("%H:%M") for slot in slots] == ["10:00", "10:30", "11:00", "11:30"]


async def test_slots_accept_plain_string_items(settings: Settings) -> None:
    cal = CalClient(httpx.AsyncClient(base_url=settings.cal_api_base_url), API_KEY)
    with respx.mock() as router:
        router.get("https://cal.test/v2/slots").respond(
            json={"status": "success", "data": {"2026-12-16": ["2026-12-16T09:00:00.000-08:00"]}}
        )
        slots = await cal.get_slots(1001, NOW, NOW + timedelta(days=1), TIMEZONE)
    assert [slot.isoformat() for slot in slots] == ["2026-12-16T09:00:00-08:00"]


async def test_non_2xx_raises_with_the_api_message(cal: CalClient, fake_cal: FakeCal) -> None:
    fake_cal.fail_next_write = (400, "User either already has booking at this time or is not available")
    with pytest.raises(CalApiError) as error:
        await cal.create_booking(1001, NOW.replace(hour=14), "Dana", "dana@x.com", "UTC")
    assert error.value.status_code == 400
    assert "already has booking" in str(error.value)


async def test_error_message_falls_back_to_body_text(settings: Settings) -> None:
    cal = CalClient(httpx.AsyncClient(base_url=settings.cal_api_base_url), API_KEY)
    with respx.mock() as router:
        router.get("https://cal.test/v2/bookings/missing").mock(return_value=httpx.Response(502, text="Bad gateway"))
        with pytest.raises(CalApiError, match="HTTP 502: Bad gateway"):
            await cal.get_booking("missing")
