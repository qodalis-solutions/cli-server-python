"""Small HTTP helpers of the data explorer routes: JSON bodies read by hand (so FastAPI's own 422 never leaks), JSON
answers that survive values the standard encoder refuses, and the watcher that tells when a client goes away."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import datetime
import decimal
import json
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from qodalis_cli_server_abstractions import normalize_value, scrub_secrets


#: Most bytes of a request body the data explorer routes read (the Node server's ``express.json`` limit).
MAX_BODY_BYTES = 1024 * 1024


class BadRequest(Exception):
    """A request the routes refuse before the executor sees it: answered 400 ``{ error }``."""


class BodyTooLarge(Exception):
    """A request body over :data:`MAX_BODY_BYTES`: answered 413 ``{ error }``."""

    def __str__(self) -> str:
        return "request body too large"


def query_value(params: Any, name: str) -> Any:
    """The value of a query-string parameter: ``None`` when absent, the text when given once, the list when repeated (which
    the validators refuse, as the Node server does for ``?source=a&source=b``)."""
    values = params.getlist(name)
    if not values:
        return None
    return values[0] if len(values) == 1 else values


async def read_body(request: Request, limit: int = MAX_BODY_BYTES) -> bytes:
    """The request body, read in pieces and refused (:class:`BodyTooLarge`) as soon as it passes ``limit`` bytes, so a client
    cannot make the worker hold more than that."""
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > limit:
        raise BodyTooLarge()
    size = 0
    chunks: list[bytes] = []
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise BodyTooLarge()
        chunks.append(chunk)
    return b"".join(chunks)


def _refuse_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


def parse_json(raw: bytes) -> Any:
    """Parses a JSON body the way ``JSON.parse`` does: ``NaN`` and ``Infinity`` are not JSON.  Raises ``ValueError`` (or
    ``RecursionError``) for text that is not."""
    return json.loads(raw, parse_constant=_refuse_constant)


def is_record(value: Any) -> bool:
    """Whether the value is a JSON object."""
    return isinstance(value, dict)


async def body_of(request: Request) -> dict[str, Any]:
    """The JSON body of a POST (an empty body is an empty object), or :class:`BadRequest` when it is not an object."""
    raw = await read_body(request)
    if not raw.strip():
        return {}
    try:
        body = parse_json(raw)
    except (ValueError, RecursionError):
        raise BadRequest("The request body must be a JSON object.") from None
    if not is_record(body):
        raise BadRequest("The request body must be a JSON object.")
    return body


def _plain(value: Any) -> Any:
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"$binary": base64.b64encode(bytes(value)).decode("ascii"), "size": len(value)}
    return getattr(value, "value", None) if hasattr(value, "value") and not isinstance(value, (str, int, float)) else str(value)


class WireResponse(JSONResponse):
    """A JSON response that writes what the contract sends: no ASCII escapes, and a value the standard encoder cannot
    carry (``NaN``, a date, a decimal) becomes one JSON can."""

    def render(self, content: Any) -> bytes:
        try:
            return json.dumps(content, ensure_ascii=False, allow_nan=False, separators=(",", ":"), default=_plain).encode("utf-8")
        except ValueError:
            return json.dumps(normalize_value(content).value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), default=_plain).encode("utf-8")


def json_response(content: Any, status: int = 200) -> WireResponse:
    """A JSON answer with a status code.  The one place every answer of the data explorer leaves through: an ``error`` or
    ``detail`` text is scrubbed here (connection strings, passwords, tokens), whatever route or handler built it."""
    if isinstance(content, dict) and any(isinstance(content.get(k), str) for k in ("error", "detail")):
        content = {k: (scrub_secrets(v) if k in ("error", "detail") and isinstance(v, str) else v) for k, v in content.items()}
    return WireResponse(content, status_code=status)


def wire_json(content: Any) -> Any:
    """The JSON value :func:`json_response` sends for ``content`` (scrubbed ``error`` text, big numbers and dates as the
    wire writes them), as plain data: what a caller outside HTTP, the MCP tools and the ``data`` command, gets for the same answer."""
    return json.loads(json_response(content).body)


class DisconnectWatcher:
    """Sets :attr:`signal` when the client goes away before the answer was sent.  Start it after the request body was read;
    stop it before the response is returned (a streaming response listens to the connection itself)."""

    def __init__(self, request: Request) -> None:
        self.signal = asyncio.Event()
        self._request = request
        self._task: asyncio.Task[None] | None = asyncio.get_running_loop().create_task(self._watch())

    async def _watch(self) -> None:
        try:
            while True:
                message = await self._request.receive()
                if message.get("type") == "http.disconnect":
                    self.signal.set()
                    return
        except Exception:  # noqa: BLE001 - the connection is gone either way
            self.signal.set()

    async def stop(self) -> None:
        """Stops watching."""
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
