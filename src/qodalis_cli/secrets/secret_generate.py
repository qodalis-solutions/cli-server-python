"""Random values for secrets (spec 1b.3, fixture ``generate``): nothing is stored."""

from __future__ import annotations

import base64
import math
import os
import secrets as _secrets
from typing import Any, Protocol

from qodalis_cli_server_abstractions import SecretFieldsError

from .wordlist import SECRET_WORDS


class SecretRandom(Protocol):
    """Where the generator takes its randomness: tests inject a fixed source, the server uses the operating system's."""

    def bytes(self, n: int) -> bytes:
        """``n`` random bytes."""

    def int(self, max: int) -> int:  # noqa: A002
        """A whole number from 0 up to, not including, ``max`` (no modulo bias)."""


class DefaultSecretRandom:
    def bytes(self, n: int) -> bytes:
        return os.urandom(n)

    def int(self, max: int) -> int:  # noqa: A002
        return 0 if max <= 1 else _secrets.randbelow(max)


default_secret_random = DefaultSecretRandom()

SECRET_GENERATE_KINDS = ("password", "token", "hex", "base64", "uuid", "passphrase")

_UPPER = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_LOWER = "abcdefghijklmnopqrstuvwxyz"
_DIGITS = "0123456789"
_SYMBOLS = "!@#$%^&*()-_=+[]{}:,.?"
_AMBIGUOUS = "0O1lI"
_DEFAULT_BYTES = {"token": 32, "hex": 16, "base64": 24}


def _invalid(field: str, message: str) -> Any:
    raise SecretFieldsError({field: message})


def _whole(options: dict[str, Any], field: str, fallback: int, low: int, high: int) -> int:
    if field not in options or options[field] is None:
        return fallback
    raw = options[field]
    whole = isinstance(raw, int) and not isinstance(raw, bool) or (isinstance(raw, float) and raw.is_integer())
    if not whole or raw < low or raw > high:
        return _invalid(field, f"must be a whole number from {low} to {high}")
    return int(raw)


def generate_secret(options: Any, random: SecretRandom = default_secret_random) -> dict[str, Any]:
    """A random value of a kind: ``{"value", "entropyBits"}``.  ``entropyBits`` is the strength of the choice.  Raises :class:`SecretFieldsError` naming the option."""
    kinds = ", ".join(SECRET_GENERATE_KINDS)
    if not isinstance(options, dict):
        return _invalid("kind", f"must be one of {kinds}")
    for flag in ("upper", "lower", "digits", "symbols", "excludeAmbiguous"):
        if flag in options and options[flag] is not None and not isinstance(options[flag], bool):
            _invalid(flag, "must be true or false")
    kind = options.get("kind")
    if kind == "password":
        length = _whole(options, "length", 24, 4, 1024)
        classes: list[str] = []
        for flag, chars in (("upper", _UPPER), ("lower", _LOWER), ("digits", _DIGITS), ("symbols", _SYMBOLS)):
            if options.get(flag) is False:
                continue
            classes.append("".join(c for c in chars if c not in _AMBIGUOUS) if options.get("excludeAmbiguous") else chars)
        if not classes:
            return _invalid("upper", "at least one class of characters must be on")
        if length < len(classes):
            return _invalid("length", f"must be at least {len(classes)} for the classes that are on")
        pool = "".join(classes)
        out = [c[random.int(len(c))] for c in classes]
        while len(out) < length:
            out.append(pool[random.int(len(pool))])
        for i in range(length - 1, 0, -1):
            j = random.int(i + 1)
            out[i], out[j] = out[j], out[i]
        return {"value": "".join(out), "entropyBits": math.floor(length * math.log2(len(pool)))}
    if kind in ("token", "hex", "base64"):
        length = _whole(options, "length", _DEFAULT_BYTES[kind], 1, 1024)
        data = random.bytes(length)
        if kind == "hex":
            value = data.hex()
        elif kind == "base64":
            value = base64.b64encode(data).decode("ascii")
        else:
            value = base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")
        return {"value": value, "entropyBits": 8 * length}
    if kind == "uuid":
        b = bytearray(random.bytes(16))
        b[6] = (b[6] & 0x0F) | 0x40
        b[8] = (b[8] & 0x3F) | 0x80
        h = bytes(b).hex()
        return {"value": f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}", "entropyBits": 122}
    if kind == "passphrase":
        words = _whole(options, "words", 5, 2, 32)
        return {"value": "-".join(SECRET_WORDS[random.int(len(SECRET_WORDS))] for _ in range(words)), "entropyBits": 11 * words}
    return _invalid("kind", f"must be one of {kinds}")
