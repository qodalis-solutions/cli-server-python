"""Patterns come from a source's configuration (``allowed_objects``, ``mask_columns``, ``drop_columns``); the text a
request brings (a table, a key, an index, a field, a column) is only ever the SUBJECT of a match against them.  No
regular expression is built from request text anywhere in the policy, and the matcher here never backtracks more
than once per ``*``, so a name of a hundred thousand characters costs a hundred thousand steps, not an hour.
"""

from __future__ import annotations

import functools
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Sequence

from qodalis_cli_server_abstractions.data_explorer_js import ascii_lower

from .limits import js_length, language_name, masked_column_message


def glob_to_regex(pattern: str, case_insensitive: bool = True) -> re.Pattern[str]:
    """A glob (``*`` matches anything) as a regular expression: case-insensitive by default.

    Kept for callers outside the policy; the policy itself matches with :func:`wildcard_match` and never builds a
    regular expression from request text."""
    escaped = ".*".join(re.escape(part) for part in pattern.split("*"))
    return re.compile(f"^{escaped}$", (re.IGNORECASE if case_insensitive else 0) | re.DOTALL)


def wildcard_match(pattern: str, text: str) -> bool:
    """Whether ``text`` matches the glob ``pattern`` (``*`` matches any run of characters, every other character, ``?``
    too, matches itself; case-sensitive: lower-case both for a case-insensitive match).  The two-pointer algorithm with
    one backtrack point: O(text x pattern) at worst, no exponential blow-up."""
    p = 0
    t = 0
    star = -1
    mark = 0
    pl = len(pattern)
    tl = len(text)
    while t < tl:
        pc = pattern[p] if p < pl else None
        if pc == "*":
            star = p
            p += 1
            mark = t
        elif pc == text[t]:
            p += 1
            t += 1
        elif star >= 0:
            p = star + 1
            mark += 1
            t = mark
        else:
            return False
    while p < pl and pattern[p] == "*":
        p += 1
    return p == pl


def fold_name(name: str) -> str:
    """The spelling a deny rule (a masked or dropped column) compares names by: Unicode compatibility decomposition (NFKD), combining
    marks removed, lower case, the dotless ``ı`` as ``i`` (``unicodedata.normalize('NFKD', ...)``, then ``str.lower()``, as the Node
    reference does with ``String.prototype.normalize('NFKD')`` and ``toLowerCase()``).  SQL Server resolves a name by its collation: fullwidth
    ``ｅｍａｉｌ`` is ``email`` in every width-insensitive collation (the default ones), ``émail``, ``e`` + a combining acute and ``emaıl`` are
    ``email`` in an accent-insensitive one (``Latin1_General_CI_AI``; verified on SQL Server), and MySQL folds the long s ``ſ`` to ``s`` in some
    collations.  A mask compared by plain lower-casing would miss such a spelling, so a mask or drop matches every spelling that folds to its
    own, in the query and in the result's column names alike.  It over-matches on purpose: a column wrongly masked loses nothing but a value."""
    # SQL Server ignores the spaces at the end of a name (`"email "` is `email`), so they are no part of the spelling a rule compares
    name = name.rstrip(" ")
    if name.isascii():
        return ascii_lower(name)
    decomposed = unicodedata.normalize("NFKD", name)
    return "".join(ch for ch in decomposed if not unicodedata.category(ch).startswith("M")).lower().replace("ı", "i")


_RULE_QUOTE_CHARS = frozenset("\"'`[]")
_RULE_QUOTE_PAIRS = frozenset(['""', "''", "``", "[]"])


def strip_rule_quotes(pattern: str) -> str:
    """A rule written with the quotes of SQL (``"salary"``, ``[salary]``, ```salary```, ``'salary'``, ``emp."salary"``,
    ``"emp"."salary"``) is the same rule unquoted: one layer of matching quotes or brackets is removed from each dot-separated part."""
    if not any(ch in _RULE_QUOTE_CHARS for ch in pattern):
        return pattern
    parts = []
    for part in pattern.split("."):
        quoted = len(part) >= 2 and (part[0] + part[-1]) in _RULE_QUOTE_PAIRS
        parts.append(part[1:-1] if quoted else part)
    return ".".join(parts)


class PatternSet:
    """A set of glob patterns compiled once: exact names in a set, wildcard patterns for the linear matcher."""

    def __init__(self, patterns: Sequence[str] | None, case_insensitive: bool, deny: bool = False) -> None:
        # ``deny``: the set is a deny rule (masked or dropped columns): names compare by :func:`fold_name`, so a look-alike spelling
        # hits the rule too.  An allow rule (``allowed_objects``) never folds that far: a look-alike must NOT match what is allowed.
        self._case_insensitive = case_insensitive
        self._deny = deny
        self._exact: set[str] = set()
        self._wild: list[str] = []
        #: The last dotted part of each dotted pattern (``users.ssn`` -> ``ssn``), for results that carry no table.
        self._part_exact: set[str] = set()
        self._part_wild: list[str] = []
        size = 0
        for raw in patterns or ():
            if not isinstance(raw, str) or not raw:
                continue
            unquoted = strip_rule_quotes(raw)
            if not unquoted:
                continue
            size += 1
            pattern = self._key(unquoted)
            if "*" in pattern:
                self._wild.append(pattern)
            else:
                self._exact.add(pattern)
            dot = pattern.rfind(".")
            if 0 <= dot < len(pattern) - 1:
                part = pattern[dot + 1:]
                # A dotted pattern that ends in nothing but wildcards (`users.*`) names no column: a SQL result carries no table
                if set(part) == {"*"}:
                    continue
                if "*" in part:
                    self._part_wild.append(part)
                else:
                    self._part_exact.add(part)
        self.size = size

    def _key(self, name: str) -> str:
        if not self._case_insensitive:
            return name
        return fold_name(name) if self._deny else name.lower()

    def matches(self, name: str) -> bool:
        """Whether ``name`` matches a pattern as a whole."""
        if not self.size:
            return False
        key = self._key(name)
        if key in self._exact:
            return True
        return any(wildcard_match(pattern, key) for pattern in self._wild)

    def matches_column_name(self, name: str) -> bool:
        """Whether a bare column name matches a pattern or the last part of a dotted one (``users.ssn``, ``*.ssn``
        match a column called ``ssn``: a SQL result says which column it is, not which table it came from).  A dotted
        pattern whose last part is only a wildcard (``users.*``) matches nothing here."""
        if not self.size:
            return False
        if self.matches(name):
            return True
        key = self._key(name)
        if key in self._part_exact:
            return True
        return any(wildcard_match(part, key) for part in self._part_wild)


_NO_PATTERNS = PatternSet(None, True)
_CACHE_LIMIT = 512
_compiled: dict[tuple[tuple[str, ...], bool], PatternSet] = {}


def compile_patterns(patterns: Sequence[str] | None, case_insensitive: bool = True) -> PatternSet:
    """The patterns of a deny rule (masked or dropped columns) compiled (once per list of patterns, cached): case-insensitive, names compared by :func:`fold_name`."""
    if not patterns:
        return _NO_PATTERNS
    key = (tuple(patterns), case_insensitive)
    found = _compiled.get(key)
    if found is None:
        if len(_compiled) >= _CACHE_LIMIT:
            _compiled.clear()
        found = _compiled[key] = PatternSet(patterns, case_insensitive, case_insensitive)
    return found


@dataclass
class ColumnPatterns:
    """The mask and drop patterns of a source, compiled once per pair of lists."""

    mask: PatternSet
    drop: PatternSet
    #: Masked or dropped.
    all: PatternSet


_column_patterns: dict[tuple[tuple[str, ...], tuple[str, ...]], ColumnPatterns] = {}


#: The masking modes of a source (``DataExplorerProviderOptions.masking``).
MASKING_MODES = ("off", "results", "strict")


def masking_mode(options: Any) -> str:
    """The mode a source runs in: the option, ``strict`` when it is not set (a value that is no mode counts as ``strict`` here; the registry
    refuses it when the source is registered)."""
    mode = getattr(options, "masking", None)
    return mode if mode == "off" or mode == "results" else "strict"


def mask_text_checks_on(options: Any) -> bool:
    """Whether the query-text checks of masks and drops run: only in ``strict`` mode."""
    return masking_mode(options) == "strict"


def rule_columns(options: Any) -> tuple[list[str], list[str]]:
    """The mask and drop rules that APPLY to a result, as ``(mask_columns, drop_columns)``: none when the mode is ``off``.  Every place that reads the
    rules (results, browse, describe, relations, export) reads them here."""
    if masking_mode(options) == "off":
        return [], []
    return list(getattr(options, "mask_columns", None) or ()), list(getattr(options, "drop_columns", None) or ())


def column_patterns(options: Any) -> ColumnPatterns:
    """The mask and drop patterns of the source options, compiled (cached by the two lists)."""
    rule_mask, rule_drop = rule_columns(options)
    mask = tuple(rule_mask)
    drop = tuple(rule_drop)
    found = _column_patterns.get((mask, drop))
    if found is None:
        if len(_column_patterns) >= _CACHE_LIMIT:
            _column_patterns.clear()
        found = _column_patterns[(mask, drop)] = ColumnPatterns(
            compile_patterns(mask), compile_patterns(drop), PatternSet([*mask, *drop], True, True)
        )
    return found


def matches_any(name: str, patterns: Sequence[str] | None) -> bool:
    """Whether ``name`` matches one of the glob ``patterns`` (case-insensitive)."""
    return compile_patterns(patterns).matches(name)


_object_patterns: dict[tuple[tuple[str, ...], bool], tuple[PatternSet, PatternSet]] = {}


def _compile_object_patterns(patterns: Sequence[str], case_insensitive: bool) -> tuple[PatternSet, PatternSet]:
    """The object patterns compiled: all of them, and the ones without a dot (they also match the last part of a qualified name)."""
    key = (tuple(patterns), case_insensitive)
    found = _object_patterns.get(key)
    if found is None:
        if len(_object_patterns) >= _CACHE_LIMIT:
            _object_patterns.clear()
        found = _object_patterns[key] = (
            PatternSet(patterns, case_insensitive),
            PatternSet([p for p in patterns if "." not in p], case_insensitive),
        )
    return found


def is_object_allowed(name: str, patterns: Sequence[str], language: Any = None) -> bool:
    """Whether an object name is allowed.

    SQL: a pattern with a dot matches the qualified name, one without matches the last part (a table in any
    schema).  Every other language (and any ``language`` given that is not SQL): the pattern matches the whole
    name, since a dot is no schema there (``secret.orders`` is another Mongo collection than ``orders``,
    ``.security-7`` another index than ``security*``).  Redis key patterns and Elasticsearch index patterns in
    the query are matched as written (``rates:*`` is allowed by ``rates:*``, ``*`` is not).  Without a
    ``language`` the SQL rule applies.  This is the one rule: the queries and the schema listing both use it.
    SQL names match case-insensitively, every other language case-sensitively.  A bare SQL Server pattern also
    covers the same table on a linked server (``srv.db.dbo.orders`` is decided by its last part); a pattern with
    a dot does not."""
    whole_name = language is not None and language_name(language) != "sql"
    # SQL names are case-insensitive; Redis keys, Mongo collections and Elasticsearch indices are not
    all_patterns, bare = _compile_object_patterns(patterns, not whole_name)
    if all_patterns.matches(name):
        return True
    return not whole_name and bare.size > 0 and bare.matches(name.rsplit(".", 1)[-1])


# ── SQL object names (the recogniser's) ──────────────────────────────


@functools.lru_cache(maxsize=256)
def _sql_pattern_parts(patterns: tuple[str, ...]) -> tuple[tuple[str, ...], ...]:
    found: list[tuple[str, ...]] = []
    for raw in patterns:
        if not isinstance(raw, str) or not raw:
            continue
        unquoted = strip_rule_quotes(raw)
        if unquoted:
            found.append(tuple(unquoted.split(".")))
    return tuple(found)


def _resolved_sql_name(text: str, quoted: bool, dialect: str) -> str:
    """The name an engine resolves a written name part to, for comparison with an ``allowed_objects`` pattern part (live, 2026-12-27): PostgreSQL
    folds an unquoted name to lower case and compares a quoted one exactly; MySQL compares exactly (table and database names are case-sensitive on
    Linux, the default; a name is never folded); SQL Server and SQLite compare without regard to ASCII case, and SQL Server also ignores the spaces
    at the end of a name."""
    if dialect == "postgres":
        return text if quoted else ascii_lower(text)
    if dialect == "mysql":
        return text
    if dialect == "mssql":
        return ascii_lower(text.rstrip(" "))
    return ascii_lower(text)


_SQL_CATALOG_SCHEMAS: frozenset[str] = frozenset(["sys", "information_schema", "pg_catalog", "pg_toast", "mysql", "performance_schema"])
#: SQL Server's compatibility views, reachable without a schema (``SELECT * FROM sysobjects``).
_MSSQL_COMPATIBILITY_VIEWS: frozenset[str] = frozenset([
    "sysobjects", "syscolumns", "sysindexes", "sysindexkeys", "sysusers", "sysdatabases", "syslogins", "sysprocesses", "sysforeignkeys", "sysconstraints",
    "syscomments", "sysdepends", "sysfiles", "sysfilegroups", "sysmembers", "sysmessages", "sysperfinfo", "syspermissions", "sysprotects", "sysreferences",
    "systypes", "sysxlogins", "sysservers", "syscharsets", "syscurconfigs", "sysconfigures", "syslanguages", "syslockinfo", "sysremotelogins", "sysoledbusers",
])


def is_sql_catalog_name(names: Sequence[str], dialect: str) -> bool:
    """Whether resolved name parts name a system catalog or information schema: a part before the last is a catalog schema (``sys.columns``,
    ``db.sys.objects``, ``information_schema.columns``, ``pg_catalog.pg_class``, ``mysql.user``, ``performance_schema.x``), or the last part alone is one the
    engine resolves without a schema (``pg_*`` on PostgreSQL, ``sqlite_*`` on SQLite, SQL Server's ``sysobjects`` views)."""
    for i in range(len(names) - 1):
        if ascii_lower(names[i]) in _SQL_CATALOG_SCHEMAS:
            return True
    last = ascii_lower(names[-1] if names else "")
    if dialect == "postgres":
        return last.startswith("pg_")
    if dialect == "sqlite":
        return last.startswith("sqlite_")
    if dialect == "mssql":
        return last in _MSSQL_COMPATIBILITY_VIEWS
    return False


def is_sql_name_allowed(parts: Sequence[Any], patterns: Sequence[str], dialect: str) -> bool:
    """Whether an object named by the parts a SQL text wrote is allowed by ``allowed_objects``.  A pattern with a dot matches a name of as many parts,
    each part against the pattern's part (``*`` stands for any run of characters INSIDE a part, never across a dot: ``sales.*`` does not allow
    ``sales.dbo.secret``); a pattern without a dot matches the last part of a name of any length (a table in any schema).  Each part is compared as
    the dialect's engine resolves names: a quoted ``"Users"`` is not the pattern ``users`` on PostgreSQL, and ``FROM Users`` is not on MySQL."""
    if not parts:
        return False
    names = [_resolved_sql_name(p.text, p.quoted, dialect) for p in parts]
    # A system catalog or information schema is never allowed by a wildcard pattern (`c*`, `sys.*`, `*`): it needs an exact entry (`sys.columns`)
    catalog = is_sql_catalog_name(names, dialect)

    def fold(text: str) -> str:
        if dialect == "postgres" or dialect == "mysql":
            return text
        return ascii_lower(text.rstrip(" ")) if dialect == "mssql" else ascii_lower(text)

    for pp in _sql_pattern_parts(tuple(patterns)):
        if catalog and any("*" in x for x in pp):
            continue
        if len(pp) == 1:
            if wildcard_match(fold(pp[0]), names[-1]):
                return True
        elif len(pp) == len(names) and all(wildcard_match(fold(part), names[i]) for i, part in enumerate(pp)):
            return True
    return False


# ── Field paths (Mongo and Elasticsearch) ────────────────────────────

#: A field path of more dotted parts than this is refused on a source with masks or drops (real fields nest a few levels).
MAX_FIELD_PATH_PARTS = 32
#: ... and one longer than this.
MAX_FIELD_PATH_LENGTH = 1024


def field_path_too_long(path: str) -> bool:
    """Whether a field path is longer than the policy reads (counts dots in one pass, no split)."""
    if len(path) > MAX_FIELD_PATH_LENGTH:
        return True
    if len(path) > MAX_FIELD_PATH_LENGTH // 2 and js_length(path) > MAX_FIELD_PATH_LENGTH:
        return True
    return path.count(".") + 1 > MAX_FIELD_PATH_PARTS


def field_mask_hit(path: str, patterns: PatternSet) -> str | None:
    """The name of a mask or drop pattern a field path hits, by the whole path, a dotted prefix of it or one of its
    parts (``contact.email`` is hit by ``email``, ``contact.email``, ``*.email`` and ``contact.*``); ``None`` for none.
    One pass over the path, each prefix matched once; a path over the caps (:func:`field_path_too_long`) is not read
    (callers refuse it first, see :func:`field_path_error`)."""
    if not patterns.size or field_path_too_long(path):
        return None
    start = 0
    while True:
        dot = path.find(".", start)
        end = len(path) if dot < 0 else dot
        prefix = path[:end]
        if patterns.matches(prefix):
            return prefix
        part = path[start:end]
        if patterns.matches(part):
            return part
        if dot < 0:
            return None
        start = dot + 1


def field_path_error(path: str, patterns: PatternSet) -> str | None:
    """Why a field path named by a request is refused on a source with masks or drops: it is longer than the policy
    reads, or it is (or goes through) a masked field.  ``None`` when it is no masked field."""
    if not patterns.size:
        return None
    if field_path_too_long(path):
        return f"This source masks columns: a field path of more than {MAX_FIELD_PATH_PARTS} parts is not allowed"
    hit = field_mask_hit(path, patterns)
    return masked_column_message(hit) if hit else None


def has_wildcard(field: str) -> bool:
    """Whether a field name written in a request holds a wildcard (``*``, ``?``): the request must name fields exactly on a masked source."""
    return "*" in field or "?" in field
