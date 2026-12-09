"""Canonical operating-window logic, also copied into the portable fitting ZIP."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

ZA = ZoneInfo("Africa/Johannesburg")
FULL_DAY = {"timezone": "Africa/Johannesburg", "weekdays": list(range(7)),
            "start_minute": 0, "end_minute": 1440, "version": "full-day-v1"}
CONFIRMED_SCHEDULE = {"timezone": "Africa/Johannesburg", "weekdays": list(range(7)),
                      "start_minute": 480, "end_minute": 1140,
                      "version": "za-daily-0800-1900-20261027-v1",
                      "confirmed_by_user": True, "confirmed_date_local": "2026-10-27"}


def validate_schedule(value):
    if not isinstance(value, dict) or value.get("timezone") != "Africa/Johannesburg":
        raise ValueError("Use the confirmed Africa/Johannesburg operating schedule.")
    days = value.get("weekdays")
    if (not isinstance(days, list) or not days or any(type(d) is not int or not 0 <= d <= 6 for d in days)
            or len(set(days)) != len(days)):
        raise ValueError("Operating weekdays must be distinct integers Monday=0 through Sunday=6.")
    start, end = value.get("start_minute"), value.get("end_minute")
    if (type(start) is not int or type(end) is not int or not 0 <= start < end <= 1440
            or start % 30 or end % 30):
        raise ValueError("Use half-hour-aligned opening/closing times within one local day.")
    if not isinstance(value.get("version"), str) or not value["version"].strip():
        raise ValueError("Version the operating schedule.")
    return dict(value, weekdays=sorted(days))


def in_window(when, schedule):
    if isinstance(when, (int, float)):
        when = datetime.fromtimestamp(when, timezone.utc)
    if when.tzinfo is None or when.utcoffset() is None:
        raise ValueError("Operating times must have a timezone.")
    local = when.astimezone(ZA)
    minute = local.hour * 60 + local.minute
    return (local.weekday() in schedule["weekdays"] and
            schedule["start_minute"] <= minute < schedule["end_minute"])


def weekly_slots(schedule):
    return {day * 48 + minute // 30 for day in schedule["weekdays"]
            for minute in range(schedule["start_minute"], schedule["end_minute"], 30)}


def schedule_label(schedule):
    def clock(minute):
        return f"{minute // 60:02}:{minute % 60:02}"
    days = "Every day" if schedule["weekdays"] == list(range(7)) else ", ".join(
        ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")[d] for d in schedule["weekdays"])
    return f"{days} {clock(schedule['start_minute'])}–{clock(schedule['end_minute'])} SAST"
