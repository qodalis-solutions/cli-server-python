"""Bounded replies of the Redis data explorer provider.

Redis builds a whole reply before it sends it, and the client builds it again in this process, so ``HGETALL big`` or
``LRANGE k 0 -1`` on a key of millions of members would exhaust the memory before the row cap could cut it.  Every command
whose reply grows with the data is therefore rewritten into a form that reads at most ``want`` elements (the cap plus one, so a
cut is seen): the full-reply commands of the collections into their cursor forms (``HSCAN``, ``SSCAN``, ``SCAN MATCH``), ranges
clamped, ``COUNT`` and ``LIMIT`` added or lowered, a string read through ``GETRANGE`` and cut at :data:`VALUE_MAX_BYTES`.  What
cannot be cut (a hash field read with ``HGET``) is refused when it is larger than that.  Nothing here touches a connection: the
provider passes in the session (``call`` and ``pipeline``)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Protocol

#: The most bytes of a string value one reply carries; a longer string is cut and the answer says so.
VALUE_MAX_BYTES = 1_048_576

#: ``COUNT`` hint of the scans that stand in for a full reply, and the most a client's own ``COUNT`` may ask.
SCAN_STEP = 1000
MAX_SCAN_COUNT = 10_000

#: Round trips of a ``KEYS`` stand-in at most (a keyspace of many millions with a sparse pattern stops here, flagged cut).
MAX_KEYS_TRIPS = 2000

#: Streams one ``XREAD`` may name.
MAX_XREAD_STREAMS = 20

_INTEGER = re.compile(r"-?[0-9]+\Z")


class BoundedSession(Protocol):
    """What a bounded command needs from a connection."""

    async def call(self, *args: str) -> Any: ...

    async def pipeline(self, commands: list[list[str]]) -> list[tuple[Exception | None, Any]]: ...


@dataclass
class BoundedReply:
    """A reply, whether the command's own answer was cut to fit, and notices for the person."""

    reply: Any
    truncated: bool = False
    messages: list[str] = field(default_factory=list)


def _max_steps_of(want: int) -> int:
    """The most scan steps of a collection read: far beyond any real cap, so only a server that never ends its scan reaches it."""
    return min(max(10_000, -(-want // SCAN_STEP) * 4), 5_000_000)


def _text(value: Any) -> str:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")
    return value if isinstance(value, str) else ("" if value is None else str(value))


def _length_of(value: Any) -> int:
    """A length a command answered (an answer that is not one is an error: the range is not left open)."""
    try:
        n = int(float(_text(value)))
    except ValueError:
        n = -1
    if n < 0:
        raise ValueError("The server did not answer the length of the key")
    return n


def _is_integer(value: str | None) -> bool:
    return value is not None and bool(_INTEGER.match(value))


def trim_partial_utf8(value: Any) -> Any:
    """Removes a partial multi-byte character a byte cut left at the end, so text that was cut stays text (binary stays bytes)."""
    if not isinstance(value, (bytes, bytearray)):
        return value
    data = bytes(value)
    for drop in range(1, 4):
        if drop >= len(data):
            break
        try:
            return data[: len(data) - drop].decode("utf-8")
        except UnicodeDecodeError:
            continue
    return value


def _clamp_range(start: str, stop: str, length: int | None, want: int) -> tuple[str, str] | None:
    """Index range arguments of ``LRANGE``/``ZRANGE`` made absolute and clamped to ``want`` elements."""
    if not _is_integer(start) or not _is_integer(stop):
        return None
    first, last = int(start), int(stop)
    if first < 0 or last < 0:
        if length is None:
            return None
        if first < 0:
            first = max(length + first, 0)
        if last < 0:
            last = length + last
    return str(first), str(min(last, first + want - 1))


def _limit_args(args: list[str], start: int, want: int) -> list[str]:
    """``LIMIT offset count`` of a range command made to ask for at most ``want`` elements (added when absent)."""
    out = list(args)
    at = next((i for i, a in enumerate(out) if i >= start and a.upper() == "LIMIT"), -1)
    if at >= 0 and at + 2 < len(out) and _is_integer(out[at + 1]) and _is_integer(out[at + 2]):
        count = int(out[at + 2])
        out[at + 2] = str(want if count < 0 else min(count, want))
        return out
    return out if at >= 0 else [*out, "LIMIT", "0", str(want)]


def _count_args(args: list[str], start: int, want: int, only: bool | None = None) -> list[str]:
    """The option ``COUNT n`` of a command made to ask for at most ``n`` entries (added when absent)."""
    out = list(args)
    at = next((i for i, a in enumerate(out) if i >= start and a.upper() == "COUNT"), -1)
    if at >= 0 and at + 1 < len(out) and _is_integer(out[at + 1]):
        out[at + 1] = str(max(0, min(int(out[at + 1]), want)))
        return out
    return out if at >= 0 or only is False else [*out, "COUNT", str(want)]


async def _scan_all(
    session: BoundedSession, lead: list[str], tail: list[str], width: int, want: int, max_trips: int,
) -> tuple[list[list[Any]], bool]:
    """One element per scan step: every ``[cursor, elements]`` of ``HSCAN``/``SSCAN``/``SCAN`` until ``want`` distinct ones came."""
    seen: dict[str, list[Any]] = {}
    cursor = "0"
    trips = 0
    while True:
        answer = await session.call(*lead, cursor, *tail, "COUNT", str(SCAN_STEP))
        # not a scan reply (a server or a fake that answers otherwise): nothing more to read
        if not isinstance(answer, list) or len(answer) < 2 or not isinstance(answer[1], list):
            break
        cursor = _text(answer[0])
        flat = answer[1]
        for i in range(0, len(flat) - width + 1, width):
            unit = flat[i : i + width]
            seen.setdefault(_text(unit[0]), unit)
            if len(seen) >= want:
                return list(seen.values()), True
        trips += 1
        if cursor == "0" or trips >= max_trips:
            break
    return list(seen.values()), cursor != "0"


def _cut_message() -> str:
    return f"A string value was cut at {VALUE_MAX_BYTES} bytes"


async def _string_read(session: BoundedSession, key: str, start: int, stop: int, whole: bool) -> BoundedReply:
    """``GETRANGE`` of a string with its length and existence, so a missing key is nil and a long value is cut."""
    value, length, exists = await session.pipeline([["GETRANGE", key, str(start), str(stop)], ["STRLEN", key], ["EXISTS", key]])
    for answer in (value, length, exists):
        if answer[0]:
            raise answer[0]
    if _number(exists[1]) == 0:
        return BoundedReply(None)
    cut = whole and _number(length[1]) > VALUE_MAX_BYTES
    return BoundedReply(trim_partial_utf8(value[1]) if cut else value[1], cut, [_cut_message()] if cut else [])


def _number(value: Any) -> float:
    try:
        return float(_text(value))
    except ValueError:
        return float("nan")


async def _assert_field_size(session: BoundedSession, key: str, fields: list[str]) -> None:
    """A hash field cannot be read in part: one over the limit is refused (``HSTRLEN`` says before it is read)."""
    if not fields:
        return
    answers = await session.pipeline([["HSTRLEN", key, f] for f in fields])
    for i, (error, size) in enumerate(answers):
        # a server without HSTRLEN (Redis before 3.2) cannot tell: the read goes on
        if error:
            continue
        if _number(size) > VALUE_MAX_BYTES:
            raise ValueError(f"The value of field '{fields[i]}' is {_text(size)} bytes: at most {VALUE_MAX_BYTES} bytes are read at once")


async def bounded_call(session: BoundedSession, command: str, args: list[str], want: int) -> BoundedReply:
    """Runs a command with its reply bounded to ``want`` elements.

    Args:
        session: The connection.
        command: The command, upper case.
        args: Its arguments.
        want: The most elements one reply may carry (the row cap plus one).

    Returns:
        The reply in the shape the plain command answers (so the same normaliser reads it) and whether it was cut.
    """

    async def plain(more: list[str] | None = None) -> BoundedReply:
        return BoundedReply(await session.call(command, *(args if more is None else more)))

    # Redis answers its own argument error
    if not args:
        return await plain()
    key = args[0]
    if command == "HGETALL":
        items, cut = await _scan_all(session, ["HSCAN", key], [], 2, want, _max_steps_of(want))
        return BoundedReply([x for unit in items for x in unit], cut and len(items) >= want)
    if command in ("HKEYS", "HVALS"):
        items, cut = await _scan_all(session, ["HSCAN", key], [], 2, want, _max_steps_of(want))
        return BoundedReply([unit[0 if command == "HKEYS" else 1] for unit in items], cut and len(items) >= want)
    if command == "SMEMBERS":
        items, cut = await _scan_all(session, ["SSCAN", key], [], 1, want, _max_steps_of(want))
        return BoundedReply([unit[0] for unit in items], cut and len(items) >= want)
    if command == "KEYS":
        items, cut = await _scan_all(session, ["SCAN"], ["MATCH", key], 1, want, MAX_KEYS_TRIPS)
        messages = [f"Only part of the keyspace was searched ({MAX_KEYS_TRIPS} scan steps)"] if cut and len(items) < want else []
        return BoundedReply([unit[0] for unit in items], cut, messages)
    if command == "LRANGE":
        length = _length_of(await session.call("LLEN", key)) if any(a.startswith("-") for a in args[1:3]) else None
        clamped = _clamp_range(args[1] if len(args) > 1 else "", args[2] if len(args) > 2 else "", length, want)
        return await plain([key, clamped[0], clamped[1], *args[3:]] if clamped else args)
    if command in ("ZRANGE", "ZREVRANGE"):
        if any(i >= 3 and a.upper() in ("BYSCORE", "BYLEX") for i, a in enumerate(args)):
            return await plain(_limit_args(args, 3, want))
        length = _length_of(await session.call("ZCARD", key)) if any(a.startswith("-") for a in args[1:3]) else None
        clamped = _clamp_range(args[1] if len(args) > 1 else "", args[2] if len(args) > 2 else "", length, want)
        return await plain([key, clamped[0], clamped[1], *args[3:]] if clamped else args)
    if command in ("ZRANGEBYSCORE", "ZREVRANGEBYSCORE", "ZRANGEBYLEX"):
        return await plain(_limit_args(args, 3, want))
    if command in ("XRANGE", "XREVRANGE"):
        return await plain(_count_args(args, 3, want))
    if command == "XREAD":
        upper = [a.upper() for a in args]
        if "BLOCK" in upper:
            raise ValueError("XREAD BLOCK is not allowed: a blocking read would hold the connection")
        streams = upper.index("STREAMS") if "STREAMS" in upper else -1
        if streams >= 0 and (len(args) - streams - 1) / 2 > MAX_XREAD_STREAMS:
            raise ValueError(f"XREAD reads at most {MAX_XREAD_STREAMS} streams at once")
        return await plain([*_count_args(args[:streams], 0, want), *args[streams:]] if streams >= 0 else args)
    if command in ("SCAN", "HSCAN", "SSCAN", "ZSCAN"):
        return await plain(_count_args(args, 1 if command == "SCAN" else 2, MAX_SCAN_COUNT, False))
    if command == "SRANDMEMBER":
        if len(args) > 1 and _is_integer(args[1]) and abs(int(args[1])) > want:
            return await plain([key, str(want if int(args[1]) > 0 else -want)])
        return await plain()
    if command in ("LPOP", "RPOP"):
        if len(args) > 1 and _is_integer(args[1]) and int(args[1]) >= want:
            raise ValueError(
                f"{command} with a count of {args[1]} is not allowed: at most {want - 1} elements (the row limit) may be taken at once"
            )
        return await plain()
    if command == "GET":
        return await _string_read(session, key, 0, VALUE_MAX_BYTES - 1, True)
    if command == "GETRANGE":
        if len(args) < 3 or not _is_integer(args[1]) or not _is_integer(args[2]):
            return await plain()
        first, last = int(args[1]), int(args[2])
        # only a negative index needs the length of the string
        if first < 0 or last < 0:
            length = _length_of(await session.call("STRLEN", key))
            if first < 0:
                first = max(length + first, 0)
            if last < 0:
                last = length + last
            last = min(last, length - 1)
            if last < first:
                return BoundedReply("")
        cut = last - first + 1 > VALUE_MAX_BYTES
        read = await plain([key, str(first), str(first + VALUE_MAX_BYTES - 1 if cut else last)])
        return BoundedReply(trim_partial_utf8(read.reply) if cut else read.reply, cut, [_cut_message()] if cut else [])
    if command == "MGET":
        keys = args[:want]
        answers = await session.pipeline([c for k in keys for c in (["GETRANGE", k, "0", str(VALUE_MAX_BYTES - 1)], ["STRLEN", k], ["EXISTS", k])])
        cut = False
        values: list[Any] = []
        for i in range(len(keys)):
            value, length, exists = answers[i * 3], answers[i * 3 + 1], answers[i * 3 + 2]
            # a key of another type or no key answers nil, as MGET does
            if value[0] or length[0] or exists[0] or _number(exists[1]) == 0:
                values.append(None)
                continue
            too_long = _number(length[1]) > VALUE_MAX_BYTES
            cut = cut or too_long
            values.append(trim_partial_utf8(value[1]) if too_long else value[1])
        dropped = len(args) > len(keys)
        return BoundedReply(values, cut or dropped, [_cut_message()] if cut else [])
    if command == "HGET":
        await _assert_field_size(session, key, args[1:2])
        return await plain()
    if command == "HMGET":
        await _assert_field_size(session, key, args[1:])
        return await plain()
    return await plain()


__all__ = [
    "MAX_SCAN_COUNT", "SCAN_STEP", "VALUE_MAX_BYTES", "BoundedReply", "BoundedSession", "bounded_call", "trim_partial_utf8",
]
