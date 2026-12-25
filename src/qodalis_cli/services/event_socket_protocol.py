"""The state and rules of one protocol v2 events socket (contract 3A.4), apart from the socket itself: the subscriptions, what a client frame
answers, and which subscriptions an event type matches.  The limits on size and rate are the socket's."""

from __future__ import annotations

import json
import re
from typing import Any, Optional

from qodalis_cli_server_abstractions.events import cli_event_pattern_matches

MAX_SUBSCRIPTIONS = 32
MAX_PATTERNS = 16
#: A pattern: ``*``, ``ns:*``, or an event type.
SUBSCRIBE_PATTERN = re.compile(r"^(\*|[A-Za-z][\w.-]*:\*|[A-Za-z][\w.:-]*)$")


def _error(code: str, message: str, id: Optional[str] = None) -> list:  # noqa: A002
    frame: dict[str, Any] = {"op": "error", "code": code, "message": message}
    if id is not None:
        frame["id"] = id
    return [frame]


class EventSocketProtocol:
    def __init__(self) -> None:
        self.subs: dict[str, list] = {}

    def handle(self, text: str) -> list:
        """The server frames a client frame (text) causes."""
        try:
            frame = json.loads(text)
        except ValueError:
            return _error("bad_frame", "a frame is a JSON object")
        if not isinstance(frame, dict):
            return _error("bad_frame", "a frame is a JSON object")
        raw_id = frame.get("id")
        id_ = raw_id if isinstance(raw_id, str) and 1 <= len(raw_id) <= 64 else None
        op = frame.get("op")
        if op == "ping":
            return [{"op": "pong"}]
        if op == "subscribe":
            if id_ is None:
                return _error("bad_frame", "id is 1 to 64 characters")
            patterns = frame.get("patterns")
            if not isinstance(patterns, list) or not patterns or len(patterns) > MAX_PATTERNS:
                return _error("bad_pattern", f"patterns is a list of 1 to {MAX_PATTERNS}", id_)
            if any(not isinstance(p, str) or len(p) > 100 or not SUBSCRIBE_PATTERN.match(p) for p in patterns):
                return _error("bad_pattern", "a pattern is an event type, `namespace:*` or `*`", id_)
            if id_ not in self.subs and len(self.subs) >= MAX_SUBSCRIPTIONS:
                return _error("too_many_subscriptions", f"at most {MAX_SUBSCRIPTIONS} subscriptions", id_)
            kept = list(dict.fromkeys(patterns))
            self.subs[id_] = kept
            return [{"op": "subscribed", "id": id_, "patterns": kept}]
        if op == "unsubscribe":
            if id_ is None:
                return _error("bad_frame", "id is 1 to 64 characters")
            self.subs.pop(id_, None)
            return [{"op": "unsubscribed", "id": id_}]
        return _error("bad_frame", "unknown op")

    def matching(self, type: str) -> list:  # noqa: A002
        """The ids of the subscriptions an event type matches, in subscription order."""
        return [id_ for id_, patterns in self.subs.items() if any(cli_event_pattern_matches(type, p) for p in patterns)]
