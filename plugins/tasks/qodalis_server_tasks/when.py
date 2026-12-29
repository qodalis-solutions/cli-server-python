"""Dates as a person types them (the ``todo`` commands, the MCP tools) and the calendar days of the tasks time zone (the due filters, My work
and the daily reminders).  A due date is a calendar day (spec section 17): stored as ``YYYY-MM-DDT00:00:00.000Z``, which names the day and is
not an instant, and compared with "today in the tasks time zone".  Everything takes the clock and the time zone as arguments, so a test can put
"now" anywhere on the globe.

A calendar day is a dict ``{"year", "month", "day", "weekday"}`` (``weekday`` 0 = Sunday ... 6, as in the Node plugin); functions that only
need the date part accept any dict with ``year``, ``month`` and ``day``."""

from __future__ import annotations

import os
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Mapping, Optional
from zoneinfo import ZoneInfo

__all__ = [
    "OVERDUE_DAYS",
    "SOON_DAYS",
    "add_days",
    "day_bounds",
    "day_marker",
    "is_time_zone",
    "reset_server_time_zone",
    "iso_day",
    "local_day",
    "parse_due_text",
    "reminder_kind",
    "reminder_windows",
    "server_time_zone",
    "start_of_local_day",
]

#: How many days ahead My work's ``due`` kind looks (today plus this many).
SOON_DAYS = 3
#: How many days back a task stays "overdue" for the reminders (after that nobody is told again).
OVERDUE_DAYS = 7

_ZONES: dict[str, ZoneInfo] = {}


def _zone(name: str) -> ZoneInfo:
    zone = _ZONES.get(name)
    if zone is None:
        zone = _ZONES[name] = ZoneInfo(name)
    return zone


def is_time_zone(name: Any) -> bool:
    """An IANA time zone name the platform knows."""
    if not isinstance(name, str) or not name.strip():
        return False
    try:
        _zone(name)
        return True
    except Exception:  # unknown key, a malformed one (``..``), missing tz data
        return False


#: The detected zone of the server, resolved on first use: looking at ``TZ`` and ``/etc/localtime`` costs file reads, and the answer does not change
#: while the process runs.
_SERVER_ZONE: Optional[str] = None


def server_time_zone() -> str:
    """The server's own time zone (what ``TZ`` or the machine says), detected once per process."""
    global _SERVER_ZONE
    if _SERVER_ZONE is None:
        _SERVER_ZONE = _detect_time_zone()
    return _SERVER_ZONE


def reset_server_time_zone() -> None:
    """Forgets the detected zone, so the next :func:`server_time_zone` detects it again (tests that change ``TZ``)."""
    global _SERVER_ZONE
    _SERVER_ZONE = None


def _detect_time_zone() -> str:
    """Reads the server's zone: ``TZ``, the link ``/etc/localtime``, then ``/etc/timezone``; UTC when none says."""
    env = os.environ.get("TZ", "").strip().lstrip(":")
    if env and is_time_zone(env):
        return env
    try:
        target = os.path.realpath("/etc/localtime")
        if "zoneinfo/" in target:
            name = target.split("zoneinfo/", 1)[1]
            if is_time_zone(name):
                return name
    except OSError:
        pass
    try:
        with open("/etc/timezone", encoding="utf-8") as fh:
            name = fh.read().strip()
        if is_time_zone(name):
            return name
    except OSError:
        pass
    return "UTC"


def _instant_ms(now: Any) -> int:
    """The instant as whole milliseconds since the epoch; a naive datetime is read as UTC, text as ISO 8601."""
    if isinstance(now, str):
        now = datetime.fromisoformat(now.replace("Z", "+00:00"))
    if isinstance(now, (int, float)):
        return int(now)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return (now - datetime(1970, 1, 1, tzinfo=timezone.utc)) // timedelta(milliseconds=1)


def _from_ms(ms: int) -> datetime:
    return datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=ms)


def _wall_as_ms(instant_ms: int, time_zone: str) -> int:
    """The wall-clock parts of an instant in a time zone, as the UTC instant that carries the same parts (whole seconds)."""
    wall = _from_ms(instant_ms).astimezone(_zone(time_zone))
    naive = datetime(wall.year, wall.month, wall.day, wall.hour, wall.minute, wall.second, tzinfo=timezone.utc)
    return (naive - datetime(1970, 1, 1, tzinfo=timezone.utc)) // timedelta(milliseconds=1)


def _day_of(d: date) -> dict[str, int]:
    return {"year": d.year, "month": d.month, "day": d.day, "weekday": (d.weekday() + 1) % 7}


def local_day(now: Any, time_zone: Optional[str] = None) -> dict[str, int]:
    """The calendar day of an instant in a time zone."""
    wall = _from_ms(_wall_as_ms(_instant_ms(now), time_zone or server_time_zone()))
    return _day_of(date(wall.year, wall.month, wall.day))


def add_days(day: Mapping[str, Any], n: int) -> dict[str, int]:
    """The day ``n`` days from a calendar day (negative: before)."""
    return _day_of(date(int(day["year"]), int(day["month"]), int(day["day"])) + timedelta(days=n))


def start_of_local_day(day: Mapping[str, Any], time_zone: Optional[str] = None) -> datetime:
    """The instant a calendar day starts in a time zone (midnight, or the first instant of the day where midnight does not exist)."""
    zone = time_zone or server_time_zone()
    wall_midnight = _instant_ms(datetime(int(day["year"]), int(day["month"]), int(day["day"]), tzinfo=timezone.utc))
    # The zone's offset at the wanted instant, found by steps (the first guess can sit on the other side of a change of offset)
    instant = wall_midnight
    for _ in range(3):
        offset = _wall_as_ms(instant, zone) - instant
        nxt = wall_midnight - offset
        if nxt == instant:
            break
        instant = nxt
    return _from_ms(instant)


def iso_day(day: Mapping[str, Any]) -> str:
    return f"{int(day['year']):04d}-{int(day['month']):02d}-{int(day['day']):02d}"


_WEEKDAYS = {
    "sun": 0, "sunday": 0,
    "mon": 1, "monday": 1,
    "tue": 2, "tues": 2, "tuesday": 2,
    "wed": 3, "wednesday": 3,
    "thu": 4, "thur": 4, "thurs": 4, "thursday": 4,
    "fri": 5, "friday": 5,
    "sat": 6, "saturday": 6,
}
_OFFSET = re.compile(r"^([+-])([0-9]{1,4})([dw])$")
_ISO_START = re.compile(r"^[0-9]{4}-")
_ISO_DAY = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}")


def parse_due_text(text: Any, now: Any, time_zone: Optional[str] = None, allow_clear: bool = False) -> dict[str, Any]:
    """A due date as typed: an ISO date or time (``2026-12-30``, ``2026-12-30T08:15``, with or without a zone), ``today``, ``tomorrow``,
    ``yesterday``, a day of the week (``fri``, ``friday``: the next one after today, so on a Friday it is in 7 days), or an offset (``+3d``,
    ``-2d``, ``+2w``).  ``none``, ``clear`` and ``-`` mean no date (``value`` None), only where ``allow_clear`` says so.  Words are
    case-insensitive.  A word is answered as ``YYYY-MM-DD``, counted from the day of ``time_zone`` (default: the server's) at ``now``; an ISO
    text is passed on as typed (the API keeps its date part, so ``2026-12-30T23:15-08:00`` is 30 December).

    Answers ``{"ok": True, "value": ...}`` or ``{"ok": False, "message": ...}``."""
    from .model import parse_due_day

    raw = ("" if text is None else str(text)).strip()
    word = raw.lower()
    if not raw:
        return {"ok": False, "message": "a date is empty"}
    if word in ("none", "clear", "-"):
        return {"ok": True, "value": None} if allow_clear else {"ok": False, "message": f"{raw} is not a date"}
    today = local_day(now, time_zone)

    def day(d: Mapping[str, Any]) -> dict[str, Any]:
        return {"ok": True, "value": iso_day(d)}

    if word == "today":
        return day(today)
    if word == "tomorrow":
        return day(add_days(today, 1))
    if word == "yesterday":
        return day(add_days(today, -1))
    if word in _WEEKDAYS:
        ahead = (_WEEKDAYS[word] - today["weekday"] + 7) % 7 or 7
        return day(add_days(today, ahead))
    offset = _OFFSET.match(word)
    if offset:
        n = int(offset.group(2)) * (7 if offset.group(3) == "w" else 1) * (-1 if offset.group(1) == "-" else 1)
        return day(add_days(today, n))
    if _ISO_START.match(raw):
        if parse_due_day(raw) is None:
            return {"ok": False, "message": f"{raw} is not a real date"}
        return {"ok": True, "value": raw}
    return {"ok": False, "message": f"{raw} is not a date: use 2026-12-30, today, tomorrow, a weekday (fri) or +3d"}


def day_marker(day: Any) -> str:
    """The day a due date names, as stored and answered: ``YYYY-MM-DDT00:00:00.000Z``."""
    return f"{day[:10] if isinstance(day, str) else iso_day(day)}T00:00:00.000Z"


def day_bounds(now: Any, time_zone: Optional[str] = None) -> dict[str, str]:
    """The boundaries of the due filters at a moment, as stored days of the tasks time zone: ``today`` (``YYYY-MM-DD``), ``startOfToday``
    (overdue: a day before this one), ``endOfToday`` (``due=today`` is [startOfToday, endOfToday)), ``endOfWeek`` (``due=week`` is
    [startOfToday, endOfWeek): today up to today plus 6 days) and ``dueBefore`` (My work ``due``: a day before this one, so today up to today
    plus 3 days and every overdue one)."""
    today = local_day(now, time_zone)
    return {
        "today": iso_day(today),
        "startOfToday": day_marker(today),
        "endOfToday": day_marker(add_days(today, 1)),
        "endOfWeek": day_marker(add_days(today, 7)),
        "dueBefore": day_marker(add_days(today, SOON_DAYS + 1)),
    }


def reminder_windows(now: Any, time_zone: Optional[str] = None) -> dict[str, str]:
    """The days the daily reminders look at, in the tasks time zone, as stored days: ``today`` (``YYYY-MM-DD``), ``overdueFrom`` (7 days back),
    ``startOfToday`` (overdue is up to it, exclusive), ``startOfTomorrow`` and ``startOfDayAfter`` (due tomorrow is the day between them)."""
    today = local_day(now, time_zone)
    return {
        "today": iso_day(today),
        "overdueFrom": day_marker(add_days(today, -OVERDUE_DAYS)),
        "startOfToday": day_marker(today),
        "startOfTomorrow": day_marker(add_days(today, 1)),
        "startOfDayAfter": day_marker(add_days(today, 2)),
    }


def reminder_kind(due_at: Any, windows: Mapping[str, str]) -> Optional[str]:
    """Which reminder a due day earns at ``today``: ``"due"`` (its day is tomorrow), ``"overdue"`` (before today, at most ``OVERDUE_DAYS`` back),
    or None."""
    if not isinstance(due_at, str) or not _ISO_DAY.match(due_at):
        return None
    day = day_marker(due_at)
    if windows["startOfTomorrow"] <= day < windows["startOfDayAfter"]:
        return "due"
    if windows["overdueFrom"] <= day < windows["startOfToday"]:
        return "overdue"
    return None
