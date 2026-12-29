"""Calendar arithmetic in an IANA time zone (``zoneinfo``): local parts of an instant, the instant of a local time, the
start of a local day, week (Monday), month, quarter and year. Shared by parameter presets and chart bucketing, so both
give the same instants on every server. Instants are integer milliseconds since the epoch (as in the Node reference)."""

from __future__ import annotations

import math
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, NamedTuple, Optional, Tuple
from zoneinfo import ZoneInfo

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


class LocalParts(NamedTuple):
    year: int
    month: int  # 1-12
    day: int
    hour: int
    minute: int
    second: int
    weekday: int  # 0 = Monday ... 6 = Sunday


_zones: Dict[str, Optional[ZoneInfo]] = {}


def _zone(name: str) -> ZoneInfo:
    z = _zones.get(name)
    if z is None:
        z = ZoneInfo(name)
        _zones[name] = z
    return z


def is_valid_time_zone(time_zone: Any) -> bool:
    """True when ``time_zone`` is a valid IANA name the runtime knows."""
    if not isinstance(time_zone, str) or not time_zone or time_zone.strip() != time_zone:
        return False
    if time_zone == "UTC":
        return True
    try:
        _zone(time_zone)
        return True
    except Exception:
        return False


def _days_from_civil(y: int, m: int, d: int) -> int:
    """Days since 1970-01-01 of the proleptic Gregorian date (month 1-12, day within the month)."""
    y -= m <= 2
    era = y // 400
    yoe = y - era * 400
    doy = (153 * (m + (-3 if m > 2 else 9)) + 2) // 5 + d - 1
    doe = yoe * 365 + yoe // 4 - yoe // 100 + doy
    return era * 146097 + doe - 719468


def _civil_from_days(z: int) -> Tuple[int, int, int]:
    z += 719468
    era = z // 146097
    doe = z - era * 146097
    yoe = (doe - doe // 1460 + doe // 36524 - doe // 146096) // 365
    y = yoe + era * 400
    doy = doe - (365 * yoe + yoe // 4 - yoe // 100)
    mp = (5 * doy + 2) // 153
    d = doy - (153 * mp + 2) // 5 + 1
    m = mp + (3 if mp < 10 else -9)
    return y + (m <= 2), m, d


def date_utc(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0, millis: int = 0) -> int:
    """``Date.UTC``: month 1-12; month, day, hour... may overflow and are normalised."""
    year += (month - 1) // 12
    month = (month - 1) % 12 + 1
    days = _days_from_civil(year, month, 1) + (day - 1)
    return (((days * 24 + hour) * 60 + minute) * 60 + second) * 1000 + millis


def utc_parts(ms: int) -> Tuple[int, int, int]:
    """(year, month, day) of the UTC date of an instant."""
    return _civil_from_days(ms // 86_400_000)


def iso(ms: int) -> str:
    """``new Date(ms).toISOString()``: ``2026-01-01T00:00:00.000Z``."""
    days, rem = divmod(int(ms), 86_400_000)
    y, mo, d = _civil_from_days(days)
    h, rem = divmod(rem, 3_600_000)
    mi, rem = divmod(rem, 60_000)
    s, milli = divmod(rem, 1000)
    return f"{y:04d}-{mo:02d}-{d:02d}T{h:02d}:{mi:02d}:{s:02d}.{milli:03d}Z"


def local_parts(ms: int, time_zone: str) -> LocalParts:
    """Local calendar parts of the instant ``ms`` in ``time_zone``."""
    secs = ms // 1000
    if time_zone == "UTC":
        days, rem = divmod(secs, 86400)
        y, mo, d = _civil_from_days(days)
        h, rem = divmod(rem, 3600)
        mi, s = divmod(rem, 60)
        return LocalParts(y, mo, d, h, mi, s, (days + 3) % 7)
    dt = (_EPOCH + timedelta(seconds=secs)).astimezone(_zone(time_zone))
    return LocalParts(dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second, dt.weekday())


def _offset_at(ms: int, time_zone: str) -> int:
    """Offset of the zone at the instant ``ms``, in ms (local - UTC)."""
    p = local_parts(ms, time_zone)
    as_utc = date_utc(p.year, p.month, p.day, p.hour, p.minute, p.second)
    return as_utc - (ms // 1000) * 1000


def zoned_time_to_instant(year: int, month: int, day: int, hour: int, minute: int, second: int, time_zone: str) -> int:
    """The instant of the local time (month 1-12; day/hour may overflow and are normalised like ``Date.UTC``)."""
    guess = date_utc(year, month, day, hour, minute, second)
    if time_zone == "UTC":
        return guess
    result = guess - _offset_at(guess, time_zone)
    again = _offset_at(result, time_zone)
    if guess - again != result:
        result = guess - again
    return result


def start_of_local_day(year: int, month: int, day: int, time_zone: str) -> int:
    """Start (00:00 local) of the local date ``year-month-day``, where day may overflow."""
    y, m, d = _civil_from_days(date_utc(year, month, day) // 86_400_000)
    return zoned_time_to_instant(y, m, d, 0, 0, 0, time_zone)


def bucket_start(ms: int, bucket: str, time_zone: str) -> int:
    """The start instant of the bucket that holds ``ms``, in ``time_zone`` (weeks start on Monday, quarters on Jan/Apr/Jul/Oct)."""
    p = local_parts(ms, time_zone)
    if bucket == "hour":
        return zoned_time_to_instant(p.year, p.month, p.day, p.hour, 0, 0, time_zone)
    if bucket == "day":
        return start_of_local_day(p.year, p.month, p.day, time_zone)
    if bucket == "week":
        return start_of_local_day(p.year, p.month, p.day - p.weekday, time_zone)
    if bucket == "month":
        return start_of_local_day(p.year, p.month, 1, time_zone)
    if bucket == "quarter":
        return start_of_local_day(p.year, p.month - ((p.month - 1) % 3), 1, time_zone)
    return start_of_local_day(p.year, 1, 1, time_zone)


def next_bucket(start: int, bucket: str, time_zone: str) -> int:
    """The start of the bucket after the one that starts at ``start``."""
    if bucket == "hour":
        return bucket_start(start + 3_600_000 + 1000, "hour", time_zone)
    p = local_parts(start, time_zone)
    if bucket == "day":
        return start_of_local_day(p.year, p.month, p.day + 1, time_zone)
    if bucket == "week":
        return start_of_local_day(p.year, p.month, p.day + 7, time_zone)
    if bucket == "month":
        return start_of_local_day(p.year, p.month + 1, 1, time_zone)
    if bucket == "quarter":
        return start_of_local_day(p.year, p.month + 3, 1, time_zone)
    return start_of_local_day(p.year + 1, 1, 1, time_zone)


_DATE_ONLY = re.compile(r"(\d{4})-(\d{2})-(\d{2})", re.ASCII)
_DATE_TIME = re.compile(r"(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.(\d{1,9}))?)?\s*(Z|[+-]\d{2}:?\d{2})?", re.ASCII | re.IGNORECASE)


def _valid_calendar(y: int, m: int, d: int) -> bool:
    if not 1 <= m <= 12 or d < 1:
        return False
    return d <= (date_utc(y, m + 1, 1) - date_utc(y, m, 1)) // 86_400_000


def is_date_only(value: str) -> bool:
    """True for ``YYYY-MM-DD`` that is a real calendar date."""
    m = _DATE_ONLY.fullmatch(value)
    return bool(m) and _valid_calendar(int(m[1]), int(m[2]), int(m[3]))


def parse_instant(value: Any, time_zone: str, naive: str = "utc") -> Optional[int]:
    """Parses an ISO date or datetime to an instant (ms). A date alone is the start of that day in ``time_zone``; a
    datetime with an offset or ``Z`` is exact; a datetime without one is taken as UTC (what databases hold), or as
    ``time_zone`` with ``naive='zone'``. ``None`` when it is not a date."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        delta = value - _EPOCH
        return (delta.days * 86400 + delta.seconds) * 1000 + delta.microseconds // 1000
    if isinstance(value, date):
        return start_of_local_day(value.year, value.month, value.day, time_zone)
    if not isinstance(value, str):
        return None
    text = value.strip()
    d = _DATE_ONLY.fullmatch(text)
    if d:
        y, mo, da = int(d[1]), int(d[2]), int(d[3])
        return start_of_local_day(y, mo, da, time_zone) if _valid_calendar(y, mo, da) else None
    m = _DATE_TIME.fullmatch(text)
    if not m:
        return None
    y, mo, da, h, mi = int(m[1]), int(m[2]), int(m[3]), int(m[4]), int(m[5])
    s = int(m[6]) if m[6] else 0
    if not _valid_calendar(y, mo, da) or h > 23 or mi > 59 or s > 59:
        return None
    millis = math.floor(float(f"0.{m[7]}") * 1000) if m[7] else 0
    zone = m[8]
    if zone:
        base = date_utc(y, mo, da, h, mi, s, millis)
        if zone.upper() == "Z":
            return base
        sign = -1 if zone[0] == "-" else 1
        digits = zone[1:].replace(":", "")
        return base - sign * (int(digits[:2]) * 60 + int(digits[2:4])) * 60_000
    if naive == "zone":
        return zoned_time_to_instant(y, mo, da, h, mi, s, time_zone) + millis
    return date_utc(y, mo, da, h, mi, s, millis)


def file_stamp(ms: int, time_zone: str) -> str:
    """``yyyy-MM-dd-HHmm`` of an instant in a zone (used in export file names)."""
    p = local_parts(ms, time_zone)
    return f"{p.year:04d}-{p.month:02d}-{p.day:02d}-{p.hour:02d}{p.minute:02d}"


DATE_RANGE_PRESETS = (
    "today",
    "yesterday",
    "last-7-days",
    "last-30-days",
    "last-90-days",
    "this-week",
    "last-week",
    "this-month",
    "last-month",
    "this-quarter",
    "this-year",
    "last-year",
)


def resolve_preset(preset: str, now: int, time_zone: str) -> Dict[str, str]:
    """The range of a preset at ``now`` (ms) in ``time_zone``: ``from`` inclusive, ``to`` exclusive, ISO instants."""
    p = local_parts(now, time_zone)

    def day(offset: int) -> int:
        return start_of_local_day(p.year, p.month, p.day + offset, time_zone)

    def monday(weeks: int) -> int:
        return start_of_local_day(p.year, p.month, p.day - p.weekday + 7 * weeks, time_zone)

    def month_start(months: int) -> int:
        return start_of_local_day(p.year, p.month + months, 1, time_zone)

    quarter_month = p.month - ((p.month - 1) % 3)
    if preset == "today":
        r = (day(0), day(1))
    elif preset == "yesterday":
        r = (day(-1), day(0))
    elif preset == "last-7-days":
        r = (day(-6), day(1))
    elif preset == "last-30-days":
        r = (day(-29), day(1))
    elif preset == "last-90-days":
        r = (day(-89), day(1))
    elif preset == "this-week":
        r = (monday(0), monday(1))
    elif preset == "last-week":
        r = (monday(-1), monday(0))
    elif preset == "this-month":
        r = (month_start(0), month_start(1))
    elif preset == "last-month":
        r = (month_start(-1), month_start(0))
    elif preset == "this-quarter":
        r = (start_of_local_day(p.year, quarter_month, 1, time_zone), start_of_local_day(p.year, quarter_month + 3, 1, time_zone))
    elif preset == "this-year":
        r = (start_of_local_day(p.year, 1, 1, time_zone), start_of_local_day(p.year + 1, 1, 1, time_zone))
    elif preset == "last-year":
        r = (start_of_local_day(p.year - 1, 1, 1, time_zone), start_of_local_day(p.year, 1, 1, time_zone))
    else:
        raise ValueError(f'unknown preset "{preset}"')
    return {"from": iso(r[0]), "to": iso(r[1])}
