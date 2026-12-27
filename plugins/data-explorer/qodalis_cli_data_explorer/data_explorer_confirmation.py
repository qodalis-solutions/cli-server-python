"""Single-use, short-lived tokens that tie a confirmed write to the preview the caller was shown.

A token is an HMAC (SHA-256) over the expiry, a random nonce and the canonical binding (caller, source, statements,
parameters), keyed by the plugin's ``confirmationSecret`` or, without one, a random key made when the process started.
Used tokens are remembered in memory until they expire (no storage: a restart means confirming again).  Behind a load
balancer every instance needs the same ``confirmationSecret``, and a token is then single-use per instance.  The format
and the canonical JSON are the Node server's (vectors ``canonicalJson``)."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Callable

#: How long a confirmation token is valid, in milliseconds.
CONFIRMATION_TTL_MS = 5 * 60 * 1000

#: Most tokens kept as used at once (a flood of confirmations cannot grow the set without bound).
MAX_USED_TOKENS = 100_000

_NONCE = re.compile(r"[0-9a-f]{24}\Z")
_MAC = re.compile(r"[0-9a-f]{64}\Z")
_KEY_LABEL = b"qcli-data-explorer-confirmation"


@dataclass
class ConfirmationBinding:
    """What a confirmation token is bound to: who, which source, the exact statements that run and their parameters."""

    #: The caller's identity: API token id, else user id, else client address, else ``anonymous``.
    caller: str
    source: str
    #: The statement texts as the executor runs them, in order (after its splitting and the ``statement`` choice).
    statements: list[str]
    #: The request's parameters as they were sent (before any numeric conversion).
    parameters: dict[str, Any] = field(default_factory=dict)
    #: The request's ``parameterTypes``, when it has any (they change how a value is bound).
    parameter_types: dict[str, str] | None = None


def confirmation_caller_of(caller: Any) -> str:
    """The identity a token is bound to: the API token, else the user, else the client address, else everyone anonymous."""
    token_id = getattr(caller, "token_id", None)
    if token_id:
        return f"token:{token_id}"
    user_id = getattr(caller, "user_id", None)
    if user_id:
        return f"user:{user_id}"
    return f"address:{getattr(caller, 'remote_address', None) or 'anonymous'}"


def _code_units(key: str) -> bytes:
    """A sort key that orders strings by UTF-16 code unit, as JavaScript does."""
    return key.encode("utf-16-be", "surrogatepass")


def _number_text(value: float | int) -> str:
    """A number as ``JSON.stringify`` writes it (no ``.0`` on a whole number, ``1e+21`` and ``1e-7`` exponents)."""
    if isinstance(value, int):
        return str(value)
    if value == 0:
        return "0"
    if value.is_integer() and abs(value) < 1e21:
        return str(int(value))
    text = repr(value)
    if "e" in text:
        mantissa, _, exponent = text.partition("e")
        sign = "-" if exponent.startswith("-") else "+"
        digits = exponent.lstrip("+-").lstrip("0") or "0"
        if mantissa.endswith(".0"):
            mantissa = mantissa[:-2]
        return f"{mantissa}e{sign}{digits}"
    return text


def _canonical(value: Any, out: list[str]) -> bool:
    """Writes the canonical JSON of a value into ``out``; ``False`` when the value has none (it is left out of an object)."""
    if value is None:
        out.append("null")
    elif isinstance(value, bool):
        out.append("true" if value else "false")
    elif isinstance(value, int):
        # A bigint is its digits in a string; a number a double holds is a number
        out.append(str(value) if -(2**53) < value < 2**53 else json.dumps(str(value)))
    elif isinstance(value, float):
        out.append(_number_text(value) if math.isfinite(value) else "null")
    elif isinstance(value, Decimal):
        out.append(json.dumps(str(value)))
    elif isinstance(value, str):
        out.append(json.dumps(value, ensure_ascii=False))
    elif isinstance(value, (datetime, date)):
        out.append(json.dumps(value.isoformat()))
    elif isinstance(value, (list, tuple)):
        out.append("[")
        for i, item in enumerate(value):
            if i:
                out.append(",")
            if not _canonical(item, out):
                out.append("null")
        out.append("]")
    elif isinstance(value, dict):
        out.append("{")
        first = True
        for key in sorted(value, key=lambda k: _code_units(str(k))):
            piece: list[str] = []
            if not _canonical(value[key], piece):
                continue
            if not first:
                out.append(",")
            first = False
            out.append(json.dumps(str(key), ensure_ascii=False))
            out.append(":")
            out.extend(piece)
        out.append("}")
    else:
        return False
    return True


def canonical_json(value: Any) -> str:
    """The canonical JSON of a value, so two servers (and two runs) write the same bytes for the same data: object keys in
    UTF-16 code unit order, no whitespace, members without a JSON form left out, an integer a double cannot hold as its
    digits in a string, a non-finite number as ``null``, arrays in order."""
    out: list[str] = []
    return "".join(out) if _canonical(value, out) else "null"


class ConfirmationTokens:
    """Issues and spends confirmation tokens (see the module doc)."""

    def __init__(self, secret: Callable[[], str | None] | None = None, now: Callable[[], float] | None = None) -> None:
        """
        Args:
            secret: The configured shared secret, read on every use (the plugin may load after the executor exists).
            now: The clock in milliseconds since the epoch (a test replaces it).
        """
        self._secret = secret or (lambda: None)
        self._now = now or (lambda: time.time() * 1000)
        self._process_key = secrets.token_bytes(32)
        self._used: dict[str, int] = {}
        self._lock = threading.Lock()

    def _mac(self, expires: str, nonce: str, binding: ConfirmationBinding) -> str:
        configured = self._secret()
        key = hmac.new(_KEY_LABEL, configured.encode("utf-8"), hashlib.sha256).digest() if configured else self._process_key
        body: dict[str, Any] = {
            "caller": binding.caller, "source": binding.source, "statements": binding.statements, "parameters": binding.parameters,
        }
        if binding.parameter_types:
            body["parameterTypes"] = binding.parameter_types
        message = f"{expires}.{nonce}.{canonical_json(body)}"
        return hmac.new(key, message.encode("utf-8"), hashlib.sha256).hexdigest()

    def issue(self, binding: ConfirmationBinding) -> str:
        """A token for the binding, valid for :data:`CONFIRMATION_TTL_MS`."""
        expires = _base36(int(self._now()) + CONFIRMATION_TTL_MS)
        nonce = secrets.token_hex(12)
        return f"v1.{expires}.{nonce}.{self._mac(expires, nonce, binding)}"

    def consume(self, token: Any, binding: ConfirmationBinding) -> bool:
        """Whether ``token`` is a valid, unexpired, unused token for exactly this binding.  A valid token is spent by this
        call (a second call with it is refused); an invalid one spends nothing."""
        if not isinstance(token, str) or len(token) > 300:
            return False
        parts = token.split(".")
        if len(parts) != 4 or parts[0] != "v1":
            return False
        _, expires, nonce, given = parts
        try:
            expires_at = int(expires, 36)
        except ValueError:
            return False
        if not _NONCE.match(nonce) or not _MAC.match(given):
            return False
        now = int(self._now())
        if expires_at <= now or expires_at > now + CONFIRMATION_TTL_MS:
            return False
        if not hmac.compare_digest(self._mac(expires, nonce, binding), given):
            return False
        with self._lock:
            used = self._used
            if nonce in used:
                return False
            if len(used) >= MAX_USED_TOKENS:
                # The set is full: the expired entries go first, then the oldest ones (a spent token whose entry is
                # evicted can be replayed within its 5 minutes; refusing every confirmation would be the worse failure)
                for spent, until in list(used.items()):
                    if until <= now:
                        del used[spent]
                while len(used) >= MAX_USED_TOKENS:
                    del used[next(iter(used))]
            self._used[nonce] = expires_at
        return True


def _base36(number: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    if number == 0:
        return "0"
    out = ""
    while number:
        number, rest = divmod(number, 36)
        out = digits[rest] + out
    return out
