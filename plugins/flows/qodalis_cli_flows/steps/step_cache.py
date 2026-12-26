"""The ``cache`` option of ``action.http`` (GET) and ``action.command`` (contract 35.6): a successful result is kept in the cache namespace ``flows.steps``."""

from __future__ import annotations

import hashlib
import hmac
import math
from decimal import Decimal
from typing import Any, Awaitable, Callable, Optional

from qodalis_cli_server_abstractions import FlowStepContext, FlowStepPort
from qodalis_cli_server_abstractions.cache import CACHE_MISS, CliCacheOptions
from qodalis_cli_server_abstractions.expressions import compact_json
from qodalis_cli_server_abstractions.js_compat import js_number_to_string, to_double

__all__ = ["canonical_json", "step_cache_request", "STEP_CACHE_MAX_BYTES", "STEP_CACHE_MAX_TTL_SECONDS", "STEP_CACHE_NAMESPACE", "step_cache_entry_key", "step_cache_tag", "with_step_cache"]

#: The cache namespace of step results.
STEP_CACHE_NAMESPACE = "flows.steps"
#: A result whose JSON is larger than this (256 KB) is never stored.
STEP_CACHE_MAX_BYTES = 256 * 1024
STEP_CACHE_MAX_TTL_SECONDS = 86_400


def _utf8(text: str) -> bytes:
    """The text as UTF-8 the way Node writes it: a lone surrogate becomes U+FFFD."""
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError:
        return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace").encode("utf-8")


def _sha256(text: str) -> str:
    return hashlib.sha256(_utf8(text)).hexdigest()


def _js_string(text: str) -> str:
    """A string as JavaScript's ``JSON.stringify`` writes it: ``\\"``, ``\\\\``, ``\\b \\f \\n \\r \\t``, other control characters below 0x20 as lower case
    ``\\u00xx``, a lone surrogate as lower case ``\\udxxx``; everything else raw (``/``, DEL, U+2028 and non-ASCII too)."""
    out = ['"']
    for ch in text:
        code = ord(ch)
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ch in _SHORT_ESCAPES:
            out.append(_SHORT_ESCAPES[ch])
        elif code < 0x20 or 0xD800 <= code <= 0xDFFF:
            out.append(f"\\u{code:04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


_SHORT_ESCAPES = {"\b": "\\b", "\f": "\\f", "\n": "\\n", "\r": "\\r", "\t": "\\t"}


def _js_number(value: Any) -> str:
    """A number as ``JSON.stringify`` writes it (``Number::toString``): whole numbers without a point or exponent up to 1e21, the shortest digits
    that read back, exponents as ``e+21`` / ``e-7``; ``-0`` is ``0``; NaN and the infinities are ``null``."""
    x = to_double(value)  # an integer beyond a double is infinity here, as JavaScript reads it: written null
    if x != x or x in (float("inf"), float("-inf")):
        return "null"
    if x == 0:
        return "0"
    sign = "-" if x < 0 else ""
    sign_, digit_tuple, exponent = Decimal(repr(abs(x))).as_tuple()
    digits = "".join(str(d) for d in digit_tuple).rstrip("0") or "0"
    # the value is 0.<digits> * 10**n
    n = len(digit_tuple) + exponent
    k = len(digits)
    if k <= n <= 21:
        return sign + digits + "0" * (n - k)
    if 0 < n <= 21:
        return f"{sign}{digits[:n]}.{digits[n:]}"
    if -6 < n <= 0:
        return f"{sign}0.{'0' * -n}{digits}"
    e = n - 1
    mantissa = digits[0] + (f".{digits[1:]}" if k > 1 else "")
    return f"{sign}{mantissa}e{'+' if e >= 0 else '-'}{abs(e)}"


_MAX_INDEX = 4294967294


def _is_index(key: str) -> bool:
    """An array index as JavaScript sees it: canonical decimal digits up to 2**32 - 2."""
    return key.isascii() and key.isdigit() and (key == "0" or key[0] != "0") and int(key) <= _MAX_INDEX


def _js_order(keys: list[str]) -> list[str]:
    """The order JavaScript keeps a plain object's keys in (and ``JSON.stringify`` writes them): array indexes ascending, then the others as inserted."""
    return sorted((k for k in keys if _is_index(k)), key=int) + [k for k in keys if not _is_index(k)]


def _write_json(value: Any, sort_keys: bool) -> str:
    """``sort_keys``: object keys by their UTF-8 bytes (the canonical form); otherwise in JavaScript's own property order (``JSON.stringify``)."""
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, str):
        return _js_string(value)
    if isinstance(value, (int, float)):
        return _js_number(value)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_write_json(v, sort_keys) for v in value) + "]"
    if isinstance(value, dict):
        by_text = {str(k): v for k, v in value.items()}
        keys = sorted(by_text, key=_utf8) if sort_keys else _js_order(list(by_text))
        return "{" + ",".join(f"{_js_string(k)}:{_write_json(by_text[k], sort_keys)}" for k in keys) + "}"
    raise TypeError(f"{type(value).__name__} is not JSON")


def _js_text(value: Any) -> str:
    """``String(value ?? '')`` as JavaScript does it, for a ``command`` or ``url`` that is not text: ``1``, ``true``, ``1e+21``, an array joined with commas
    (null as empty), ``[object Object]``."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return js_number_to_string(value)
    if isinstance(value, (list, tuple)):
        return ",".join(_js_text(v) for v in value)
    return "[object Object]"


def canonical_json(value: Any) -> str:
    """Canonical JSON (contract 36): every object's keys sorted recursively by their UTF-8 bytes (Unicode code point order), no whitespace, strings and
    numbers written as JavaScript's ``JSON.stringify`` writes them, array order kept.  The same text on every server."""
    return _write_json(value, True)


def step_cache_request(kind: str, config: dict[str, Any]) -> str:
    """What the step is about to do, after templates and secrets are resolved, as canonical JSON (contract 36).  ``http``: ``{body, headers, method, url}``
    (``method`` defaults to GET, ``url`` to the empty text, ``body`` to null; header names lower-cased, values as the step sends them: text as is, anything
    else as JSON; a null header is skipped; names that collide once lower-cased are joined with ``, `` in the order of their original names' UTF-8 bytes).
    ``command``: ``{args, command, input}`` (``args`` and ``input`` null when absent)."""
    if kind == "command":
        command = config.get("command")
        return canonical_json({"command": _js_text(command), "args": config.get("args"), "input": config.get("input")})
    by_name: dict[str, list[tuple[str, str]]] = {}
    headers_in = config.get("headers")
    if isinstance(headers_in, dict):
        for name, value in headers_in.items():
            if value is None:
                continue
            by_name.setdefault(str(name).lower(), []).append((str(name), value if isinstance(value, str) else _write_json(value, False)))
    headers = {lower: ", ".join(v for _n, v in sorted(entries, key=lambda e: _utf8(e[0]))) for lower, entries in by_name.items()}
    method = config.get("method")
    url = config.get("url")
    return canonical_json({"method": method if isinstance(method, str) and method else "GET", "url": _js_text(url), "headers": headers, "body": config.get("body")})


def step_cache_entry_key(flow_id: str, version: int, node_id: str, key: str, request: str, secret: bytes) -> str:
    """The entry key inside the namespace: ``<flowId>:<version>:<nodeId>:<lower case hex of HMAC-SHA-256>`` (contract 39).  The HMAC's key is the 32 bytes of
    the step cache's key (``secret``, see :class:`StepCacheKey`); its message is the UTF-8 bytes of the rendered key, a NUL byte, and the sha256 hex of the
    request's canonical JSON.  ``version`` is the flow version the run executes (0 for a draft); so a rotated secret, another URL or an edited draft never
    reads another request's result (contract 36), and nobody who can only read the cache's key names can work out what a request was."""
    digest = hmac.new(secret, _utf8(key + "\u0000" + _sha256(request)), hashlib.sha256).hexdigest()
    return f"{flow_id}:{version}:{node_id}:{digest}"


def step_cache_tag(flow_id: str) -> str:
    """The tag of every entry of a flow; publishing, disabling or deleting the flow deletes it."""
    return f"flow:{flow_id}"


class _StepCallFailed(Exception):
    """The call of a cached step failed (thrown out of the cache's factory so nothing is stored); ``original`` is what the step raised."""

    def __init__(self, original: BaseException) -> None:
        super().__init__(str(original))
        self.original = original


class _StepResultNotStored(Exception):
    """The call succeeded but its result must not be stored (not the ``out`` port, no output, over 256 KB): thrown out of the factory, the result travels in the caller."""


def _hit_output(hit: Any) -> FlowStepPort:
    return FlowStepPort(port="out", output={**hit, "cached": True} if isinstance(hit, dict) else {"value": hit, "cached": True})


def _storable(result: Any) -> bool:
    return isinstance(result, FlowStepPort) and result.port == "out" and result.output is not None and _fits(result.output)


def with_step_cache(execute: Callable[[FlowStepContext], Awaitable[Any]], cache: Callable[[], Optional[Any]], kind: str = "http",
                    key: Optional[Callable[[], Awaitable[Optional[bytes]]]] = None) -> Callable[[FlowStepContext], Awaitable[Any]]:
    """Wraps the executor of ``action.http`` and ``action.command`` with the ``cache: { key, ttlSeconds }`` option (contracts 35.6 and 40).  The call of the step is
    the factory of the cache's ``get_or_create``, with the store's lock: concurrent first runs of one key make one call, and the others answer the stored result
    with ``cached: true`` (so does a run that joined another run's call in this process).  A call that fails is not stored and its error stays with the caller that made
    it; the next waiter calls.  The wait for another copy's call is bounded by the step's own timeout.  A success with an output (not absent, not null) of at most 256 KB is
    stored under the key and the flow's tag.  A debug run reads but never stores and never locks.  A cache that fails never fails the step; without a cache service, or
    when the store cannot be reached, the step just runs (without the lock).  ``cache`` answers the view of the namespace ``flows.steps``; ``key`` the key the entry
    keys are keyed with (contract 39): without it, or when it fails, the step just runs, uncached."""

    async def wrapped(ctx: FlowStepContext) -> Any:
        spec = ctx.config.get("cache")
        view = cache()
        if not isinstance(spec, dict) or view is None:
            return await execute(ctx)
        rendered = spec.get("key") if isinstance(spec.get("key"), str) else None
        ttl_raw = spec.get("ttlSeconds")
        ttl = min(ttl_raw, STEP_CACHE_MAX_TTL_SECONDS) if isinstance(ttl_raw, (int, float)) and not isinstance(ttl_raw, bool) and float(ttl_raw).is_integer() and ttl_raw >= 1 else None
        if rendered is None or ttl is None:
            return await execute(ctx)
        secret: Optional[bytes] = None
        if key is not None:
            try:
                secret = await key()
            except Exception as err:  # noqa: BLE001
                _warn(ctx, f"flows: reading the key of the step cache failed: {err}")
        if secret is None:
            return await execute(ctx)
        try:
            entry_key = step_cache_entry_key(ctx.flow["id"], ctx.flow.get("version") or 0, ctx.node_id, rendered, step_cache_request(kind, ctx.config), secret)
        except TypeError as err:
            _warn(ctx, f"flows: the step cache key could not be built: {err}")
            return await execute(ctx)
        if ctx.debug:
            # A debug run reads and never stores (and so never holds the lock)
            try:
                hit = await view.get(entry_key)
                if hit is not CACHE_MISS:
                    return _hit_output(hit)
            except Exception as err:  # noqa: BLE001
                _warn(ctx, f"flows: reading the step cache failed: {err}")
            return await execute(ctx)
        # The wait for another copy's call, and the lock's lease, are the step's own timeout
        seconds = max(1, math.ceil((ctx.timeout_ms if ctx.timeout_ms and ctx.timeout_ms > 0 else 300_000) / 1000))
        tags = [step_cache_tag(ctx.flow["id"])]
        while True:
            state: dict[str, Any] = {"called": False, "own": None}

            async def call() -> Any:
                state["called"] = True
                try:
                    state["own"] = await execute(ctx)
                except Exception as err:  # noqa: BLE001
                    raise _StepCallFailed(err) from None
                if not _storable(state["own"]):
                    # Not stored: thrown out, the result travels in ``state``
                    raise _StepResultNotStored()
                return state["own"].output

            try:
                value = await view.get_or_create(entry_key, call, CliCacheOptions(ttl=ttl, tags=tags, lock_seconds=seconds, factory_timeout=seconds + 5))
                return state["own"] if state["called"] else _hit_output(value)
            except Exception as err:  # noqa: BLE001
                if state["called"]:
                    if isinstance(err, _StepCallFailed):
                        raise err.original from None
                    if isinstance(err, _StepResultNotStored):
                        return state["own"]
                    # The call succeeded but the cache could not keep it: the step is served uncached; a call that did not finish in the cache's time fails the step
                    if state["own"] is not None:
                        _warn(ctx, f"flows: storing a step result in the cache failed: {err}")
                        return state["own"]
                    raise
                # A caller that waited on another's call: its result was not stored, so this one calls (without the lock: nothing will be stored)
                if isinstance(err, _StepResultNotStored):
                    return await execute(ctx)
                # The call of the caller it waited on failed: this one calls in turn (the next waiter), unless the run was cancelled meanwhile
                if isinstance(err, _StepCallFailed):
                    if ctx.cancellation_event.is_set():
                        raise err.original from None
                    continue
                _warn(ctx, f"flows: the step cache failed: {err}")
                return await execute(ctx)

    return wrapped


def _fits(output: Any) -> bool:
    """Whether a result may be stored: its JSON is at most 256 KB.  A value that cannot be written as UTF-8 (a lone surrogate from a parsed response body) is
    simply not stored: the step has succeeded and must stay so."""
    try:
        return len(compact_json(output).encode("utf-8")) <= STEP_CACHE_MAX_BYTES
    except (UnicodeEncodeError, ValueError, TypeError, OverflowError):
        return False


def _warn(ctx: FlowStepContext, message: str) -> None:
    if ctx.logger is not None:
        ctx.logger.warning("%s", message)
