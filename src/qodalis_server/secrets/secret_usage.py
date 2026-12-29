"""Run-time use of secrets, counted per secret and consumer (spec 1b.5)."""

from __future__ import annotations

import json
import os
import threading
import time
from typing import Any, Callable, Optional, Union

from .secret_expiry import DAY_MS, iso_of_ms

#: How long use is kept (days).
SECRET_USAGE_DAYS = 90
_FLUSH_SECONDS = 60


class SecretUsageStore:
    """Counts the run-time use of secrets per secret and consumer (``plugin:<id>``, ``flow:<name>``, ``setting:...``, ``connection:<name>``): the first and last use and a count
    per day, 90 days, in memory and flushed every minute and at stop.  It never holds a value.  ``file`` is where the counters go (``<data_dir>/secrets-usage.json``);
    ``False`` keeps them in memory."""

    def __init__(self, file: Union[str, bool], now: Optional[Callable[[], float]] = None) -> None:
        self._file = file
        self._now = now
        self._data: dict[str, dict[str, dict[str, Any]]] = {}
        self._dirty = False
        self._timer: Optional[threading.Timer] = None
        self._stopped = False
        self._lock = threading.RLock()

    def _ms(self) -> float:
        return self._now() if self._now is not None else time.time() * 1000

    def load(self) -> None:
        """Reads the file (a missing or damaged one is an empty start)."""
        file = self._file
        if file and os.path.exists(file):
            try:
                with open(file, encoding="utf-8") as f:
                    parsed = json.load(f)
                with self._lock:
                    for name, consumers in (parsed.get("items") or {}).items():
                        kept = {c: e for c, e in consumers.items() if isinstance(e, dict) and isinstance(e.get("lastUsedAt"), str) and e.get("days")}
                        if kept:
                            self._data[name] = kept
            except (ValueError, OSError, AttributeError):
                pass  # A damaged file is the start of new counters

    def _schedule(self) -> None:
        """The minute flush: one timer, started by the first use that has to be written (a server that counts nothing keeps no thread)."""
        if not self._file or self._timer is not None or self._stopped:
            return
        timer = threading.Timer(_FLUSH_SECONDS, self._tick)
        timer.daemon = True
        self._timer = timer
        timer.start()

    def _tick(self) -> None:
        with self._lock:
            self._timer = None
        self.flush()

    def record(self, name: str, consumer: str) -> None:
        iso = iso_of_ms(self._ms())
        day = iso[:10]
        with self._lock:
            entry = self._data.setdefault(name, {}).setdefault(consumer, {"firstUsedAt": iso, "lastUsedAt": iso, "days": {}})
            entry["lastUsedAt"] = iso
            entry["days"][day] = entry["days"].get(day, 0) + 1
            self._dirty = True
        self._schedule()

    def consumers(self, name: str) -> list[dict[str, Any]]:
        """The consumers of a secret in the kept days (older days dropped), the most recent first."""
        cutoff = iso_of_ms(self._ms() - SECRET_USAGE_DAYS * DAY_MS)[:10]
        rows: list[dict[str, Any]] = []
        with self._lock:
            for consumer, entry in (self._data.get(name) or {}).items():
                days = {d: n for d, n in entry["days"].items() if d > cutoff}
                count = sum(days.values())
                if count > 0:
                    rows.append({"consumer": consumer, "firstUsedAt": entry["firstUsedAt"], "lastUsedAt": entry["lastUsedAt"], "count": count, "days": days})
        rows.sort(key=lambda r: r["consumer"])
        rows.sort(key=lambda r: r["lastUsedAt"], reverse=True)
        return rows

    def last_used_at(self, name: str) -> Optional[str]:
        rows = self.consumers(name)
        return rows[0]["lastUsedAt"] if rows else None

    def rename(self, source: str, target: str) -> None:
        """The counters of a renamed secret move with it."""
        with self._lock:
            entry = self._data.pop(source, None)
            if entry is None:
                return
            self._data[target] = entry
            self._dirty = True
        self._schedule()

    def forget(self, name: str) -> None:
        with self._lock:
            if self._data.pop(name, None) is not None:
                self._dirty = True

    def flush(self) -> None:
        """Writes the counters (older days dropped) when something changed."""
        file = self._file
        if not file or not self._dirty:
            return
        with self._lock:
            items: dict[str, Any] = {}
            for name in list(self._data):
                rows = self.consumers(name)
                if rows:
                    items[name] = {r["consumer"]: {"firstUsedAt": r["firstUsedAt"], "lastUsedAt": r["lastUsedAt"], "days": r["days"]} for r in rows}
            try:
                os.makedirs(os.path.dirname(file) or ".", exist_ok=True)
                tmp = f"{file}.tmp"
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(json.dumps({"format": 1, "items": items}, separators=(",", ":"), ensure_ascii=False))
                os.replace(tmp, file)
                self._dirty = False
            except OSError:
                pass  # The next flush tries again

    def stop(self) -> None:
        self._stopped = True
        timer, self._timer = self._timer, None
        if timer is not None:
            timer.cancel()
        self.flush()
