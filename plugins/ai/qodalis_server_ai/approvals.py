"""When a tool call asks the person first (spec section 5.1) and what an approval is bound to (5.2).  Pure; the vectors file holds the cases."""

from __future__ import annotations

import hashlib
import json
import math
import re
from decimal import Decimal
from typing import Any, Sequence

from .results import redact_deep
from .tool_list import matches_list

#: The shell tools that always ask and can never be granted for a conversation (``shell_read`` only reads).
SHELL_ASK_TOOLS = ["shell_run", "shell_start", "shell_stop"]


def decide_approval(*, tool: str, cls: str, always_ask: Sequence[str], grants: Sequence[str]) -> dict[str, Any]:
    """The six rules, in order: the shell tools ask; destructive asks; ``alwaysAsk`` asks; read runs; a granted change runs; otherwise ask.
    ``canGrant``: the person may approve it for the rest of the conversation (only in rule 6: a grant never applies to a tool in ``alwaysAsk``)."""
    if tool in SHELL_ASK_TOOLS:
        return {"action": "ask", "canGrant": False}
    if cls == "destructive":
        return {"action": "ask", "canGrant": False}
    if matches_list(tool, always_ask):
        return {"action": "ask", "canGrant": False}
    if cls == "read":
        return {"action": "run", "canGrant": False}
    if cls == "change" and tool in grants:
        return {"action": "run", "canGrant": False}
    return {"action": "ask", "canGrant": True}


def can_grant_approval(tool: str, cls: str, always_ask: Sequence[str]) -> bool:
    """Whether the person may approve this tool for the rest of the conversation: the one expression the decision, the ``approval`` event and the
    conversation view all use."""
    return bool(decide_approval(tool=tool, cls=cls, always_ask=always_ask, grants=[])["canGrant"])


def approval_view(approval: dict[str, Any], can_grant: bool) -> dict[str, Any]:
    """An approval as a client sees it, in the stream's ``approval`` event and in the conversation view: the arguments redacted, never the hash or the owner."""
    return {"id": approval["id"], "callId": approval["callId"], "tool": approval["tool"], "args": redact_deep(approval["args"]), "class": approval["class"],
            **({"preview": approval["preview"]} if approval.get("preview") else {}), "canGrant": can_grant, "status": approval["status"]}


def _js_number(value: float) -> str:
    """A number as ``JSON.stringify`` prints it in JavaScript (``1.0`` is ``1``; ``1e-7`` and ``1e+21`` are exponents), so both servers hash the same text."""
    if not math.isfinite(value):
        return "null"
    if value == 0:
        return "0"
    sign = "-" if value < 0 else ""
    sign_, digits_t, exp = Decimal(repr(abs(value))).as_tuple()
    digits = "".join(map(str, digits_t)).rstrip("0") or "0"
    # value = 0.digits x 10^n
    n = len(digits_t) + exp
    k = len(digits)
    if k <= n <= 21:
        return sign + digits + "0" * (n - k)
    if 0 < n <= 21:
        return sign + digits[:n] + "." + digits[n:]
    if -6 < n <= 0:
        return sign + "0." + "0" * -n + digits
    e = n - 1
    mantissa = digits[0] + ("." + digits[1:] if k > 1 else "")
    return f"{sign}{mantissa}e{'+' if e >= 0 else '-'}{abs(e)}"


_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def _js_string(value: str) -> str:
    """``JSON.stringify`` of a string: the same escapes as Python's, a lone surrogate written as ``\\udXXX`` (never raw)."""
    return _LONE_SURROGATE.sub(lambda m: "\\u%04x" % ord(m.group()), json.dumps(value, ensure_ascii=False))


def _to_double(value: int) -> float:
    try:
        return float(value)
    except OverflowError:
        return math.inf


def canonical_json(value: Any) -> str:
    """The canonical JSON of a value: object keys sorted at every depth, arrays in order, no whitespace; a key with a ``None``-less missing value does not exist."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, str):
        return _js_string(value)
    if isinstance(value, int):
        # JavaScript numbers are doubles: what JSON.parse made of an integer above 2^53 is the nearest double, and it prints as one
        return str(value) if abs(value) < 2**53 else _js_number(_to_double(value))
    if isinstance(value, float):
        return _js_number(value)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(canonical_json(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{" + ",".join(f"{_js_string(str(k))}:{canonical_json(value[k])}" for k in sorted(value, key=lambda k: str(k).encode('utf-16-be', 'surrogatepass'))) + "}"
    return "null"


def args_hash(args: dict[str, Any]) -> str:
    """SHA-256 (lowercase hex) of the canonical JSON of the arguments: what an approval is bound to."""
    return hashlib.sha256(canonical_json(args).encode("utf-8")).hexdigest()
