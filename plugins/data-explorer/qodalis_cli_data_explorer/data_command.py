"""The ``data`` server command: the data explorer's operations for anything that runs server commands (the web terminal
through ``/api/v1/qcli/execute``, scripts, an agent), without the browser-side ``data-explorer`` plugin.  Every
sub-command calls the one function of the :class:`DataExplorerFacade` that the matching ``data_*`` MCP tool calls, as the
calling user, so permissions, rate limit, allowed objects, masking, read-only rules and audit are the REST routes'.

Output is output v2 (tables with the column types, key-value blocks, code); ``--json`` prints exactly the JSON the matching
REST route answers.  Exit codes: 0 success, 1 failure or refusal, 2 confirmation required or usage error.  A statement that
changes data runs only with ``--confirm <token>`` of the answer that listed it (there is no ``--yes``).
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import re
from typing import Any, Callable, Optional

from qodalis_cli_server_abstractions import (
    DATA_EXPLORER_PARAMETER_TYPES,
    CliCommandExample,
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliOutput,
    get_positionals,
    is_parameter_type,
    scrub_secrets,
    split_shell_words,
)
from qodalis_cli_server_abstractions.cli_process_command import CliProcessCommand
from qodalis_cli_server_abstractions.data_explorer_js import js_number_to_string

from qodalis_cli_server_abstractions.data_explorer_sources import DataExplorerSourceError

from ._http import parse_json, wire_json
from .data_explorer_facade import DataAnswer, DataCall, DataExplorerFacade
from .sources.controller import DATA_ADMIN_PERMISSION
from .sources.manager import DataExplorerSourceManager

#: The permission the command needs (the routes ask the same of a caller).
QUERY_PERMISSION = "data:query"

#: Exit codes: success, failure or refusal, confirmation required or a mistake in the command line.
EXIT_OK, EXIT_FAILED, EXIT_USAGE = 0, 1, 2
DATA_EXIT = {"ok": EXIT_OK, "failed": EXIT_FAILED, "usage": EXIT_USAGE}

#: The MCP tool each sub-command path stands for (the coverage test holds both lists to each other).
DATA_COMMAND_TOOLS: dict[str, str] = {
    "sources": "data_sources",
    "schema": "data_schema",
    "objects": "data_objects",
    "describe": "data_describe",
    "count": "data_count",
    "browse": "data_browse",
    "query": "data_query",
    "explain": "data_explain",
    "cancel": "data_cancel",
    "export": "data_export",
    "relations": "data_relations",
    "access": "data_access",
    "saved list": "data_saved_list",
    "saved show": "data_saved_get",
    "saved create": "data_saved_create",
    "saved update": "data_saved_update",
    "saved delete": "data_saved_delete",
    "saved run": "data_saved_run",
}

__all__ = ["DATA_COMMAND_TOOLS", "DATA_EXIT", "DataCommandProcessor", "json_text", "parse_parameters", "safe_text"]

# ── Terminal safety ─────────────────────────────────────────────────

#: Controls (except tab and line feed), DEL, the C1 range, line and paragraph separators and the bidirectional overrides.
_UNSAFE = re.compile("[\u0000-\u0008\u000b-\u001f\u007f-\u009f\u2028\u2029\u202a-\u202e\u2066-\u2069]")
_JSON_UNSAFE = re.compile("[\u007f-\u009f\u2028\u2029\u202a-\u202e\u2066-\u2069]")


def _spelled(match: "re.Match[str]") -> str:
    code = ord(match.group(0))
    return f"\\x{code:02x}" if code <= 0xFF else f"\\u{code:04x}"


def safe_text(text: str) -> str:
    """Text of a database (or of an error) for a terminal: control sequences are spelled out, never sent.  Line feeds and tabs stay."""
    return _UNSAFE.sub(_spelled, re.sub(r"\r\n?", "\n", text))


def safe_cell(text: str) -> str:
    """A table cell: one line, so a line feed and a tab are spelled out as well."""
    return safe_text(text).replace("\n", "\\n").replace("\t", "\\t")


def json_text(value: Any) -> str:
    """The JSON of an answer as text: a character a terminal could act on (C1 controls, separators, bidirectional overrides)
    that the JSON encoder leaves as it is becomes its ``\\uNNNN`` escape, which is the same JSON string."""
    text = json.dumps(wire_json(value), indent=2, ensure_ascii=False)
    return _JSON_UNSAFE.sub(lambda m: f"\\u{ord(m.group(0)):04x}", text)


# ── Reading the command line ────────────────────────────────────────


_OPTION_WORD = re.compile(r"^(--?)([A-Za-z][\w-]*)(=|$)", re.ASCII)


def _normalized(name: str) -> str:
    """An option name as it is compared: without case and dashes (``--maxRows`` is ``--max-rows``)."""
    return name.replace("-", "").lower()


def _words_around_terminator(command: CliProcessCommand) -> tuple[list[str], list[str]]:
    """The words of the raw line before and after a ``--`` (the options end there); both empty when the line is missing or cannot be read."""
    try:
        words = split_shell_words(command.raw_command or "")
    except Exception:  # noqa: BLE001 - an unbalanced quote: the parsed args alone
        return [], []
    if "--" in words:
        end = words.index("--")
        return words[:end], words[end + 1:]
    return words, []


def _typed_options(words: list[str]) -> dict[str, str]:
    """The options among the words, each by its name with the dashes as typed (``{"z": "-z", "Max-Row": "--Max-Row"}``), in the order given."""
    typed: dict[str, str] = {}
    for word in words:
        match = _OPTION_WORD.match(word)
        if match is not None and match.group(2) not in typed:
            typed[match.group(2)] = f"{match.group(1)}{match.group(2)}"
    return typed


def _declared_names(parameters: Optional[list[CliCommandParameterDescriptor]]) -> dict[str, str]:
    """The spellings an option goes by (the declared name and its aliases), each by its comparable name."""
    declared: dict[str, str] = {}
    for p in parameters or []:
        for name in [p.name, *(p.aliases or [])]:
            declared[_normalized(name)] = name
    return declared


def check_options(command: CliProcessCommand, declared: dict[str, str]) -> tuple[list[str], dict[str, Any]]:
    """The options of a command line against the declared ones (``declared``: comparable name to declared name).  Returns the unknown ones, as typed (``-z``,
    ``--zz``), once each in the order given, and the given ones under their declared names (``maxRows`` as ``max-rows``), so every reader finds what was typed.
    The raw line is read as well as the parsed args: a client that kept ``--name=value`` as text still has its mistake found.  Words after a ``--`` are not
    options, whatever the client made of them; ``value`` is the positional text some callers keep under that name, unless ``--value`` was typed."""
    before, after = _words_around_terminator(command)
    on_line = _typed_options(before)
    after_terminator = _typed_options(after)
    unknown = [typed for name, typed in on_line.items() if _normalized(name) not in declared]
    args: dict[str, Any] = {}
    for key, value in (command.args or {}).items():
        name = declared.get(_normalized(key))
        if name is not None:
            if name not in args or key == name:
                args[name] = value
        elif key in on_line or (key in after_terminator and key not in on_line):
            continue  # found on the line above, or text after the terminator
        elif key == "value":
            args[key] = value
        else:
            unknown.append(f"-{key}" if len(key) == 1 else f"--{key}")
    return list(dict.fromkeys(unknown)), args


def unknown_options(command: CliProcessCommand, declared: Any) -> list[str]:
    """The options of the command line that are not declared (a collection of names), as typed, once each, in the order given."""
    return check_options(command, {_normalized(name): name for name in declared})[0]


class UsageError(Exception):
    """A mistake in the command line (exit code 2)."""


def _flag(command: CliProcessCommand, *names: str) -> Any:
    args = command.args or {}
    for name in names:
        value = args.get(name)
        if value is not None:
            return value
    return None


def _as_text(value: Any) -> str:
    """``String(value)``: a whole number the client parsed as a float stays its digits."""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _text(command: CliProcessCommand, *names: str) -> Optional[str]:
    """A text flag: absent is ``None``; a flag without a value is a mistake."""
    value = _flag(command, *names)
    if value is None or value is False:
        return None
    if value is True:
        raise UsageError(f"--{names[0]} needs a value.")
    return _as_text(value)


def _whole(command: CliProcessCommand, *names: str) -> Optional[int]:
    """A whole-number flag."""
    value = _text(command, *names)
    if value is None:
        return None
    if not re.fullmatch(r"[0-9]+", value.strip()):
        raise UsageError(f"--{names[0]} must be a whole number.")
    return int(value.strip())


def _bool(command: CliProcessCommand, *names: str) -> bool:
    """A yes-or-no flag (``--name``, ``--name true``, ``--name false``)."""
    value = _flag(command, *names)
    return value is True or value == "true"


def _param_flags(command: CliProcessCommand) -> list[str]:
    """The ``--param`` values of a command line, however the client sent them (each ``--param`` once, in order)."""
    found: list[str] = []
    try:
        words = split_shell_words(command.raw_command or "")
        i = 0
        while i < len(words):
            word = words[i]
            if word == "--param" and i + 1 < len(words):
                i += 1
                found.append(words[i])
            elif word.startswith("--param="):
                found.append(word[len("--param="):])
            i += 1
    except Exception:  # noqa: BLE001 - an unbalanced quote: the parsed args below
        pass
    if found:
        return found
    given = (command.args or {}).get("param")
    if isinstance(given, list):
        return [str(g) for g in given]
    if isinstance(given, str):
        return [given]
    if given is True:
        raise UsageError("--param needs name=value or name:type=value.")
    return []


def _parameter_value(name: str, kind: Optional[str], raw: str) -> Any:
    """One ``--param name[:type]=value`` as the value the request carries (a numeric type keeps its text: it is bound exactly)."""
    if kind == "null":
        return None
    if kind == "boolean":
        if not re.fullmatch(r"(?i)true|false", raw.strip()):
            raise UsageError(f"--param {name}:boolean needs true or false.")
        return raw.strip().lower() == "true"
    if kind == "json":
        try:
            return parse_json(raw)
        except (ValueError, RecursionError):
            raise UsageError(f"--param {name}:json needs a JSON value.") from None
    return raw


def parse_parameters(command: CliProcessCommand) -> dict[str, Any]:
    """``--param name=value`` and ``--param name:type=value``: ``{"parameters"?, "parameterTypes"?}`` (the values and their declared types)."""
    parameters: dict[str, Any] = {}
    types: dict[str, str] = {}
    for item in _param_flags(command):
        eq = item.find("=")
        if eq <= 0:
            raise UsageError(f"--param {item}: write name=value or name:type=value (types: {', '.join(DATA_EXPLORER_PARAMETER_TYPES)}).")
        left = item[:eq]
        colon = left.rfind(":")
        name = left if colon < 0 else left[:colon]
        kind = None if colon < 0 else left[colon + 1:]
        if not name:
            raise UsageError(f"--param {item}: the name is empty.")
        if kind is not None and not is_parameter_type(kind):
            raise UsageError(f'--param {item}: the type "{kind}" is none of {", ".join(DATA_EXPLORER_PARAMETER_TYPES)} (invalid_parameter).')
        if name in parameters:
            raise UsageError(f"--param {name} is given twice.")
        parameters[name] = _parameter_value(name, kind, item[eq + 1:])
        if kind:
            types[name] = kind
    out: dict[str, Any] = {}
    if parameters:
        out["parameters"] = parameters
    if types:
        out["parameterTypes"] = types
    return out


# ── Writing the answers ─────────────────────────────────────────────


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _cell_of(value: Any, kind: Optional[str] = None) -> Any:
    """A cell as the table block takes it, as the Node server writes it: a boolean is the text ``true`` or ``false`` and a list or an object is its JSON text,
    whatever the column's type (``kind`` is the column's business, not the cell's)."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
            return js_number_to_string(value)
        return value
    if isinstance(value, str):
        return safe_cell(value)
    if isinstance(value, (dict, list, tuple)):
        return safe_cell(json.dumps(wire_json(value), ensure_ascii=False, separators=(",", ":")))
    return str(value)


def write_table(out: CliOutput, titles: list[str], rows: list[list[Any]], types: Optional[list[Optional[str]]] = None) -> None:
    """Writes rows as a table: a column whose cells are all numbers is a number column, the rest text."""
    cells = [[_cell_of(cell, types[i] if types and i < len(types) else None) for i, cell in enumerate(row)] for row in rows]
    columns = []
    for i, title in enumerate(titles):
        kind = types[i] if types and i < len(types) and types[i] else None
        if kind is None:
            numeric = bool(cells) and all(r[i] is None or _is_number(r[i]) for r in cells) and any(_is_number(r[i]) for r in cells)
            kind = "number" if numeric else "text"
        columns.append({"key": f"c{i}", "title": safe_cell(title), "type": kind})
    out.table(cells, columns)


def _plural(count: Any, one: str, many: str) -> str:
    return one if count == 1 else many


def write_set(out: CliOutput, result_set: dict[str, Any], heading: Optional[str] = None) -> None:
    """One result set: the statement (of a script), the rows as a table with their column types, the notes."""
    if heading:
        out.info(safe_cell(heading))
    if result_set.get("error"):
        out.error(safe_text(scrub_secrets(str(result_set["error"]))))
    rows = result_set.get("rows") or []
    names: list[str] = list(result_set.get("columns") or [])
    if rows and isinstance(rows[0], dict):
        # Document rows: the keys of the first rows are the columns
        keys = dict.fromkeys(names)
        for row in rows[:50]:
            for key in row:
                keys.setdefault(key)
        names = list(keys)
        matrix: list[list[Any]] = [[row.get(key) for key in names] for row in rows]
    else:
        matrix = rows
    types = result_set.get("columnTypes") or []
    if names:
        titles = [f"{name} ({types[i]})" if i < len(types) and types[i] else name for i, name in enumerate(names)]
        write_table(out, titles, matrix)
    affected = result_set.get("affectedRows")
    count = result_set.get("rowCount", len(matrix))
    if affected is not None:
        out.success(f"{affected} row{_plural(affected, '', 's')} affected")
    elif names:
        took = result_set.get("executionTime")
        out.info(f"{count} row{_plural(count, '', 's')}{f' in {took} ms' if took is not None else ''}")
    if result_set.get("truncated"):
        out.warning("Truncated: more rows exist than are shown (the source caps the rows of a result; narrow the query or lower --max-rows).")


def write_result(out: CliOutput, data: dict[str, Any]) -> None:
    """The result of a query: every result set one after another, the notices of the database, the query as it ran."""
    results = data.get("results")
    sets: list[dict[str, Any]] = results if isinstance(results, list) and results else [data]
    for i, result_set in enumerate(sets):
        statement = result_set.get("statement")
        heading = f"Result {i + 1} of {len(sets)}{f': {statement.strip()}' if statement else ''}" if len(sets) > 1 else None
        write_set(out, result_set, heading)
    for message in data.get("messages") or []:
        out.info(safe_text(scrub_secrets(str(message))))
    if data.get("executedQuery"):
        out.info(f"Ran as: {safe_cell(str(data['executedQuery']))}")


def _write_failure(out: CliOutput, answer: DataAnswer) -> None:
    """The refusal or failure of an operation: its code and message, scrubbed of credentials."""
    out.error(safe_text(f"{answer.error_code + ': ' if answer.error_code else ''}{answer.error or 'The operation failed'}"))


def _write_confirmation(out: CliOutput, answer: DataAnswer, command: CliProcessCommand) -> None:
    """The statements a request that changes data would run, the token and the command line that confirms them."""
    confirmation = answer.confirmation or {}
    out.warning("Not executed: this request changes data. Show it to the person; run it only if they agree, with the token below (single use, valid for 5 minutes, only for exactly this source, text and parameters).")
    write_table(
        out, ["Statement", "Kind", "Object", "Estimated rows"],
        [[str(s.get("statement", "")).strip(), s.get("kind"), s.get("object"), s.get("estimatedRows")] for s in confirmation.get("statements", [])],
        ["code", "text", "text", "number"],
    )
    out.key_value({"Token": confirmation.get("token")})
    raw = re.sub(r"\s+--confirm(\s+\S+)?\s*$", "", command.raw_command or "").strip()
    if raw:
        out.code(f"{raw} --confirm {confirmation.get('token')}", title="Run it again with")


class Env:
    """What every sub-command is given."""

    def __init__(
        self, facade: DataExplorerFacade, command: CliProcessCommand, out: CliOutput, call: DataCall, positionals: list[str], json_output: bool,
        sources: Callable[[], Optional[DataExplorerSourceManager]] = lambda: None,
    ) -> None:
        self.facade = facade
        self.sources = sources
        self.command = command
        self.out = out
        self.call = call
        self.positionals = positionals
        self.json = json_output


def _finish(env: Env, answer: DataAnswer, render: Callable[[dict[str, Any]], Any]) -> int:
    """Ends an operation: ``--json`` prints the REST answer, otherwise ``render`` writes the success; a failure is its code
    and message (exit 1), a request that needs confirmation its statements and token (exit 2)."""
    # A refused argument is a mistake in the command line (2), like a missing one
    exit_code = EXIT_OK if answer.ok else EXIT_USAGE if answer.confirmation or answer.error_code == "invalid_argument" else EXIT_FAILED
    if env.json:
        env.out.text(json_text(answer.body if answer.body is not None else answer.data))
        return exit_code
    if answer.ok:
        render(answer.data)
        return EXIT_OK
    if answer.confirmation:
        _write_confirmation(env.out, answer, env.command)
        return EXIT_USAGE
    _write_failure(env.out, answer)
    return exit_code


def _need(env: Env, *names: str) -> list[str]:
    """The first positionals as the named arguments; a missing one is a usage error."""
    if len(env.positionals) < len(names):
        raise UsageError(f"Give {' '.join(f'<{n}>' for n in names)}.")
    return env.positionals[: len(names)]


def _query_text(env: Env, skip: int, flag_name: str = "query") -> str:
    """The text of a query: the words after the named arguments, joined as typed."""
    given = _text(env.command, flag_name)
    words = env.positionals[skip:]
    if given is not None and words:
        raise UsageError(f"Give the text as arguments or with --{flag_name}, not both.")
    result = given if given is not None else " ".join(words)
    if not result.strip():
        raise UsageError("Give the query text.")
    return result


# ── The sub-commands ────────────────────────────────────────────────


def _param(name: str, description: str, kind: str = "string", aliases: Optional[list[str]] = None, default: Any = None,
           allowed: Optional[list[str]] = None, examples: Optional[list[str]] = None) -> CliCommandParameterDescriptor:
    return CliCommandParameterDescriptor(name, description, False, kind, aliases, default, allowed, examples)


_JSON = _param("json", "Print exactly the JSON the REST route answers", "boolean")
_PARAM = _param(
    "param", "A query parameter: name=value (text) or name:type=value (types: " + ", ".join(DATA_EXPLORER_PARAMETER_TYPES)
    + "); repeat for several. Exact numbers travel as text, with their type", examples=["id:integer=9007199254740993", "price:decimal=12345678901234567890", "name=Ada"],
)
_REQUEST_ID = _param("request-id", "A name for this run, so `data cancel <id>` can stop it")
_CONFIRM = _param("confirm", "The token of the answer that listed what a statement would change (single use, 5 minutes); runs exactly that request")
_STATEMENT = _param("statement", "For a script: the number of the statement to run (from 0), or all (default)")
_MAX_ROWS = _param("max-rows", "At most this many rows (can only lower the source cap)", "number")
_QUERY = _param("query", "The query text, instead of writing it after the source")
_PAGE = _param("page", "Page number, from 1", "number")
_SIZE = _param("size", "Rows or items per page", "number")
_CURSOR = _param("cursor", "Continue after this cursor (sources that page by cursor): the next cursor of the previous answer")


def _refuse_unknown(command: CliProcessCommand, out: CliOutput, usage: str) -> Optional[int]:
    """The group commands (``data``, ``data saved``) only list their sub-commands, so ``--json`` is the one option they know."""
    unknown, _ = check_options(command, _declared_names([_JSON]))
    if not unknown:
        return None
    message = f"unknown option {', '.join(unknown)}"
    if _bool(command, "json"):
        out.text(json_text({"error": message, "errorCode": "usage"}))
    else:
        out.error(safe_text(message))
        out.info(f"Usage: {usage}")
    return EXIT_USAGE


def _gave_yes(command: CliProcessCommand) -> bool:
    """Whether ``--yes`` or ``-y`` was given (a name compared without case)."""
    return any(_normalized(key) in ("yes", "y") and value is not None for key, value in (command.args or {}).items())


class _Leaf(CliCommandProcessor):
    """One sub-command: the call is made as the calling user; a usage mistake is exit code 2, anything unexpected exit code 1."""

    # plain attributes (not the base class's properties) so each sub-command sets them per instance
    command = ""
    description = ""
    aliases: Any = None
    examples: Any = None
    documentation: Any = None
    module: Any = "data"
    icon: Any = None
    processors: Any = None
    parameters: Any = None
    required_permissions: Any = None
    value_required: Any = None

    def __init__(
        self, facade: Callable[[], Optional[DataExplorerFacade]], path: str, command: str, description: str, usage: str,
        run: Callable[[Env], Any], examples: list[tuple[str, str]], parameters: Optional[list[CliCommandParameterDescriptor]] = None,
        documentation: Optional[str] = None, aliases: Optional[list[str]] = None,
        sources: Callable[[], Optional[DataExplorerSourceManager]] = lambda: None,
    ) -> None:
        self._facade = facade
        self._sources = sources
        self._path = path
        self._usage = usage
        self._run = run
        self.command = command
        self.description = description
        self.aliases = aliases
        self.documentation = f"Usage: data {path} {usage}\n\n{documentation or description}"
        self.parameters = [*(parameters or []), _JSON]
        self._declared = _declared_names(self.parameters)
        self.examples = [CliCommandExample(c, d) for c, d in examples]

    async def handle_output(self, typed: CliProcessCommand, out: CliOutput, cancellation_event: Optional[asyncio.Event] = None) -> int:
        facade = self._facade()
        command = typed
        as_json = _bool(typed, "json")

        def usage(message: str) -> int:
            if as_json:
                out.text(json_text({"error": message, "errorCode": "usage"}))
            else:
                out.error(safe_text(message))
                out.info(f"Usage: data {self._path} {self._usage}")
            return EXIT_USAGE

        if facade is None:
            out.error("The data explorer is not available on this server.")
            return EXIT_FAILED
        try:
            if _gave_yes(typed):
                raise UsageError("--yes does not exist on the server: a statement that changes data runs only with --confirm <token> of the answer that listed it.")
            # An option the sub-command does not declare is a mistake (``--max-row``), never ignored: the query would run with the default cap
            unknown, args = check_options(typed, self._declared)
            if unknown:
                raise UsageError(f"unknown option {', '.join(unknown)}")
            command = dataclasses.replace(typed, args=args)
            env = Env(facade, command, out, DataCall(caller=facade.current_caller(), signal=cancellation_event), get_positionals(command), as_json, self._sources)
            return int(await self._run(env))
        except UsageError as err:
            return usage(str(err))
        except Exception as err:  # noqa: BLE001 - reported, never a credential of a connection string in it
            message = safe_text(scrub_secrets(str(err) or type(err).__name__))
            if as_json:
                out.text(json_text({"error": message}))
            else:
                out.error(message)
            return EXIT_FAILED


def _run_arguments(env: Env) -> dict[str, Any]:
    """The arguments ``data query``, ``data saved run`` and the like share for a run."""
    command = env.command
    statement = _text(command, "statement")
    max_rows = _whole(command, "max-rows", "maxRows")
    request_id = _text(command, "request-id", "requestId")
    confirm = _text(command, "confirm")
    args: dict[str, Any] = dict(parse_parameters(command))
    if statement is not None:
        if statement == "all":
            args["statement"] = "all"
        elif re.fullmatch(r"[0-9]+", statement):
            args["statement"] = int(statement)
        else:
            raise UsageError("--statement must be all or the number of a statement, from 0.")
    if max_rows is not None:
        args["maxRows"] = max_rows
    if request_id is not None:
        args["requestId"] = request_id
    if confirm is not None:
        args["confirmationToken"] = confirm
    return args


# ── data sources add|set|rm|list|types ──────────────────────────────


async def _admin_sources(env: Env, run: Callable[[DataExplorerSourceManager], Any], render: Callable[[Any], Any]) -> int:
    """Runs a sources administration call: needs ``data:admin``; a refusal of the manager is its message (and the fields it names), exit code 1."""
    check = getattr(env.call.caller, "has_permission", None)
    if callable(check) and not check(DATA_ADMIN_PERMISSION):
        return _fail_admin(env, f"forbidden: missing permission {DATA_ADMIN_PERMISSION}", "forbidden")
    manager = env.sources()
    if manager is None:
        return _fail_admin(env, "The data sources are not available on this server.", "not_ready")
    try:
        data = wire_json(await run(manager))
    except DataExplorerSourceError as err:
        fields = [f"{k}: {v}" for k, v in (err.fields or {}).items()]
        return _fail_admin(env, "\n".join([str(err), *fields]), err.code, err.fields)
    if env.json:
        env.out.text(json_text(data))
    else:
        render(data)
    return EXIT_OK


def _fail_admin(env: Env, message: str, code: str, fields: Optional[dict[str, str]] = None) -> int:
    if env.json:
        env.out.text(json_text({"error": message, "code": code, **({"fields": fields} if fields else {})}))
    else:
        env.out.error(safe_text(scrub_secrets(message)))
    return EXIT_FAILED


def _source_state_row(s: dict[str, Any]) -> list[Any]:
    return [s.get("name"), s.get("type"), s.get("origin"), s.get("state"), s.get("connection") or None, s.get("readOnly") is not False, s.get("maxRows"), s.get("message")]


def _source_input_of(env: Env) -> dict[str, Any]:
    """The options a source is made or changed with, as the input the admin API takes."""
    data: dict[str, Any] = {}
    connection = _text(env.command, "connection")
    if connection is not None:
        data["connection"] = connection
    type_ = _text(env.command, "type")
    if type_ is not None:
        data["type"] = type_
    description = _text(env.command, "description")
    if description is not None:
        data["description"] = description
    read_write, read_only = _bool(env.command, "read-write", "readWrite"), _bool(env.command, "read-only", "readOnly")
    if read_write:
        data["readOnly"] = False
    if read_only:
        data["readOnly"] = True
    if read_write and read_only:
        raise UsageError("Give --read-write or --read-only, not both.")
    max_rows = _whole(env.command, "max-rows", "maxRows")
    if max_rows is not None:
        data["maxRows"] = max_rows
    timeout = _whole(env.command, "timeout", "timeoutMs")
    if timeout is not None:
        data["timeoutMs"] = timeout
    return data


_SOURCE_OPTIONS = [
    _param("connection", "The connection the source reads (a name from `connections list`)"),
    _param("type", "The source type (`data sources types`); optional when the connection fits one"),
    _param("description", "Shown next to the name"),
    _param("read-write", "Queries may change data (the default is read-only)", "boolean"),
    _param("read-only", "Queries may only read", "boolean"),
    _param("max-rows", "At most this many rows per query", "number"),
    _param("timeout", "Query timeout in milliseconds", "number"),
]


def _sources_admin_leaves(make: Callable[..., _Leaf]) -> list[_Leaf]:
    async def run_list(env: Env) -> int:
        page, size, q = _whole(env.command, "page"), _whole(env.command, "size"), _text(env.command, "q")

        def render(data: dict[str, Any]) -> None:
            items = data.get("items") or []
            if not items:
                env.out.info("No data sources.")
                return
            write_table(env.out, ["Name", "Type", "Origin", "State", "Connection", "Read-only", "Row cap", "Message"], [_source_state_row(s) for s in items],
                        ["text", "text", "text", "text", "text", "bool", "number", "text"])

        async def call(m: DataExplorerSourceManager) -> Any:
            listed = m.list(page=page or None, size=size or None, q=q or None)
            return {"items": [s.to_json() for s in listed["items"]], "total": listed["total"]}

        return await _admin_sources(env, call, render)

    list_ = make("sources list", "list", "List every data source with its type, origin and state (needs data:admin)", "[--q <text>] [--page <n>] [--size <n>] [--json]", run_list,
                 [("data sources list", "Every source, with the broken ones marked error")],
                 parameters=[_param("q", "Only sources whose name, description, type or connection contains this text"), _PAGE, _SIZE])

    async def run_types(env: Env) -> int:
        def render(rows: list[dict[str, Any]]) -> None:
            if not rows:
                env.out.info("No source types: install a data explorer provider plugin.")
                return
            write_table(env.out, ["Type", "Title", "Connection types", "Language"],
                        [[t.get("type"), t.get("title"), t.get("connectionTypes") or [], f"{t['language']} ({t['dialect']})" if t.get("dialect") else t.get("language")] for t in rows],
                        ["text", "text", "tags", "text"])

        async def call(m: DataExplorerSourceManager) -> Any:
            return m.type_infos()

        return await _admin_sources(env, call, render)

    types = make("sources types", "types", "The source types this server can open (needs data:admin)", "[--json]", run_types,
                 [("data sources types", "The types and the connection types they read")])

    async def run_add(env: Env) -> int:
        (name,) = _need(env, "name")
        data = _source_input_of(env)
        if not data.get("connection"):
            raise UsageError("Give --connection <name>.")

        async def call(m: DataExplorerSourceManager) -> Any:
            return (await m.create({**data, "name": name})).to_json()

        return await _admin_sources(env, call, lambda d: env.out.success(
            f"Created data source {safe_cell(str(d['name']))} ({safe_cell(str(d['state']))}).{' ' + safe_cell(str(d['message'])) if d.get('message') else ''}"))

    add = make("sources add", "add", "Create a stored data source on a connection (needs data:admin)",
               "<name> --connection <name> [--type <type>] [--description <text>] [--read-write] [--max-rows <n>] [--timeout <ms>] [--json]", run_add,
               [("data sources add main --connection app --max-rows 500", "A read-only source on the connection app")],
               documentation="A source holds no credential: it names a connection (`connections add`). It is read-only unless you give --read-write.", parameters=_SOURCE_OPTIONS)

    async def run_set(env: Env) -> int:
        (name,) = _need(env, "name")
        data = _source_input_of(env)
        if not data:
            raise UsageError("Give at least one option to change.")

        async def call(m: DataExplorerSourceManager) -> Any:
            current = m.get(name)
            if current is None:
                raise DataExplorerSourceError("not_found", f"no data source named {name}")
            rest = {k: v for k, v in current.to_json().items() if k not in ("state", "message", "origin", "createdAt", "updatedAt", "version")}
            return (await m.update(name, {**rest, **data, "name": name}, current.version)).to_json()

        return await _admin_sources(env, call, lambda d: env.out.success(f"Updated data source {safe_cell(str(d['name']))} (version {d['version']})."))

    set_ = make("sources set", "set", "Change a stored data source: only the options you give change (needs data:admin)",
                "<name> [--connection <name>] [--type <type>] [--description <text>] [--read-write | --read-only] [--max-rows <n>] [--timeout <ms>] [--json]", run_set,
                [("data sources set main --read-write", "Lets queries change data")], parameters=_SOURCE_OPTIONS)

    async def run_rm(env: Env) -> int:
        (name,) = _need(env, "name")

        async def call(m: DataExplorerSourceManager) -> Any:
            if not await m.delete(name):
                raise DataExplorerSourceError("not_found", f"no data source named {name}")
            return {"deleted": True}

        return await _admin_sources(env, call, lambda _d: env.out.success(f"Deleted data source {safe_cell(name)}."))

    rm = make("sources rm", "rm", "Delete a stored data source (needs data:admin)", "<name> [--json]", run_rm,
              [("data sources rm main", "Removes the source (its connection stays)")], aliases=["remove", "delete"])
    return [list_, types, add, set_, rm]


def _leaves(facade: Callable[[], Optional[DataExplorerFacade]], source_manager: Callable[[], Optional[DataExplorerSourceManager]] = lambda: None) -> list[Any]:
    def make(path: str, command: str, description: str, usage: str, run: Callable[[Env], Any], examples: list[tuple[str, str]], **extra: Any) -> _Leaf:
        return _Leaf(facade, path, command, description, usage, run, examples, sources=source_manager, **extra)

    # ── sources, schema, objects, describe, count ───────────────────

    async def run_sources(env: Env) -> int:
        def render(data: dict[str, Any]) -> None:
            sources = data.get("sources") or []
            if not sources:
                env.out.info("No data sources.")
                return
            write_table(
                env.out, ["Name", "Language", "Kind", "Read-only", "Row cap", "Capabilities", "Description"],
                [[s.get("name"), f"{s['language']} ({s['dialect']})" if s.get("dialect") else s.get("language"), s.get("kind"), s.get("readOnly") is not False,
                  s.get("maxRows"), [k for k, v in (s.get("capabilities") or {}).items() if v], s.get("description")] for s in sources],
                ["text", "text", "text", "bool", "number", "tags", "text"],
            )

        return _finish(env, await env.facade.sources(env.call), render)

    sources = make("sources", "sources", "List the data sources you may use", "[--json]", run_sources,
                   [("data sources", "The sources, their language, kind, capabilities and row cap"), ("data sources --json", "The same as the GET /sources JSON")])
    sources.processors = _sources_admin_leaves(make)

    async def run_schema(env: Env) -> int:
        (source,) = _need(env, "source")

        def render(data: dict[str, Any]) -> None:
            write_table(
                env.out, ["Name", "Type", "Columns"],
                [[f"{t['namespace']}.{t['name']}" if t.get("namespace") else t["name"], t.get("type"),
                  [f"{c['name']} {c['type']}{' PK' if c.get('primaryKey') else ''}{'' if c.get('nullable') else ' NOT NULL'}" for c in t.get("columns", [])]]
                 for t in data.get("tables", [])],
                ["text", "text", "tags"],
            )

        return _finish(env, await env.facade.schema({"source": source}, env.call), render)

    schema = make("schema", "schema", "The tables (or collections) of a source and their columns", "<source> [--json]", run_schema,
                  [("data schema main", "Every allowed table of the source main with its columns")])

    async def run_objects(env: Env) -> int:
        (source,) = _need(env, "source")
        kind = _text(env.command, "kind")
        args = {"source": source, "namespace": _text(env.command, "namespace"), "q": _text(env.command, "search", "q"),
                "page": _whole(env.command, "page"), "size": _whole(env.command, "size"), "cursor": _text(env.command, "cursor")}

        def render(data: dict[str, Any]) -> None:
            items = [o for o in data.get("items", []) if not kind or str(o.get("type")).lower() == kind.lower()]
            write_table(
                env.out, ["Name", "Namespace", "Type", "Rows"],
                [[o.get("label") or o.get("name"), o.get("namespace"), f"{o['type']} ({o['subtype']})" if o.get("subtype") else o.get("type"), o.get("rows")] for o in items],
                ["text", "text", "text", "number"],
            )
            total = f" of {data['total']}" if data.get("total") is not None else ""
            nxt = f" | next: --cursor {safe_cell(str(data['nextCursor']))}" if data.get("nextCursor") else ""
            env.out.info(f"{len(items)} object{_plural(len(items), '', 's')}{total}{nxt}")

        return _finish(env, await env.facade.objects(args, env.call), render)

    objects = make(
        "objects", "objects", "List the objects of a source: tables, views, collections, keys or indices",
        "<source> [--search <text>] [--namespace <name>] [--kind <type>] [--page <n>] [--size <n>] [--cursor <c>] [--json]", run_objects,
        [("data objects main --search user --size 20", 'The first 20 objects whose name contains "user"')],
        documentation="List the objects of a source, filtered by its allowed objects. --search matches the name, --namespace narrows to a schema or database. "
                      "--kind keeps only objects of that type (table, view, collection, key, index) among the page that came back.",
        parameters=[_param("search", "Only objects whose name contains this text", aliases=["q"]), _param("namespace", "Only objects of this schema or database"),
                    _param("kind", "Only objects of this type (table, view, collection, key, index); applied to the page"), _PAGE, _SIZE, _CURSOR],
    )

    async def run_describe(env: Env) -> int:
        source, obj = _need(env, "source", "object")

        def render(data: dict[str, Any]) -> None:
            o = data.get("object") or {}
            entries: dict[str, Any] = {"Object": safe_cell(str(o.get("label") or o.get("name") or obj)), "Type": safe_cell(str(o.get("type") or ""))}
            if o.get("namespace"):
                entries["Namespace"] = safe_cell(str(o["namespace"]))
            env.out.key_value(entries)
            write_table(
                env.out, ["Field", "Type", "Key", "Nullable", "Default", "References", "Masked"],
                [[f.get("name"), f.get("type"), f.get("key"), f.get("nullable"), f.get("default"),
                  f"{f['references']['object']}.{f['references']['field']}" if f.get("references") else None, f.get("masked") is True] for f in data.get("fields", [])],
                ["text", "text", "text", "bool", "text", "text", "bool"],
            )
            indexes = data.get("indexes") or []
            if indexes:
                env.out.heading("Indexes", level=2)
                write_table(env.out, ["Name", "Fields", "Unique", "Primary"], [[i.get("name"), i.get("fields"), i.get("unique") is True, i.get("primary") is True] for i in indexes], ["text", "tags", "bool", "bool"])
            references = data.get("references") or []
            if references:
                env.out.heading("References", level=2)
                write_table(env.out, ["Name", "Fields", "Object", "Its fields"], [[r.get("name"), r.get("fields"), r.get("object"), r.get("referencedFields")] for r in references], ["text", "tags", "text", "tags"])
            properties = data.get("properties") or []
            if properties:
                env.out.key_value({safe_cell(str(p["name"])): safe_cell(str(p["value"])) for p in properties})
            if data.get("sample"):
                env.out.heading("Sample", level=2)
                write_set(env.out, data["sample"])

        return _finish(env, await env.facade.describe({"source": source, "object": obj}, env.call), render)

    describe = make("describe", "describe", "Describe one object: fields, indexes, references, properties and a sample", "<source> <object> [--json]", run_describe,
                    [("data describe main users", "The fields, indexes and foreign keys of users")])

    async def run_count(env: Env) -> int:
        source, obj = _need(env, "source", "object")

        def render(data: dict[str, Any]) -> None:
            env.out.key_value({"Object": safe_cell(str(data.get("object"))), "Count": {"value": data.get("count"), "type": "number"}, "Estimated": {"value": data.get("estimated") is True, "type": "bool"}})

        return _finish(env, await env.facade.count({"source": source, "object": obj}, env.call), render)

    count = make("count", "count", "Count the rows of an object (exact, or an estimate: the answer says which)", "<source> <object> [--json]", run_count,
                 [("data count main users", "How many rows users has")])

    async def run_browse(env: Env) -> int:
        source, obj = _need(env, "source", "object")
        fields = _text(env.command, "fields")
        if fields is not None and env.json:
            raise UsageError("--fields cannot be used with --json (the JSON is the whole answer).")
        sort = _text(env.command, "sort")
        args: dict[str, Any] = {"source": source, "object": obj, "page": _whole(env.command, "page"), "size": _whole(env.command, "size"),
                                "cursor": _text(env.command, "cursor"), "requestId": _text(env.command, "request-id", "requestId")}
        if sort:
            args["sort"] = {"field": sort, **({"descending": True} if _bool(env.command, "desc") else {})}

        def render(data: dict[str, Any]) -> None:
            shown = data
            if fields:
                wanted = [f.strip() for f in fields.split(",") if f.strip()]
                names = data.get("columns")
                if names:
                    missing = [f for f in wanted if f not in names]
                    if missing:
                        raise UsageError(f"--fields: no such column: {', '.join(missing)} (the columns are {', '.join(names)}).")
                    at = [names.index(f) for f in wanted]
                    types = data.get("columnTypes")
                    shown = {**data, "columns": wanted, "rows": [[row[i] for i in at] for row in data.get("rows", [])]}
                    if types:
                        shown["columnTypes"] = [types[i] for i in at]
            write_set(env.out, shown)
            bits = [f"page {data['page']}" if data.get("page") is not None else "", f"size {data.get('size')}",
                    f"{data['total']} in total" if data.get("total") is not None else "",
                    f"next: --cursor {safe_cell(str(data['nextCursor']))}" if data.get("nextCursor") else ""]
            env.out.info(" | ".join(b for b in bits if b))

        return _finish(env, await env.facade.browse(args, env.call), render)

    browse = make(
        "browse", "browse", "Read a page of rows of an object, without writing a query",
        "<source> <object> [--fields a,b] [--sort <field> [--desc]] [--page <n>] [--size <n>] [--cursor <c>] [--request-id <id>] [--json]", run_browse,
        [("data browse main users --sort created --desc --size 20", "The 20 newest users"), ("data browse main users --fields id,email --page 2", "Two columns of the second page")],
        documentation="Read a page of an object. --sort names a field data describe lists (--desc sorts descending). --fields shows only those columns (not with --json, which prints the whole answer).",
        parameters=[_param("fields", "Show only these columns (comma separated)"), _param("sort", "Sort by this field"), _param("desc", "Sort descending", "boolean"), _PAGE, _SIZE, _CURSOR, _REQUEST_ID],
    )

    # ── query, explain, cancel, export ──────────────────────────────

    async def run_query(env: Env) -> int:
        (source,) = _need(env, "source")
        args = {"source": source, "query": _query_text(env, 1), **_run_arguments(env)}
        return _finish(env, await env.facade.execute(args, env.call), lambda data: write_result(env.out, data))

    query = make(
        "query", "query", "Run a query or a script against a source",
        "<source> <text...> [--param name[:type]=value ...] [--max-rows <n>] [--statement <n|all>] [--request-id <id>] [--confirm <token>] [--json]", run_query,
        [('data query main "select id, name from users where id = @id" --param id:integer=42', "A query with a typed parameter"),
         ('data query main "delete from sessions where expired = 1"', "A write: answers the statements and a token (exit code 2)"),
         ('data query main "delete from sessions where expired = 1" --confirm <token>', "Runs it, with the token of the first answer")],
        documentation="Run a query or a script. The source's read-only rule, allowed objects, masked columns, row cap and rate limit apply. A statement that changes data is NOT run "
                      "on the first call: the answer lists what it would change and a token, and the exit code is 2. Run the same command again with --confirm <token> (the identical "
                      "source, text and parameters) to run it; the token is single use and valid for 5 minutes. There is no --yes. Write the text in quotes when it holds characters "
                      "the terminal reads (quotes, ;, --).",
        parameters=[_QUERY, _PARAM, _MAX_ROWS, _STATEMENT, _REQUEST_ID, _CONFIRM],
    )

    async def run_explain(env: Env) -> int:
        (source,) = _need(env, "source")
        args = {"source": source, "query": _query_text(env, 1), **parse_parameters(env.command), "requestId": _text(env.command, "request-id", "requestId")}

        def render(data: dict[str, Any]) -> None:
            def node(n: dict[str, Any]) -> dict[str, Any]:
                label = str(n.get("label"))
                if n.get("detail"):
                    label += f" {n['detail']}"
                if n.get("cost") is not None:
                    label += f" (cost {n['cost']})"
                if n.get("rows") is not None:
                    label += f" (rows {n['rows']})"
                return {"label": safe_cell(label), "children": [node(c) for c in n.get("children") or []]}

            if data.get("format") == "tree" and data.get("plan"):
                env.out.tree([node(data["plan"])])
            elif data.get("text"):
                env.out.code(safe_text(str(data["text"])), title="Plan")
            else:
                env.out.json(wire_json(data.get("raw")))

        return _finish(env, await env.facade.explain(args, env.call), render)

    explain = make("explain", "explain", "Show the execution plan of a query without running it", "<source> <text...> [--param name[:type]=value ...] [--request-id <id>] [--json]", run_explain,
                   [('data explain main "select * from users where email = @e" --param e=a@x.io', "The plan of one query")], parameters=[_QUERY, _PARAM, _REQUEST_ID])

    async def run_cancel(env: Env) -> int:
        (request_id,) = _need(env, "requestId")
        return _finish(env, await env.facade.cancel({"requestId": request_id}, env.call), lambda data: env.out.success(f"Cancelled request {safe_cell(str(data['requestId']))}."))

    cancel = make("cancel", "cancel", "Stop a running request of yours by its request id", "<requestId> [--json]", run_cancel,
                  [("data cancel report-1", "Stops the query started with --request-id report-1")])

    async def run_export(env: Env) -> int:
        (source,) = _need(env, "source")
        obj = _text(env.command, "object")
        if obj is not None and len(env.positionals) > 1:
            raise UsageError("Give a query or --object, not both.")
        args: dict[str, Any] = {"source": source, **({"object": obj} if obj is not None else {"query": _query_text(env, 1)}), "format": _text(env.command, "format") or "csv",
                                "maxRows": _whole(env.command, "max-rows", "maxRows"), **parse_parameters(env.command), "requestId": _text(env.command, "request-id", "requestId")}

        def render(data: dict[str, Any]) -> None:
            env.out.code(safe_text(str(data["content"])), language=str(data["format"]), title=f"{data['rows']} row{_plural(data['rows'], '', 's')} as {data['format']}")
            if data.get("truncated"):
                env.out.warning(f"Cut: more rows exist than the {data['maxRows']} asked for (or than the source's export limit). Raise --max-rows (at most 10000) or use the HTTP export route.")

        return _finish(env, await env.facade.export_text(args, env.call), render)

    exporter = make(
        "export", "export", "Export the rows of a query or an object as csv, json or ndjson text",
        "<source> (<text...> | --object <name>) [--format csv|json|ndjson] [--max-rows <n>] [--param name[:type]=value ...] [--request-id <id>] [--json]", run_export,
        [('data export main "select id, email from users" --format csv --max-rows 100', "The first 100 rows as CSV text"),
         ("data export main --object users --format ndjson", "A whole object (up to 1000 rows) as NDJSON")],
        documentation="Writes the content as the command's output, at most --max-rows rows (default 1000, at most 10000; the source's own export limit and export permission apply) and says "
                      "when it was cut. Large exports belong to the HTTP export route (POST /api/qcli/data-explorer/export), which streams a file. With --json the answer is "
                      "{ source, format, rows, truncated, maxRows, content }.",
        parameters=[_param("object", "Export all rows of this object instead of a query"), _param("format", "csv (default), json or ndjson", default="csv", allowed=["csv", "json", "ndjson"]),
                    _param("max-rows", "Most rows to return, 1 to 10000 (default 1000)", "number"), _QUERY, _PARAM, _REQUEST_ID],
    )

    # ── relations, access ───────────────────────────────────────────

    async def run_relations(env: Env) -> int:
        (source,) = _need(env, "source")
        args = {"source": source, "namespace": _text(env.command, "namespace"), "q": _text(env.command, "search", "q"), "limit": _whole(env.command, "limit")}

        def render(data: dict[str, Any]) -> None:
            objects_ = data.get("objects") or []
            write_table(
                env.out, ["Object", "Type", "Fields"],
                [[f"{o['namespace']}.{o['name']}" if o.get("namespace") else o["name"], o.get("type"),
                  [*(f"{f['name']} {f['type']}{' ' + f['key'] if f.get('key') else ''}" for f in o.get("fields") or []), *([f"+{o['moreFields']} more"] if o.get("moreFields") else [])]] for o in objects_],
                ["text", "text", "tags"],
            )
            relations_ = data.get("relations") or []
            if relations_:
                env.out.heading("Relations", level=2)
                write_table(
                    env.out, ["From", "To", "On delete", "On update"],
                    [[f"{r['from']['object']} ({', '.join(r['from']['fields'])})", f"{r['to']['object']} ({', '.join(r['to']['fields'])})", r.get("onDelete"), r.get("onUpdate")] for r in relations_],
                )
            total = data.get("total")
            cut = " (cut: raise --limit or narrow with --search)" if data.get("truncated") else ""
            env.out.info(f"{len(objects_)} of {total} object{_plural(total, '', 's')}{cut}, {len(relations_)} relation{_plural(len(relations_), '', 's')}")

        return _finish(env, await env.facade.relations(args, env.call), render)

    relations = make(
        "relations", "relations", "The objects of a relational source with their fields and the foreign keys among them", "<source> [--namespace <name>] [--search <text>] [--limit <n>] [--json]", run_relations,
        [("data relations main --namespace public", "The tables of the schema public and how they reference each other")],
        parameters=[_param("namespace", "Only objects of this schema"), _param("search", "Only objects whose name contains this text", aliases=["q"]), _param("limit", "Most objects to list, 1 to 500 (default 200)", "number")],
    )

    async def run_access(env: Env) -> int:
        (source,) = _need(env, "source")
        args = {"source": source, "q": _text(env.command, "search", "q"), "page": _whole(env.command, "page"), "size": _whole(env.command, "size"), "refresh": _bool(env.command, "refresh")}

        def render(data: dict[str, Any]) -> None:
            account = data.get("account") or {}
            server = data.get("server") or {}
            summary = data.get("summary") or {}
            entries: dict[str, Any] = {"Account": safe_cell(str(account.get("name") or ""))}
            if account.get("host"):
                entries["Host"] = safe_cell(str(account["host"]))
            if account.get("database"):
                entries["Database"] = safe_cell(str(account["database"]))
            if account.get("superuser") is not None:
                entries["Superuser"] = {"value": account["superuser"] is True, "type": "bool"}
            entries["Server"] = safe_cell(f"{server.get('product') or ''} {server.get('version') or ''}".strip())
            entries.update({"Read": str(summary.get("read") or ""), "Write": str(summary.get("write") or ""), "DDL": str(summary.get("ddl") or ""), "Admin": str(summary.get("admin") or "")})
            env.out.key_value(entries)
            # Present only for a caller with data:manage
            if isinstance(data.get("roles"), list):
                env.out.key_value({"Roles": ", ".join(safe_cell(str(r)) for r in data["roles"])})
            items = (data.get("objects") or {}).get("items") or []
            write_table(env.out, ["Object", "Privileges"], [[f"{o['namespace']}.{o['object']}" if o.get("namespace") else o["object"], o.get("privileges")] for o in items], ["text", "tags"])
            if isinstance(data.get("grants"), list) and data["grants"]:
                env.out.code(safe_text("\n".join(str(g) for g in data["grants"])), title="Grants")
            for note in data.get("notes") or []:
                env.out.info(safe_text(scrub_secrets(str(note))))

        return _finish(env, await env.facade.access(args, env.call), render)

    access = make(
        "access", "access", "Who a source connects as and what that database account may do", "<source> [--search <text>] [--page <n>] [--size <n>] [--refresh] [--json]", run_access,
        [("data access main", "The account the source main connects as and what it may do")],
        documentation="A summary (read, write, ddl, admin) and the privileges per object. The grants and roles are included only for a caller with the data:manage permission. "
                      "The answer is cached for 60 seconds; --refresh reads the account again.",
        parameters=[_param("search", "Only objects whose name contains this text", aliases=["q"]), _PAGE, _SIZE, _param("refresh", "Read the account again instead of the cached answer", "boolean")],
    )

    # ── Saved queries ───────────────────────────────────────────────

    def saved_write(q: dict[str, Any], out: CliOutput) -> None:
        out.key_value({
            "Id": safe_cell(str(q.get("id"))), "Name": safe_cell(str(q.get("name"))),
            "Source": safe_cell(str(q.get("source") or f"any ({q.get('language')})")), "Shared": {"value": q.get("shared") is True, "type": "bool"},
            "Owner": safe_cell(str(q.get("ownerName") or "")), "Version": {"value": q.get("version"), "type": "number"},
            **({"Description": safe_cell(str(q["description"]))} if q.get("description") else {}),
            "Updated": {"value": q.get("updatedAt"), "type": "datetime"},
        })
        out.code(safe_text(str(q.get("query"))), language=str(q.get("language") or "sql"), title="Query")
        if q.get("parameters"):
            out.json(wire_json(q["parameters"]))

    saved_flags = [_param("source", "The source the query runs on"), _param("language", "The language (sql, json, redis, elasticsearch), for a query not tied to a source"),
                   _param("description", "What the query is for"), _param("shared", "Share with everyone who may use the source (needs data:manage)", "boolean"), _PARAM]
    saved_create_flags = [*saved_flags, _QUERY]

    async def run_saved_list(env: Env) -> int:
        args = {"scope": _text(env.command, "scope"), "source": _text(env.command, "source"), "q": _text(env.command, "search", "q"),
                "page": _whole(env.command, "page"), "size": _whole(env.command, "size")}

        def render(data: dict[str, Any]) -> None:
            items = data.get("items") or []
            write_table(
                env.out, ["Id", "Name", "Source", "Shared", "Owner", "Updated", "Version"],
                [[q.get("id"), q.get("name"), q.get("source") or f"any ({q.get('language')})", q.get("shared") is True, q.get("ownerName"), q.get("updatedAt"), q.get("version")] for q in items],
                ["code", "text", "text", "bool", "text", "datetime", "number"],
            )
            total = data.get("total")
            env.out.info(f"{len(items)} of {total} saved quer{'y' if total == 1 else 'ies'}")

        return _finish(env, await env.facade.saved_list(args, env.call), render)

    saved_list = make(
        "saved list", "list", "List the saved queries you may see", "[--scope mine|shared|all] [--source <name>] [--search <text>] [--page <n>] [--size <n>] [--json]", run_saved_list,
        [("data saved list --scope mine", "Your own saved queries")],
        parameters=[_param("scope", "mine, shared or all (default)", default="all", allowed=["mine", "shared", "all"]), _param("source", "Only queries of this source"),
                    _param("search", "Only queries whose name or text contains this", aliases=["q"]), _PAGE, _SIZE],
    )

    async def run_saved_show(env: Env) -> int:
        (query_id,) = _need(env, "id")
        return _finish(env, await env.facade.saved_get({"id": query_id}, env.call), lambda data: saved_write(data, env.out))

    saved_show = make("saved show", "show", "Show one saved query: its text, source, default parameters, owner and version", "<id> [--json]", run_saved_show,
                      [("data saved show 3f2a", "One saved query")], aliases=["get"])

    async def run_saved_create(env: Env) -> int:
        (name,) = _need(env, "name")
        parameters = parse_parameters(env.command).get("parameters")
        language, description = _text(env.command, "language"), _text(env.command, "description")
        body: dict[str, Any] = {"name": name, "query": _query_text(env, 1), "source": _text(env.command, "source")}
        if language:
            body["language"] = language
        if description is not None:
            body["description"] = description
        if parameters:
            body["parameters"] = parameters
        if _flag(env.command, "shared") is not None:
            body["shared"] = _bool(env.command, "shared")

        def render(data: dict[str, Any]) -> None:
            env.out.success("Saved.")
            saved_write(data, env.out)

        return _finish(env, await env.facade.saved_create(body, env.call), render)

    saved_create = make(
        "saved create", "create", "Save a query under a name (private to you unless --shared, which needs data:manage)",
        "<name> <text...> [--source <name>] [--language <l>] [--description <t>] [--shared] [--param name=value ...] [--json]", run_saved_create,
        [('data saved create "Active users" "select * from users where active = 1" --source main', "A private saved query")],
        documentation="Saves a query. --param values become the default parameters of the saved query (text, or name:json=... / name:boolean=...). Give --source, or --language for a query any source of that language may run.",
        parameters=saved_create_flags,
    )

    async def run_saved_update(env: Env) -> int:
        (query_id,) = _need(env, "id")
        current = await env.facade.saved_get({"id": query_id}, env.call)
        if not current.ok:
            return _finish(env, current, lambda _data: None)
        q = current.data
        parameters = parse_parameters(env.command).get("parameters")
        source = _text(env.command, "source")
        expected = _whole(env.command, "expected-version", "expectedVersion", "version")
        name, description = _text(env.command, "name"), _text(env.command, "description")
        language, query = _text(env.command, "language"), _text(env.command, "query")
        body = {
            "id": query_id,
            "version": expected if expected is not None else q.get("version"),
            "name": name if name is not None else q.get("name"),
            "description": description if description is not None else q.get("description"),
            "source": None if _bool(env.command, "clear-source") else (source if source is not None else q.get("source")),
            "language": language if language is not None else q.get("language"),
            "query": query if query is not None else q.get("query"),
            "parameters": parameters if parameters is not None else q.get("parameters"),
            "shared": _bool(env.command, "shared") if _flag(env.command, "shared") is not None else q.get("shared"),
        }

        def render(data: dict[str, Any]) -> None:
            env.out.success("Updated.")
            saved_write(data, env.out)

        return _finish(env, await env.facade.saved_update(body, env.call), render)

    saved_update = make(
        "saved update", "update", "Change a saved query (the fields you give replace the saved ones; a shared query needs data:manage)",
        "<id> [--name <n>] [--query <text>] [--source <name>] [--clear-source] [--language <l>] [--description <t>] [--shared|--shared false] [--param name=value ...] [--expected-version <n>] [--json]", run_saved_update,
        [('data saved update 3f2a --query "select 1" --expected-version 4', "Changes the text; fails with version_conflict when the query is at another version")],
        documentation="Reads the saved query, replaces the fields you give and saves it with the version you read (--expected-version, default the one just read; --version is accepted as an alias, "
                      "but clients keep a global --version flag, so prefer --expected-version). "
                      "When someone changed it meanwhile the answer is a version_conflict error that holds the current query.",
        parameters=[_param("name", "The new name"), _param("query", "The new query text"), _param("clear-source", "Make the query not tied to a source (then it needs a language)", "boolean"),
                    _param("expected-version", "The version you read (default: the current one); a different current version fails with version_conflict", "number", ["version"]), *saved_flags],
    )

    async def run_saved_delete(env: Env) -> int:
        (query_id,) = _need(env, "id")
        return _finish(env, await env.facade.saved_delete({"id": query_id}, env.call), lambda data: env.out.success(f"Deleted saved query {safe_cell(str(data['id']))}."))

    saved_delete = make("saved delete", "delete", "Delete a saved query for good (a shared query needs data:manage)", "<id> [--json]", run_saved_delete,
                        [("data saved delete 3f2a", "Deletes the saved query")])

    async def run_saved_run(env: Env) -> int:
        name = _text(env.command, "name")
        query_id = env.positionals[0] if env.positionals else None
        if (name is None) == (query_id is None):
            raise UsageError("Give either the <id> or --name of the saved query.")
        source = _text(env.command, "source")
        args = {**({"name": name} if name is not None else {"id": query_id}), **({"source": source} if source else {}), **_run_arguments(env)}
        return _finish(env, await env.facade.saved_run(args, env.call), lambda data: write_result(env.out, data))

    saved_run = make(
        "saved run", "run", "Run a saved query by its id or --name, with values for its parameters",
        "(<id> | --name <name>) [--source <name>] [--param name[:type]=value ...] [--max-rows <n>] [--statement <n|all>] [--request-id <id>] [--confirm <token>] [--json]", run_saved_run,
        [("data saved run 3f2a --param since:datetime=2026-01-01", "Runs the saved query with a typed parameter"), ('data saved run --name "Active users"', "By name")],
        documentation="Runs like data query (the same confirmation rule: a statement that changes data answers a token and exit code 2, then --confirm <token>). "
                      "--param values replace the defaults saved with the query.",
        parameters=[_param("name", "The saved query's name, when you do not have its id"), _param("source", "The source to run on, for a query not tied to one"), _PARAM, _MAX_ROWS, _STATEMENT, _REQUEST_ID, _CONFIRM],
    )

    class Saved(CliCommandProcessor):
        command = "saved"
        description = "Saved queries: list, show, create, update, delete, run"
        module: Any = "data"
        aliases: Any = None
        documentation: Any = None
        icon: Any = None
        parameters: Any = None
        required_permissions: Any = None
        value_required: Any = None
        processors: Any = [saved_list, saved_show, saved_create, saved_update, saved_delete, saved_run]
        examples: Any = [CliCommandExample("data saved list", "The saved queries you may see")]

        async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
            refused = _refuse_unknown(command, out, "data saved <sub-command>")
            if refused is not None:
                return refused
            out.info("Saved queries: data saved list | show <id> | create <name> <text...> | update <id> | delete <id> | run <id>")
            return EXIT_OK

    return [sources, schema, objects, describe, count, browse, query, explain, cancel, exporter, relations, access, Saved()]


class DataCommandProcessor(CliCommandProcessor):
    """The ``data`` command (the sub-commands call the facade the server shares as ``data-explorer.facade``)."""

    command = "data"
    description = "Work with the server's data sources: sources, schema, objects, query, browse, export, saved queries"
    documentation: Any = (
        "The data explorer from the server's command line: what scripts and agents that run server commands use (the browser-side data-explorer plugin runs in the browser and talks to "
        "the HTTP API). Every sub-command runs as you, with the permissions, row cap, allowed objects, masking and read-only rules of the REST API. Add --json for exactly the REST JSON. "
        "Exit codes: 0 done, 1 failed or refused, 2 a write needs confirmation (re-run with --confirm <token>) or the command line is wrong.\n\n"
        "Sub-commands: sources (and sources list|types|add|set|rm for those who hold data:admin), schema, objects, describe, count, browse, query, explain, cancel, export, relations, access, saved list|show|create|update|delete|run."
    )
    module: Any = "data"
    icon: Any = "\U0001f50d"
    aliases: Any = None
    parameters: Any = None
    value_required: Any = None
    required_permissions: Any = [QUERY_PERMISSION]
    examples: Any = [
        CliCommandExample("data sources", "The sources you may use"),
        CliCommandExample('data query main "select count(*) as n from users" --json', "Run a query, print the REST JSON"),
    ]
    processors: Any = None
    #: The MCP endpoint offers these operations as the ``data_*`` tools, not once more as command tools (``data_saved_show``).
    expose_to_mcp = False

    def __init__(self, facade: Callable[[], Optional[DataExplorerFacade]], source_manager: Callable[[], Optional[DataExplorerSourceManager]] = lambda: None) -> None:
        self.processors = _leaves(facade, source_manager)

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        refused = _refuse_unknown(command, out, "data <sub-command>")
        if refused is not None:
            return refused
        out.info("Usage: data <sub-command>. Sub-commands: " + ", ".join(p.command for p in self.processors) + ". Run `help data` for the details.")
        return EXIT_OK
