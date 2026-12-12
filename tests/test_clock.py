from datetime import UTC, date, datetime

import pytest

from slotty.clock import calendar_context, format_moment, format_span, parse_local, parse_local_range, to_utc_iso
from tests.conftest import NOW, TIMEZONE


def test_naive_local_time_is_read_in_user_timezone() -> None:
    assert to_utc_iso(parse_local("2026-12-17T14:00", TIMEZONE)) == "2026-12-17T22:00:00Z"


def test_offset_time_is_converted_into_user_timezone() -> None:
    parsed = parse_local("2026-12-17T14:00:00-05:00", TIMEZONE)
    assert (parsed.hour, parsed.tzinfo) == (11, TIMEZONE)
    assert to_utc_iso(parsed) == "2026-12-17T19:00:00Z"


@pytest.mark.parametrize(
    ("local", "expected_utc"),
    [
        ("2026-03-06T10:00", "2026-03-06T18:00:00Z"),
        ("2026-03-09T10:00", "2026-03-09T17:00:00Z"),
        ("2026-10-30T10:00", "2026-10-30T17:00:00Z"),
        ("2026-11-02T10:00", "2026-11-02T18:00:00Z"),
    ],
)
def test_daylight_saving_changes_the_utc_offset(local: str, expected_utc: str) -> None:
    assert to_utc_iso(parse_local(local, TIMEZONE)) == expected_utc


def test_date_only_range_end_is_inclusive_of_that_day() -> None:
    start, end = parse_local_range("2026-12-16", "2026-12-16", TIMEZONE)
    assert (to_utc_iso(start), to_utc_iso(end)) == ("2026-12-16T08:00:00Z", "2026-12-17T08:00:00Z")


def test_datetime_range_end_is_exact() -> None:
    start, end = parse_local_range("2026-12-15T12:00", "2026-12-15T17:00", TIMEZONE)
    assert (start.hour, end.hour) == (12, 17)


def test_range_must_move_forward() -> None:
    with pytest.raises(ValueError, match="must be after"):
        parse_local_range("2026-12-16T15:00", "2026-12-16T09:00", TIMEZONE)


def test_utc_iso_drops_microseconds_and_uses_z() -> None:
    assert to_utc_iso(datetime(2026, 12, 16, 23, 30, 5, 123456, tzinfo=UTC)) == "2026-12-16T23:30:05Z"


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [
        ("2026-12-16T15:30", "2026-12-16T16:00", "Wed, Dec 16, 3:30–4:00 PM PST"),
        ("2026-12-16T11:30", "2026-12-16T12:15", "Wed, Dec 16, 11:30 AM–12:15 PM PST"),
        ("2026-12-16T23:30", "2026-12-17T00:30", "Wed, Dec 16, 11:30 PM PST – Thu, Dec 17, 12:30 AM PST"),
    ],
)
def test_span_is_written_in_user_timezone(start: str, end: str, expected: str) -> None:
    assert format_span(parse_local(start, TIMEZONE), parse_local(end, TIMEZONE), TIMEZONE) == expected


def test_utc_moment_is_shown_in_user_timezone() -> None:
    assert format_moment(datetime(2026, 12, 16, 23, 30, tzinfo=UTC), TIMEZONE) == "Wed, Dec 16, 3:30 PM PST"


def test_calendar_context_labels_today_tomorrow_and_weekdays() -> None:
    context = calendar_context(NOW, TIMEZONE)
    assert "Now: Tuesday, December 15, 2026 10:00 AM (America/Los_Angeles, UTC-0800)." in context
    assert "- Tuesday 2026-12-15 today" in context
    assert "- Wednesday 2026-12-16 tomorrow" in context
    assert f"- Thursday {date(2026, 12, 17).isoformat()}" in context
    assert "- Monday 2026-12-28" in context
