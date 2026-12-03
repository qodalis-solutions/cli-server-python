"""Prompts of interactive ``/execute/stream`` requests (output v2, spec section 3).

A stream is registered while its command runs; ``POST /execute/stream/answer``
resolves the prompt it waits on. In-process state: with several instances
behind a load balancer the answer must reach the instance holding the stream
(sticky sessions).
"""

from __future__ import annotations

import asyncio
import secrets
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

#: Seconds a prompt waits for its answer by default.
DEFAULT_PROMPT_TIMEOUT_SECONDS = 300.0


@dataclass
class CliPromptStream:
    """One interactive request: its id, the signed-in caller it belongs to and
    the prompt it waits on (one at a time)."""

    id: str
    owner: str | None
    pending_id: str | None = None
    pending_kind: str | None = None
    pending: asyncio.Future[Mapping[str, Any]] | None = field(default=None, repr=False)


class CliPromptStreams:
    """The interactive streams of a server."""

    def __init__(self, timeout_seconds: float = DEFAULT_PROMPT_TIMEOUT_SECONDS) -> None:
        self.timeout_seconds = timeout_seconds
        self._streams: dict[str, CliPromptStream] = {}

    def open(self, owner: str | None) -> CliPromptStream:
        """Registers a stream for the caller ``owner`` (a user id, ``None``
        on an unprotected server): only the same caller may answer. The id is
        random: 128 bits, base64url."""
        stream = CliPromptStream(id=secrets.token_urlsafe(16), owner=owner)
        self._streams[stream.id] = stream
        return stream

    def close(self, stream_id: str) -> None:
        """Ends a stream: its pending prompt is cancelled."""
        stream = self._streams.pop(stream_id, None)
        if stream is not None and stream.pending is not None and not stream.pending.done():
            stream.pending.set_result({"cancelled": True})

    def __len__(self) -> int:
        return len(self._streams)

    async def ask(
        self,
        stream: CliPromptStream,
        prompt: dict[str, Any],
        send: Callable[[dict[str, Any]], None],
    ) -> Mapping[str, Any]:
        """Sends ``prompt`` (``send`` receives the ``event: prompt`` data) and
        waits for the answer: ``{"value": ...}`` or ``{"cancelled": True}`` on
        cancel, timeout or when the stream ends."""
        if stream.id not in self._streams:
            return {"cancelled": True}
        future: asyncio.Future[Mapping[str, Any]] = asyncio.get_running_loop().create_future()
        stream.pending_id = prompt["id"]
        stream.pending_kind = prompt.get("kind")
        stream.pending = future
        send({"streamId": stream.id, **prompt})
        try:
            return await asyncio.wait_for(future, timeout=self.timeout_seconds)
        except asyncio.TimeoutError:
            return {"cancelled": True}
        finally:
            stream.pending_id = None
            stream.pending_kind = None
            stream.pending = None

    def answer(self, stream_id: str, prompt_id: str, caller: str | None, answer: Mapping[str, Any]) -> str | None:
        """Resolves a pending prompt; ``None`` when done, else why not (the
        route answers 404 with it)."""
        stream = self._streams.get(stream_id)
        if stream is None:
            return "unknown or finished stream"
        if stream.owner != caller:
            return "unknown or finished stream"
        if stream.pending is None or stream.pending_id != prompt_id or stream.pending.done():
            return "unknown or finished prompt"
        if not answer.get("cancelled") and not _fits(stream.pending_kind, answer.get("value")):
            answer = {"cancelled": True}
        stream.pending.set_result(answer)
        return None


def _fits(kind: str | None, value: Any) -> bool:
    """Whether an answer's value has the type of its prompt's kind (a value of another type cancels the prompt)."""
    if kind == "confirm":
        return isinstance(value, bool)
    if kind == "multiselect":
        return isinstance(value, list) and all(isinstance(v, str) for v in value)
    return isinstance(value, str)
