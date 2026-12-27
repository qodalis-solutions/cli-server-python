"""Redis: the read and write commands, the keys a command names, the options of a scan.  The command line is read by
``redis_words`` of the abstractions (redis-cli's quoting), the one reader the provider uses too."""

from __future__ import annotations

import re

from qodalis_cli_server_abstractions import redis_words

#: The read commands: the ones this policy always allowed, the Redis provider's, the scans, ``XRANGE``, ``OBJECT``,
#: ``MEMORY`` and ``CLIENT`` (the last three by subcommand), and what the three servers allowed before their lists were
#: unified.
REDIS_READ = frozenset({
    "GET", "MGET", "STRLEN", "GETRANGE", "HGET", "HMGET", "HGETALL", "HKEYS", "HVALS", "HLEN", "HEXISTS", "LRANGE",
    "LLEN", "LINDEX", "SMEMBERS", "SCARD", "SISMEMBER", "ZRANGE", "ZRANGEBYSCORE", "ZREVRANGE", "ZCARD", "ZSCORE",
    "TTL", "PTTL", "EXISTS", "TYPE", "KEYS", "SCAN", "INFO", "DBSIZE", "PING",
    "HSCAN", "SSCAN", "ZSCAN", "XRANGE", "OBJECT", "MEMORY",
    "SRANDMEMBER", "ZRANGEBYLEX", "ZREVRANGEBYSCORE", "ZRANK", "ZREVRANK", "ZCOUNT", "XREVRANGE", "XREAD", "TIME", "CLIENT", "XLEN",
})
#: The commands that change data and that a writable Redis source runs.  A statement whose command is not here (a command
#: the provider refuses, a misspelling) runs nothing, so the executor does not ask for a confirmation of it.
REDIS_WRITE = frozenset({
    "SET", "MSET", "INCR", "DECR", "INCRBY", "DECRBY", "APPEND", "HSET", "HMSET", "HDEL", "LPUSH", "RPUSH", "LPOP", "RPOP",
    "SADD", "SREM", "ZADD", "ZREM", "DEL", "EXPIRE",
    "SETEX", "PSETEX", "SETNX", "UNLINK", "RENAME", "PEXPIRE", "EXPIREAT", "PERSIST", "LSET", "LREM", "SMOVE", "ZINCRBY", "INCRBYFLOAT",
})
#: The subcommands of ``OBJECT``, ``MEMORY`` and ``CLIENT`` that only read.
REDIS_READ_SUBCOMMANDS: dict[str, tuple[str, ...]] = {
    "OBJECT": ("ENCODING", "IDLETIME", "REFCOUNT", "FREQ"),
    "MEMORY": ("USAGE",),
    "CLIENT": ("ID", "GETNAME", "INFO", "LIST"),
}
REDIS_NO_KEYS = frozenset({"INFO", "DBSIZE", "PING", "TIME"})
#: Commands that touch keys no argument names (every key, a random one, a script's keys, another database): no key
#: can be told, so a source with ``allowed_objects`` refuses them (``FLUSHDB`` would wipe the keys the patterns exclude,
#: ``EVAL`` reads keys by name inside a script).
REDIS_ANY_KEY = frozenset({
    "FLUSHDB", "FLUSHALL", "RANDOMKEY", "SWAPDB", "SELECT", "EVAL", "EVALSHA", "EVAL_RO", "EVALSHA_RO", "FCALL", "FCALL_RO",
    "SCRIPT", "FUNCTION", "SORT", "SORT_RO", "DEBUG", "MIGRATE", "RESTORE", "DUMP", "WAIT", "BGSAVE", "SAVE", "SHUTDOWN",
    # Two keys, or several streams: the second one is not told
    "RENAME", "SMOVE", "XREAD",
})
#: A pattern holds ``[`` (a class that an unclosed bracket turns into a different pattern than the text shows) or ``\\``.
REDIS_PATTERN_UNSAFE = re.compile(r"[\[\\]")
#: Commands whose every argument is a key.
REDIS_ALL_KEYS = frozenset({"MGET", "EXISTS", "DEL", "UNLINK", "TOUCH"})

#: Scans and the words before their options: the key (not for ``SCAN``) and the cursor.
REDIS_SCAN_LEADING_ARGUMENTS: dict[str, int] = {"SCAN": 1, "HSCAN": 2, "SSCAN": 2, "ZSCAN": 2}
REDIS_SCAN_OPTIONS = frozenset({"MATCH", "COUNT", "TYPE", "NOVALUES"})


def redis_repeated_scan_option(command: str, args: list[str]) -> str | None:
    """The option of a scan (``MATCH``, ``COUNT``, ``TYPE``) given more than once, or ``None``.  Redis keeps the last of a
    repeated option, a policy reading the first would check another pattern than the one the scan uses
    (``SCAN 0 MATCH rates:* MATCH *`` lists every key).  A value that spells an option (``MATCH match``) is counted
    too: refused, never wrongly allowed."""
    leading = REDIS_SCAN_LEADING_ARGUMENTS.get(command)
    if leading is None:
        return None
    seen: set[str] = set()
    for word in args[leading:]:
        option = word.upper()
        if option not in REDIS_SCAN_OPTIONS:
            continue
        if option in seen:
            return option
        seen.add(option)
    return None


def redis_read_only_error(query: str) -> str | None:
    """Why a read-only source refuses a Redis command, or ``None``."""
    words = redis_words(query)
    first = words[0] if words else None
    second = words[1] if len(words) > 1 else None
    command = first.upper() if first is not None else None
    if not command or command not in REDIS_READ:
        return f"Read-only source: {command if command is not None else 'this command'} is not allowed"
    repeated = redis_repeated_scan_option(command, words[1:])
    if repeated:
        return f"Read-only source: {command} with {repeated} given twice is not allowed"
    subcommands = REDIS_READ_SUBCOMMANDS.get(command)
    if subcommands is not None and (second.upper() if second is not None else "") not in subcommands:
        return f"Read-only source: {command}{' ' + second.upper() if second else ''} is not allowed"
    return None


def redis_objects(query: str) -> list[str] | None:
    """The keys (or key patterns) a Redis command names; ``None`` when it may touch any key."""
    words = redis_words(query)
    if not words:
        return []
    cmd = words[0].upper()
    args = words[1:]
    if not cmd:
        return []
    if cmd in REDIS_NO_KEYS:
        return []
    if cmd in REDIS_ANY_KEY:
        return None
    # Not told when an option is repeated: the scan uses the last one, the policy would read the first
    if redis_repeated_scan_option(cmd, args):
        return None
    if cmd == "SCAN":
        match = next((i for i, a in enumerate(args) if a.upper() == "MATCH"), -1)
        if match >= 0 and match + 1 < len(args) and args[match + 1] and not REDIS_PATTERN_UNSAFE.search(args[match + 1]):
            return [args[match + 1]]
        return None
    # The pattern is matched as written, like a key: allowed only when an allowed pattern covers it (`rates:*` covers `rates:usd*`, `*` is not covered)
    if cmd == "KEYS":
        return [args[0]] if args and args[0] and not REDIS_PATTERN_UNSAFE.search(args[0]) else None
    if cmd in REDIS_ALL_KEYS:
        return args
    if cmd == "MSET":
        return [a for i, a in enumerate(args) if i % 2 == 0]
    # OBJECT <subcommand> <key>, MEMORY USAGE <key>
    if cmd in REDIS_READ_SUBCOMMANDS:
        return [args[1]] if len(args) > 1 and args[1] else []
    return [args[0]] if args and args[0] else []
