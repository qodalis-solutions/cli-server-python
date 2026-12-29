"""The hourly check of the secrets' dates (spec 1b.3): notifications, the ``secrets:expiring`` event and the health entry."""

from __future__ import annotations

import asyncio
import time
from typing import Any, Callable, Optional

from .secret_expiry import iso_of_ms

#: The notification key of a secret's state: ``secret.expiry:<name>``.
SECRET_EXPIRY_NOTIFICATION_PREFIX = "secret.expiry:"
#: The entry of the server health list.
SECRET_EXPIRY_HEALTH_ID = "secrets-expiry"
SECRET_EXPIRING_EVENT = "secrets:expiring"
_HOUR_SECONDS = 3600

_TEXT = {
    "expired": ("error", "A secret has expired", lambda n: f"The secret {n} has expired. Replace its value or move its date."),
    "overdue": (
        "warning", "A secret is overdue for rotation",
        lambda n: f"The secret {n} should have been rotated by now. Rotate it: the password of the service itself is not changed by rotating the secret.",
    ),
    "due_soon": ("warning", "A secret expires or is due for rotation soon", lambda n: f"The secret {n} expires or is due for rotation within the warning period."),
}


class SecretExpiryMonitor:
    """Checks the secrets at start and every hour: one notification for the holders of ``secrets:admin`` and one ``secrets:expiring`` event for each change of a
    secret's state (the state kept in the notification, so a restart repeats nothing), and a health entry counting the secrets that are expired or overdue.
    No value is in any of them.  ``publish(event)`` gets ``{"name", "status", "at"}``; ``health_ok()`` / ``health_failing(message)`` drive the health entry."""

    def __init__(
        self,
        secrets: Any,
        notifications: Any,
        publish: Callable[[dict[str, Any]], None],
        health_ok: Optional[Callable[[], None]] = None,
        health_failing: Optional[Callable[[str], None]] = None,
        now: Optional[Callable[[], float]] = None,
        interval_seconds: float = _HOUR_SECONDS,
    ) -> None:
        self._secrets = secrets
        self._notifications = notifications
        self._publish = publish
        self._health_ok = health_ok
        self._health_failing = health_failing
        self._now = now
        self._interval = interval_seconds
        self._task: Optional["asyncio.Task[None]"] = None

    def start(self) -> None:
        self.check()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._task = loop.create_task(self._loop())

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self._interval)
            try:
                self.check()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the next hour checks again
                pass

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
        self._task = None

    def check(self) -> None:
        at = iso_of_ms(self._now() if self._now is not None else time.time() * 1000)
        keep: list[str] = []
        counts = {"expired": 0, "overdue": 0, "due_soon": 0}
        for info in self._secrets.list_sync():
            if info.managed or info.status == "ok":
                continue
            counts[info.status] += 1
            key = f"{SECRET_EXPIRY_NOTIFICATION_PREFIX}{info.name}"
            keep.append(key)
            known = ((self._notifications.get(key) or {}).get("data") or {}).get("status")
            if known == info.status:
                continue
            severity, title, message = _TEXT[info.status]
            self._notifications.notify({
                "key": key, "kind": "secret", "severity": severity, "title": title, "message": message(info.name), "link": f"/system/secrets?status={info.status}",
                "requiredPermission": "secrets:admin", "data": {"name": info.name, "status": info.status},
            })
            self._publish({"name": info.name, "status": info.status, "at": at})
        self._notifications.resolve_missing(SECRET_EXPIRY_NOTIFICATION_PREFIX, keep)
        parts = [
            f"{counts['expired']} {'secret' if counts['expired'] == 1 else 'secrets'} expired" if counts["expired"] else "",
            f"{counts['overdue']} overdue for rotation" if counts["overdue"] else "",
            f"{counts['due_soon']} due soon" if counts["due_soon"] else "",
        ]
        if counts["expired"] or counts["overdue"]:
            if self._health_failing is not None:
                self._health_failing(", ".join(p for p in parts if p))
        elif self._health_ok is not None:
            self._health_ok()
