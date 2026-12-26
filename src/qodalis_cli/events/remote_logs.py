"""Warnings and errors of another copy shown in this copy's logs (contract 29.1).  Only on a shared transport: this copy forwards its own warnings and
errors as ``log:remote`` and takes those of the others into its log buffer with the copy's name.  A forwarded line is never forwarded again, and a copy
that sends more than 20 lines a second is cut off (on both sides).  What arrives is untrusted: the level must be warn or error, text is cleaned and cut."""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from typing import Any, Callable, Optional

from qodalis_cli_server_abstractions.events import CliEvent, EventTokenBucket

from .copies import LOG_REMOTE_EVENT, MAX_COPIES, clean_peer_text, iso_ms, parse_time_ms

logger = logging.getLogger(__name__)

#: Lines one copy forwards (and one peer is accepted) per second.
LOG_REMOTE_PER_SECOND = 20
#: A peer's rate bucket is forgotten after this long without a line from it (contract 32).
PEER_TTL_MS = 2 * 60_000
#: The plugin service that takes a forwarded line (the admin plugin's log buffer).
LOGS_REMOTE_SERVICE = "logs.remote"

_LEVELS = {"WARN": "WARN", "WARNING": "WARN", "ERROR": "ERROR", "FATAL": "ERROR", "CRITICAL": "ERROR"}


def validate_remote_log(raw: Any, now_ms: float) -> Optional[dict]:
    """A forwarded line as data from a peer: the level must be warn or error, text is cleaned and cut; anything else is dropped (``None``)."""
    if not isinstance(raw, dict):
        return None
    level = _LEVELS.get(raw["level"].upper()) if isinstance(raw.get("level"), str) else None
    instance_id = clean_peer_text(raw.get("instanceId"), 100)
    message = clean_peer_text(raw.get("message"), 2000)
    if not level or not instance_id or not message:
        return None
    time_ms = parse_time_ms(raw["timestamp"]) if isinstance(raw.get("timestamp"), str) else None
    return {
        "timestamp": iso_ms(now_ms if time_ms is None else time_ms), "level": level, "message": message, "source": clean_peer_text(raw.get("source"), 100),
        "copy": clean_peer_text(raw.get("host"), 100) or instance_id[:8], "instanceId": instance_id,
    }


class RemoteLogs:
    def __init__(self, bus: Any, sink: Callable[[], Optional[Callable[[dict], None]]], clock: Optional[Callable[[], float]] = None) -> None:
        self.bus = bus
        self._sink = sink
        self._clock = clock or time.time
        self._send = EventTokenBucket(LOG_REMOTE_PER_SECOND, self._now_ms())
        #: One rate bucket and the time of its last line per sender (its instance id), forgotten after ``PEER_TTL_MS`` without a line.
        self._peers: dict[str, list] = {}
        self._offs: list = []
        self._tasks: set = set()
        #: Lines not forwarded because of the rate limit.
        self.skipped = 0
        self._host = clean_peer_text(socket.gethostname(), 100)

    def _now_ms(self) -> float:
        return self._clock() * 1000

    def start(self) -> None:
        if self._offs:
            return
        self._offs = [self.bus.subscribe_unlisted("log:entry", self._forward), self.bus.subscribe_unlisted(LOG_REMOTE_EVENT, self._receive)]

    def stop(self) -> None:
        for off in self._offs:
            off()
        self._offs = []

    def _forward(self, event: CliEvent) -> None:
        d = event.data or {}
        # On the memory transport there is no other copy; a line that came from another copy is not sent on
        if self.bus.transport_name == "memory" or d.get("copy") is not None:
            return
        level = _LEVELS.get(d["level"].upper()) if isinstance(d.get("level"), str) else None
        if not level or not isinstance(d.get("message"), str):
            return
        if self._send.take(1, self._now_ms()) < 1:
            self.skipped += 1
            return
        data = {
            "instanceId": self.bus.instance_id, "host": self._host, "level": level, "message": d["message"][:2000],
            "source": d["source"][:100] if isinstance(d.get("source"), str) else "",
            # the time a line was captured is the event's (the buffer's entry carries it as the event's timestamp)
            "timestamp": event.timestamp if isinstance(getattr(event, "timestamp", None), str) and event.timestamp else iso_ms(self._now_ms()),
        }
        try:
            task = asyncio.get_running_loop().create_task(self._publish(data))
        except RuntimeError:
            return
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _publish(self, data: dict) -> None:
        try:
            await self.bus.publish(LOG_REMOTE_EVENT, data)
        except Exception:  # noqa: BLE001 - never log here: a log line is an event too
            pass

    def _receive(self, event: CliEvent) -> None:
        now = self._now_ms()
        # The time of the line travels as the event's own timestamp (the publisher's ``timestamp`` field becomes it)
        raw = {**event.data, "timestamp": event.timestamp} if isinstance(event.data, dict) else event.data
        entry = validate_remote_log(raw, now)
        if entry is None or entry["instanceId"] == self.bus.instance_id:
            return
        sink = self._sink()
        if sink is None:
            return
        peer = self._peers.get(entry["instanceId"])
        if peer is None:
            if len(self._peers) >= MAX_COPIES:
                self._forget_idle(now)
            if len(self._peers) >= MAX_COPIES:  # all of them spoke within the last two minutes: the stalest makes room, a new copy is never refused
                del self._peers[min(self._peers, key=lambda k: self._peers[k][1])]
            peer = self._peers[entry["instanceId"]] = [EventTokenBucket(LOG_REMOTE_PER_SECOND, now), now]
        peer[1] = now
        if peer[0].take(1, now) < 1:
            return
        sink(entry)

    def _forget_idle(self, now: float) -> None:
        for key in [k for k, (_bucket, seen) in self._peers.items() if now - seen > PEER_TTL_MS]:
            del self._peers[key]
