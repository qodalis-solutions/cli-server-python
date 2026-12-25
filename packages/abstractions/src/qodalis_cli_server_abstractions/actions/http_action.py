from __future__ import annotations

import asyncio
import json
import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Optional, Sequence, Union

from ..expressions import whole_numbers
from ..guarded_http import GuardedBlockedError, GuardedFetchFn, GuardedResponse, guarded_fetch
from .action_error import CliActionError

#: The most answer bytes read; a longer body is cut and marked ``truncated``.
HTTP_ACTION_MAX_BODY_BYTES = 256 * 1024
DEFAULT_TIMEOUT_MS = 30_000


@dataclass
class HttpActionDeps:
    #: The guarded client (default: :func:`guarded_fetch`); tests inject one that reaches a local server.
    fetch: Optional[GuardedFetchFn] = None


@dataclass
class HttpActionInput:
    url: str
    #: Default ``GET``.
    method: str = "GET"
    headers: Optional[dict[str, str]] = None
    #: ``None`` sends no body; a string is sent as is; any other value as JSON (``Content-Type: application/json`` unless the
    #: headers set one).
    body: Any = None
    #: Status codes or classes, as strings or numbers (``"2xx"``, ``404``); default ``["2xx"]``.
    expect_status: Optional[Sequence[Union[str, int]]] = None
    #: When not empty the host must match: exact, or ``*.example.com`` for its sub-domains (not ``example.com`` itself).
    allowed_hosts: Optional[Sequence[str]] = None
    #: Sent as the header ``Idempotency-Key``.
    idempotency_key: Optional[str] = None
    #: Default 30000.
    timeout_ms: Optional[int] = None


@dataclass
class HttpActionResult:
    status: int
    #: Lower-case names.
    headers: dict[str, str] = field(default_factory=dict)
    #: Parsed JSON for a JSON answer that parses, else the text.
    body: Any = None
    #: ``True`` when the answer was longer than 256 KB (``None`` otherwise).
    truncated: Optional[bool] = None


def host_allowed(host: str, allowed: Sequence[str]) -> bool:
    """True when ``host`` is allowed by one entry of ``allowed``: exact (case-insensitive) or ``*.suffix`` for sub-domains."""
    h = host.lower()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    for entry in allowed:
        e = str(entry).strip().lower()
        if e.startswith("*."):
            if h.endswith(e[1:]) and len(h) > len(e) - 1:
                return True
        elif h == e:
            return True
    return False


def _status_expected(status: int, expected: Sequence[Union[str, int]]) -> bool:
    for item in expected:
        text = str(item).strip().lower()
        if re.fullmatch(r"[1-5]xx", text):
            if status // 100 == int(text[0]):
                return True
        elif text == str(status):
            return True
    return False


def _has_header(headers: dict[str, str], name: str) -> bool:
    return any(k.lower() == name for k in headers)


async def run_http_action(
    deps: HttpActionDeps,
    input: HttpActionInput,  # noqa: A002 - the spec's name
    cancellation_event: Optional[asyncio.Event] = None,
) -> HttpActionResult:
    """One HTTP call through the SSRF-guarded client: http and https only, every resolved address checked, no redirects (a 3xx
    is the answer), at most 256 KB of the answer read.  Errors are :class:`CliActionError`: ``http_blocked`` (scheme, address or
    host refused), ``http_status`` (a status outside ``expect_status``; the answer is the error's ``output``) and ``http_error``
    (network failure or timeout)."""
    fetch = deps.fetch or guarded_fetch
    try:
        parts = urllib.parse.urlsplit(input.url)
        hostname = parts.hostname or ""
        parts.port  # noqa: B018 - raises ValueError for a bad port
    except ValueError:
        raise CliActionError("http_blocked", "the URL is not valid") from None
    if parts.scheme not in ("http", "https"):
        raise CliActionError("http_blocked", "the URL must be http or https")
    if input.allowed_hosts and not host_allowed(hostname, input.allowed_hosts):
        raise CliActionError("http_blocked", f"the host {hostname} is not allowed")

    headers: dict[str, str] = dict(input.headers or {})
    body: Optional[str] = None
    if isinstance(input.body, str):
        body = input.body
    elif input.body is not None:
        body = json.dumps(input.body, separators=(",", ":"), ensure_ascii=False)
        if not _has_header(headers, "content-type"):
            headers["Content-Type"] = "application/json"
    if input.idempotency_key:
        headers["Idempotency-Key"] = input.idempotency_key

    timeout = (input.timeout_ms if input.timeout_ms is not None else DEFAULT_TIMEOUT_MS) / 1000
    call = asyncio.ensure_future(fetch(
        input.url, method=(input.method or "GET").upper(), headers=headers, body=body, timeout=timeout,
        max_body_bytes=HTTP_ACTION_MAX_BODY_BYTES,
    ))
    waiters: list[asyncio.Future[Any]] = [call]
    cancelled = None
    if cancellation_event is not None:
        cancelled = asyncio.ensure_future(cancellation_event.wait())
        waiters.append(cancelled)
    try:
        done, _ = await asyncio.wait(waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if call not in done:
            call.cancel()
            if cancelled is not None and cancelled in done:
                raise CliActionError("http_error", "the request was cancelled")
            raise CliActionError("http_error", "the request timed out")
        answer: GuardedResponse = call.result()
    except CliActionError:
        raise
    except GuardedBlockedError as exc:
        raise CliActionError("http_blocked", str(exc)) from None
    except asyncio.CancelledError:
        call.cancel()
        raise
    except Exception as exc:  # noqa: BLE001 - network errors, timeouts of the client
        name = type(exc).__name__
        if "Timeout" in name:
            raise CliActionError("http_error", "the request timed out") from None
        raise CliActionError("http_error", str(exc) or "the request failed") from None
    finally:
        if cancelled is not None:
            cancelled.cancel()
        if not call.done():
            call.cancel()

    text = answer.text or ""
    parsed: Any = text
    content_type = answer.headers.get("content-type", "")
    if not answer.truncated and re.search("json", content_type, re.IGNORECASE):
        try:
            parsed = whole_numbers(json.loads(text))
        except ValueError:
            parsed = text
    result = HttpActionResult(
        status=answer.status, headers=dict(answer.headers), body=parsed, truncated=True if answer.truncated else None,
    )
    if not _status_expected(answer.status, list(input.expect_status) if input.expect_status else ["2xx"]):
        raise CliActionError("http_status", f"HTTP {answer.status}", result)
    return result
