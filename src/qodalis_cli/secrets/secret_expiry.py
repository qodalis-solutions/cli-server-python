"""The state of a secret against its dates (spec 1b.3, fixture ``secretStatus``)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

DAY_MS = 86_400_000
DEFAULT_DUE_SOON_DAYS = 14
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def iso_of_ms(ms: float) -> str:
    """The ISO 8601 text of a time in ms since the epoch, as ``Date.prototype.toISOString`` writes it."""
    whole_ms = int(ms)
    secs, millis = divmod(whole_ms, 1000)
    return datetime.fromtimestamp(secs, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{millis:03d}Z"


def ms_of_iso(text: str) -> Optional[float]:
    """Milliseconds since the epoch of an ISO 8601 text (``None`` when it is not a date)."""
    try:
        t = text.strip().replace("Z", "+00:00")
        d = datetime.fromisoformat(t)
    except (ValueError, AttributeError):
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return float((d - _EPOCH) // timedelta(milliseconds=1))


def secret_status_of(*, now: float, rotated_at: str, expires_at: Optional[str] = None, rotate_every_days: Optional[int] = None, due_soon_days: float = DEFAULT_DUE_SOON_DAYS) -> dict[str, Any]:
    """``{"status", "rotationDueAt"?}``: ``expired`` from the expiry date on, ``overdue`` from the rotation due date on, ``due_soon`` inside the warning window."""
    rotated = ms_of_iso(rotated_at) if rotate_every_days else None
    due = rotated + rotate_every_days * DAY_MS if rotated is not None and rotate_every_days else None
    expires = ms_of_iso(expires_at) if expires_at else None
    window = due_soon_days * DAY_MS
    status = "ok"
    if expires is not None and now >= expires:
        status = "expired"
    elif due is not None and now >= due:
        status = "overdue"
    elif (expires is not None and expires - now <= window) or (due is not None and due - now <= window):
        status = "due_soon"
    out: dict[str, Any] = {"status": status}
    if due is not None:
        out["rotationDueAt"] = iso_of_ms(due)
    return out
