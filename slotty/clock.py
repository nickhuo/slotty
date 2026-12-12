from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo


def parse_local(text: str, timezone: ZoneInfo) -> datetime:
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone)
    else:
        return parsed.astimezone(timezone)


def parse_local_range(start: str, end: str, timezone: ZoneInfo) -> tuple[datetime, datetime]:
    range_start = parse_local(start, timezone)
    is_whole_day = len(end) == len("2026-01-01")
    range_end = parse_local(end, timezone) + (timedelta(days=1) if is_whole_day else timedelta())
    if range_end <= range_start:
        raise ValueError(f"range end {end} must be after start {start}")
    else:
        return range_start, range_end


def day_start(day: date, timezone: ZoneInfo) -> datetime:
    return datetime.combine(day, time.min, tzinfo=timezone)


def to_utc_iso(moment: datetime) -> str:
    assert moment.tzinfo is not None
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def format_clock(moment: datetime) -> str:
    return moment.strftime("%-I:%M %p")


def format_clock_short(moment: time) -> str:
    return datetime.combine(date(2000, 1, 1), moment).strftime("%-I %p" if moment.minute == 0 else "%-I:%M %p")


def format_moment(moment: datetime, timezone: ZoneInfo) -> str:
    local = moment.astimezone(timezone)
    return f"{local:%a, %b %-d}, {format_clock(local)} {local:%Z}"


def format_span(start: datetime, end: datetime, timezone: ZoneInfo) -> str:
    local_start = start.astimezone(timezone)
    local_end = end.astimezone(timezone)
    if local_start.date() == local_end.date():
        start_clock = format_clock(local_start)
        if local_start.strftime("%p") == local_end.strftime("%p"):
            start_clock = start_clock.removesuffix(local_start.strftime(" %p"))
        return f"{local_start:%a, %b %-d}, {start_clock}–{format_clock(local_end)} {local_end:%Z}"
    else:
        return f"{format_moment(local_start, timezone)} – {format_moment(local_end, timezone)}"


def calendar_context(now: datetime, timezone: ZoneInfo, days: int = 14) -> str:
    local_now = now.astimezone(timezone)
    lines = [
        f"Now: {local_now:%A, %B %-d, %Y} {format_clock(local_now)} ({timezone.key}, UTC{local_now:%z}).",
        "Upcoming dates:",
    ]
    for offset in range(days):
        day = local_now.date() + timedelta(days=offset)
        label = "today" if offset == 0 else "tomorrow" if offset == 1 else ""
        lines.append(f"- {day:%A} {day.isoformat()} {label}".rstrip())
    today = local_now.date()
    next_monday = today + timedelta(days=7 - today.weekday())
    next_week = [next_monday + timedelta(days=offset) for offset in range(7)]
    lines.append("Date phrases:")
    lines.append(f"- “this week” = {today.isoformat()} to {(next_monday - timedelta(days=1)).isoformat()}")
    lines.append(f"- “next week” = {next_week[0].isoformat()} to {next_week[4].isoformat()} (Monday–Friday)")
    lines.append(
        "- “next <weekday>” means that weekday in next week: "
        + ", ".join(f"next {day:%A} = {day.isoformat()}" for day in next_week)
    )
    lines.append("- A bare or “this” weekday means the next one on or after today.")
    return "\n".join(lines)
