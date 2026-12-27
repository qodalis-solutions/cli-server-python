"""Pure helpers of the Redis data explorer provider: reading a command line, the command allow-list, turning a raw reply
into rows, and the glob pattern of an object listing.  Nothing here touches a connection."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

from qodalis_cli_server_abstractions import (
    redis_words,
    DataExplorerAccessAccount,
    DataExplorerAccessResult,
    DataExplorerAccessServer,
    DataExplorerAccessSummary,
)


def parse_command_args(query: str) -> list[str]:
    """Split a Redis command into words with redis-cli's quoting rules: the one reader the data explorer policy uses too."""
    return redis_words(query)


#: The commands a query may run: the reads the data explorer policy knows, and the writes of a writable source.  One list for
#: the Node, Python and .NET servers (the union of what the three allowed before them, minus the commands refused on every
#: source), in this order (the "not allowed" message lists it).  The writes of the list are ``REDIS_WRITE`` in the policy.
ALLOWED_COMMANDS_ORDER = (
    # strings
    "GET", "SET", "SETEX", "PSETEX", "SETNX", "MGET", "MSET", "INCR", "DECR", "INCRBY", "DECRBY", "INCRBYFLOAT", "APPEND", "STRLEN", "GETRANGE",
    # hashes
    "HGET", "HSET", "HMSET", "HGETALL", "HDEL", "HKEYS", "HVALS", "HMGET", "HLEN", "HEXISTS", "HSCAN",
    # lists
    "LPUSH", "RPUSH", "LPOP", "RPOP", "LSET", "LREM", "LRANGE", "LLEN", "LINDEX",
    # sets
    "SADD", "SREM", "SMOVE", "SMEMBERS", "SCARD", "SISMEMBER", "SRANDMEMBER", "SSCAN",
    # sorted sets
    "ZADD", "ZREM", "ZINCRBY", "ZRANGE", "ZRANGEBYSCORE", "ZRANGEBYLEX", "ZREVRANGE", "ZREVRANGEBYSCORE", "ZRANK", "ZREVRANK",
    "ZCOUNT", "ZCARD", "ZSCORE", "ZSCAN",
    # streams
    "XRANGE", "XREVRANGE", "XREAD", "XLEN",
    # keys and server
    "DEL", "UNLINK", "RENAME", "EXPIRE", "PEXPIRE", "EXPIREAT", "PERSIST", "TTL", "PTTL", "EXISTS", "TYPE", "KEYS", "SCAN", "INFO",
    "DBSIZE", "TIME", "PING", "CLIENT", "OBJECT", "MEMORY",
)
ALLOWED_COMMANDS = frozenset(ALLOWED_COMMANDS_ORDER)

#: The subcommands of ``OBJECT``, ``MEMORY`` and ``CLIENT`` that run (the ones that only read).
_ALLOWED_SUBCOMMANDS = {"OBJECT": ["ENCODING", "IDLETIME", "REFCOUNT", "FREQ"], "MEMORY": ["USAGE"], "CLIENT": ["ID", "GETNAME", "INFO", "LIST"]}

#: Commands the provider refuses on every source, writable or not: they act on the whole server or run code.
REFUSED_COMMANDS = frozenset({
    "FLUSHDB", "FLUSHALL", "CONFIG", "DEBUG", "SHUTDOWN", "EVAL", "EVALSHA", "SCRIPT", "MODULE", "REPLICAOF", "SLAVEOF", "MIGRATE", "SELECT",
})


def command_refusal(command: str, args: list[str]) -> str | None:
    """Why a command is refused by the provider itself, or ``None`` when it may run."""
    if command in REFUSED_COMMANDS:
        return f"Command '{command}' is not allowed: it acts on the whole server or runs code"
    if command not in ALLOWED_COMMANDS:
        return f"Command '{command}' is not allowed. Allowed commands: {', '.join(ALLOWED_COMMANDS_ORDER)}"
    subcommands = _ALLOWED_SUBCOMMANDS.get(command)
    first = args[0].upper() if args else ""
    if subcommands is not None and first not in subcommands:
        shown = f" {first}" if args else ""
        return f"Command '{command}{shown}' is not allowed. Allowed: {', '.join(f'{command} {s}' for s in subcommands)}"
    if command == "KEYS" and not args:
        return "Command 'KEYS' needs a pattern argument"
    return None


def decode_reply(reply: Any) -> Any:
    """A reply read as bytes turned into text where it is text: a value that is not valid UTF-8 (a serialised object, an
    image) stays ``bytes``, which the engine sends as ``{"$binary", "size"}``.  Read as text, such a value would reach the
    client as replacement characters and could not be told from the real thing.  Lists are decoded inside."""
    if isinstance(reply, (list, tuple)):
        return [decode_reply(item) for item in reply]
    if isinstance(reply, dict):
        return {decode_reply(k): decode_reply(v) for k, v in reply.items()}
    if isinstance(reply, (bytes, bytearray)):
        try:
            return bytes(reply).decode("utf-8")
        except UnicodeDecodeError:
            return bytes(reply)
    return reply


def _js_number_text(n: float) -> str:
    if n.is_integer() and abs(n) < 1e21:
        return str(int(n))
    return repr(n)


def score_of(text: Any) -> Any:
    """A score as a number when it reads back the same, else as the text Redis sent (``inf``, a long decimal)."""
    if not isinstance(text, str):
        return text
    try:
        n = float(text)
    except ValueError:
        return text
    if not math.isfinite(n) or _js_number_text(n) != text:
        return text
    return int(n) if n.is_integer() else n


def _pairs_of(flat: Any) -> list[tuple[Any, Any]]:
    items = flat if isinstance(flat, list) else []
    return [(items[i], items[i + 1]) for i in range(0, len(items) - 1, 2)]


def stream_rows(entries: Any) -> list[list[Any]]:
    """A stream entry list (``[[id, [field, value, ...]], ...]``) as one row per field."""
    rows: list[list[Any]] = []
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, (list, tuple)) or len(entry) < 2:
            continue
        identifier, fields = entry[0], entry[1]
        pairs = _pairs_of(fields)
        if not pairs:
            rows.append([identifier, None, None])
        for name, value in pairs:
            rows.append([identifier, name, value])
    return rows


def _arg(args: list[str], index: int, fallback: Any = "") -> Any:
    return args[index] if index < len(args) else fallback


def normalize_result(command: str, args: list[str], result: Any) -> tuple[list[str], list[list[Any]]]:
    """Convert a raw Redis response into tabular columns and rows based on the command type."""
    cmd = command.upper()
    with_scores = any(a.upper() == "WITHSCORES" for a in args)
    as_list = result if isinstance(result, list) else []

    if cmd == "PING":
        return ["property", "value"], [["response", result]]
    if cmd == "DBSIZE":
        return ["property", "value"], [["dbsize", result]]
    if cmd == "INFO":
        rows: list[list[Any]] = []
        if isinstance(result, str):
            for line in result.split("\n"):
                trimmed = line.strip()
                if not trimmed or trimmed.startswith("#"):
                    continue
                colon = trimmed.find(":")
                if colon == -1:
                    continue
                rows.append([trimmed[:colon].strip(), trimmed[colon + 1:].strip()])
        return ["property", "value"], rows
    if cmd == "HGETALL":
        rows = []
        if isinstance(result, dict):
            rows = [[field, value] for field, value in result.items()]
        elif isinstance(result, list):
            rows = [[result[i], result[i + 1]] for i in range(0, len(result) - 1, 2)]
        return ["field", "value"], rows
    if cmd == "HKEYS":
        return ["field"], [[f] for f in as_list]
    if cmd == "HVALS":
        return ["value"], [[v] for v in as_list]
    if cmd == "HMGET":
        return ["field", "value"], [[_arg(args, i + 1, i), v] for i, v in enumerate(as_list)]
    if cmd == "HEXISTS":
        return ["field", "value"], [[_arg(args, 1), result]]
    if cmd == "LRANGE":
        return ["index", "value"], [[i, v] for i, v in enumerate(as_list)]
    if cmd == "LINDEX":
        try:
            index = int(_arg(args, 1, 0))
        except ValueError:
            index = 0
        return ["index", "value"], [[index, result]]
    if cmd == "SISMEMBER":
        return ["member", "value"], [[_arg(args, 1), result]]
    if cmd in ("LLEN", "SCARD", "HLEN", "ZCARD", "XLEN", "STRLEN"):
        return ["key", "value"], [[_arg(args, 0), result]]
    if cmd == "SMEMBERS" or (cmd == "SRANDMEMBER" and isinstance(result, list)):
        return ["member"], [[m] for m in as_list]
    if cmd in ("ZRANK", "ZREVRANK"):
        return ["member", "rank"], [[_arg(args, 1), result]]
    if cmd == "TIME":
        seconds, microseconds = (as_list + [None, None])[:2]
        return ["property", "value"], [["seconds", seconds], ["microseconds", microseconds]]
    if cmd == "XREAD":
        # [[stream, [[id, [field, value, ...]], ...]], ...] (a stream with no entries is left out by the server)
        stream_rows_out: list[list[Any]] = []
        for stream in as_list:
            if not isinstance(stream, (list, tuple)) or len(stream) < 2:
                continue
            for identifier, field_name, value in stream_rows(stream[1]):
                stream_rows_out.append([stream[0], identifier, field_name, value])
        return ["stream", "id", "field", "value"], stream_rows_out
    if cmd in ("ZRANGE", "ZRANGEBYSCORE", "ZREVRANGE", "ZREVRANGEBYSCORE", "ZRANGEBYLEX"):
        if with_scores:
            return ["member", "score"], [[m, score_of(s)] for m, s in _pairs_of(as_list)]
        return ["member"], [[m] for m in as_list]
    if cmd == "ZSCORE":
        return ["member", "score"], [[_arg(args, 1), score_of(result)]]
    if cmd == "KEYS":
        return ["key"], [[k] for k in as_list]
    if cmd == "SCAN":
        cursor = as_list[0] if as_list else "0"
        keys = as_list[1] if len(as_list) > 1 and isinstance(as_list[1], list) else []
        return ["cursor", "key"], [[cursor, ""], *[["", k] for k in keys]]
    if cmd in ("HSCAN", "SSCAN", "ZSCAN"):
        cursor = as_list[0] if as_list else "0"
        elements = as_list[1] if len(as_list) > 1 and isinstance(as_list[1], list) else []
        if cmd == "SSCAN":
            return ["cursor", "member"], [[cursor, ""], *[["", m] for m in elements]]
        # ``NOVALUES`` (Redis 7.4) makes a hash scan answer the fields only
        if cmd == "HSCAN" and any(a.upper() == "NOVALUES" for a in args):
            return ["cursor", "field"], [[cursor, ""], *[["", f] for f in elements]]
        pairs = _pairs_of(elements)
        if cmd == "HSCAN":
            return ["cursor", "field", "value"], [[cursor, "", ""], *[["", f, v] for f, v in pairs]]
        return ["cursor", "member", "score"], [[cursor, "", ""], *[["", m, score_of(s)] for m, s in pairs]]
    if cmd in ("XRANGE", "XREVRANGE"):
        return ["id", "field", "value"], stream_rows(result)
    if cmd in ("OBJECT", "MEMORY"):
        return ["key", "value"], [[_arg(args, 1), result]]
    if cmd == "MGET":
        return ["key", "value"], [[_arg(args, i, i), v] for i, v in enumerate(as_list)]
    if cmd == "HGET":
        return ["key", "value"], [[_arg(args, 1), result]]
    return ["key", "value"], [[_arg(args, 0), result]]


def list_pattern(q: str | None) -> str:
    """The ``MATCH`` pattern of an object listing.  No text matches every key; text with a glob character (``*``, ``?``,
    ``[``) is the pattern as written; plain text matches keys that contain it (the characters Redis reads as a glob escaped)."""
    text = q.strip() if q else ""
    if not text:
        return "*"
    if re.search(r"[*?\[]", text):
        return text
    return "*" + re.sub(r"([\\*?\[\]])", r"\\\1", text) + "*"


def next_stream_id(identifier: str) -> str:
    """The next stream id after ``id`` (``ms-seq``, or ``ms`` alone): for servers older than 6.2, which have no exclusive range."""
    ms, _, seq = identifier.partition("-")
    return f"{ms}-{int(seq or '0') + 1}"


# ── Access ──────────────────────────────────────────────────────────

#: Commands that read, and commands that write, for an account that has them one by one instead of by category.
_READ_COMMANDS = frozenset((
    "get mget strlen getrange hget hgetall hkeys hvals hmget hlen hexists hscan lrange llen lindex smembers scard sismember sscan "
    "zrange zrangebyscore zrevrange zcard zscore zscan xrange xlen exists ttl pttl type keys scan srandmember zrangebylex "
    "zrevrangebyscore zrank zrevrank zcount xrevrange xread"
).split())
_WRITE_COMMANDS = frozenset((
    "set mset incr decr incrby decrby append hset hmset hdel lpush rpush lpop rpop sadd srem zadd zrem del expire xadd setex psetex setnx "
    "unlink rename pexpire expireat persist lset lrem smove zincrby incrbyfloat"
).split())


@dataclass
class RedisAclUser:
    """The rules of an ACL user, read from ``ACL GETUSER`` (the fields this provider uses, as text)."""

    flags: list[str] = field(default_factory=list)
    keys: list[str] = field(default_factory=list)
    commands: str = ""
    channels: str = ""
    selectors: int = 0


def _words(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(v) for v in value]
    if isinstance(value, str) and value.strip():
        return value.strip().split()
    return []


def _joined(value: Any) -> str:
    if isinstance(value, list):
        return " ".join(str(v) for v in value)
    return "" if value is None else str(value)


_KEY_RULE = re.compile(r"^(%[A-Za-z]+~|~|allkeys)")


def acl_user_of(reply: Any) -> RedisAclUser:
    """Reads the flat reply of ``ACL GETUSER`` (alternating field names and values).  Keys come as one text (``~a* ~b*``) or a list."""
    fields: dict[str, Any] = {}
    if isinstance(reply, list):
        for i in range(0, len(reply) - 1, 2):
            fields[str(reply[i])] = reply[i + 1]
    keys = [k if _KEY_RULE.match(k) else f"~{k}" for k in _words(fields.get("keys"))]
    selectors = fields.get("selectors")
    return RedisAclUser(
        flags=_words(fields.get("flags")),
        keys=keys,
        commands=_joined(fields.get("commands")),
        channels=_joined(fields.get("channels")),
        selectors=len(selectors) if isinstance(selectors, list) else 0,
    )


class _Commands:
    """What a command rule list allows: everything but what it switched off, by category and by command."""

    def __init__(self, rules: str, flags: list[str]) -> None:
        self._all = "allcommands" in flags
        self._categories: dict[str, bool] = {}
        self._individual: dict[str, bool] = {}
        for token in rules.split():
            lower = token.lower()
            if lower in ("+@all", "allcommands"):
                self._all = True
                self._categories.clear()
            elif lower in ("-@all", "nocommands"):
                self._all = False
                self._categories.clear()
                self._individual.clear()
            elif lower.startswith("+@") or lower.startswith("-@"):
                allowed = lower[0] == "+"
                self._categories[lower[2:]] = allowed
                # the administrative commands are a part of the dangerous ones
                if lower in ("+@dangerous", "-@dangerous"):
                    self._categories["admin"] = allowed
            elif lower.startswith("+"):
                self._individual[lower[1:].split("|")[0]] = True
            elif lower.startswith("-"):
                self._individual[lower[1:].split("|")[0]] = False

    def allows(self, category: str) -> bool:
        return self._categories[category] if category in self._categories else self._all

    def individually(self, commands: frozenset[str]) -> bool:
        return any(self._individual.get(c) is True for c in commands)

    @property
    def unrestricted(self) -> bool:
        return self._all and False not in self._categories.values()


_ANY_KEYS = re.compile(r"^%[A-Z]+~\*$")


def _key_scope(user: RedisAclUser, kind: str) -> str:
    """The key scope of one kind of access: ``all`` with a ``*`` pattern, ``some`` with other patterns, ``none`` without."""
    own = re.compile(r"^%(R|RW|WR)~" if kind == "read" else r"^%(W|RW|WR)~")
    patterns = [k for k in user.keys if k == "allkeys" or k.startswith("~") or own.match(k)]
    if "allkeys" in user.flags or any(k in ("allkeys", "~*") or _ANY_KEYS.match(k) for k in patterns):
        return "all"
    return "some" if patterns else "none"


def acl_access_of(
    whoami: str | None,
    user: RedisAclUser | None,
    info: str | None,
    notes: list[str],
    unsupported: bool = False,
) -> DataExplorerAccessResult:
    """The access answer from ``ACL WHOAMI``, ``ACL GETUSER`` and ``INFO server``.  How the summary is decided:

    - read: the category ``@read`` allowed by the command rules (evaluated in order: ``+@all``, ``-@dangerous``, ...): ``all``
      when the key patterns hold ``*`` (or the flag ``allkeys``), ``some`` with other key patterns (``%R~`` counts for reads,
      ``%W~`` for writes), ``none`` without keys; without the category but with some read commands switched on one by one it
      is ``some``.
    - write: the same with ``@write``.
    - ddl: always ``no`` (Redis has no schema).
    - admin: ``yes`` when ``@admin`` or ``@dangerous`` is allowed, else ``no``.
    - superuser: all commands and all keys.

    Without ACL support (Redis before 6) the words are ``unknown``.  Selectors (Redis 7) are not evaluated: a note says so."""
    text = info or ""
    found = re.search(r"^redis_version:(.+)$", text, re.M) or re.search(r"^valkey_version:(.+)$", text, re.M)
    version = found.group(1).strip() if found else ""
    product = "Valkey" if re.search(r"^server_name:valkey", text, re.M) else "Redis"
    server = DataExplorerAccessServer(product=product, version=version)
    if user is None:
        out_notes = [*notes, "This server has no ACL support (Redis 6 or later): who the connection is and what it may do cannot be told."] if unsupported else notes
        return DataExplorerAccessResult(
            account=DataExplorerAccessAccount(name=whoami if whoami is not None else "(unknown)"),
            server=server,
            summary=DataExplorerAccessSummary(read="unknown", write="unknown", ddl="unknown", admin="unknown"),
            objects=[],
            notes=out_notes,
        )
    commands = _Commands(user.commands, user.flags)

    def level_of(category: str, kind: str, known: frozenset[str]) -> str:
        if not commands.allows(category):
            return "some" if commands.individually(known) else "none"
        return _key_scope(user, kind)

    superuser = commands.unrestricted and _key_scope(user, "read") == "all" and _key_scope(user, "write") == "all"
    out = list(notes)
    if user.selectors > 0:
        out.append("The user has selectors (Redis 7), which are not evaluated: the summary reflects its root permissions only.")
    if "off" in user.flags:
        out.append("The user is disabled (flag off).")
    out.append("Redis has no per-object list: the key patterns the account may use are in the grants.")
    return DataExplorerAccessResult(
        account=DataExplorerAccessAccount(name=whoami if whoami is not None else "(unknown)", superuser=superuser),
        server=server,
        summary=DataExplorerAccessSummary(
            read=level_of("read", "read", _READ_COMMANDS),  # type: ignore[arg-type]
            write=level_of("write", "write", _WRITE_COMMANDS),  # type: ignore[arg-type]
            ddl="no",
            admin="yes" if commands.allows("admin") or commands.allows("dangerous") else "no",
        ),
        objects=[],
        grants=[f"flags: {' '.join(user.flags)}", f"keys: {' '.join(user.keys)}", f"channels: {user.channels}", f"commands: {user.commands}"],
        notes=out,
    )
