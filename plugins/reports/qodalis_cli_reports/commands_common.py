"""Shared pieces of the ``reports`` commands: the caller, argument reading, prompts that every flag can answer, and output of runs."""

from __future__ import annotations

import json
from typing import Any, List, Optional, Sequence

from qodalis_cli_server_abstractions import (
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliOutput,
    CliProcessCommand,
    col,
    get_positionals,
)

from .controller import REPORTS_PERMISSION_ENTRIES, caller_from_auth
from .formatting import format_value
from .model import ReportError
from .records import ReportsCaller
from .service import ReportsService

TIME_ZONES = [
    "UTC", "Europe/London", "Europe/Dublin", "Europe/Lisbon", "Europe/Paris", "Europe/Berlin", "Europe/Madrid", "Europe/Rome",
    "Europe/Amsterdam", "Europe/Stockholm", "Europe/Warsaw", "Europe/Bucharest", "Europe/Chisinau", "Europe/Kyiv", "Europe/Athens",
    "Europe/Helsinki", "Europe/Istanbul", "Europe/Moscow", "Asia/Dubai", "Asia/Kolkata", "Asia/Bangkok", "Asia/Shanghai", "Asia/Singapore",
    "Asia/Tokyo", "Asia/Seoul", "Australia/Sydney", "Pacific/Auckland", "Africa/Cairo", "Africa/Johannesburg", "America/Sao_Paulo",
    "America/Argentina/Buenos_Aires", "America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles", "America/Toronto",
    "America/Mexico_City",
]
AGGREGATES = ["count", "countDistinct", "sum", "avg", "min", "max"]
BUCKETS = ["hour", "day", "week", "month", "quarter", "year"]
OPERATORS = ["=", "!=", "<", "<=", ">", ">=", "in", "notIn", "contains", "startsWith", "endsWith", "isNull", "isNotNull", "between", "inRange"]
CHART_KINDS = ["line", "area", "bar", "donut", "scatter", "combo"]
PARAMETER_TYPES = ["string", "number", "integer", "boolean", "date", "datetime", "dateRange", "enum", "multiEnum"]
CHANNELS = ["email", "sms", "push", "chat"]
CRON_PRESETS = [
    {"label": "Daily at 08:00", "value": "0 8 * * *"},
    {"label": "Weekly, Monday at 08:00", "value": "0 8 * * 1"},
    {"label": "Monthly, the 1st at 08:00", "value": "0 8 1 * *"},
]

JSON_FLAG = CliCommandParameterDescriptor("json", "Print as JSON", False, "boolean")
YES_FLAG = CliCommandParameterDescriptor("yes", "Do not ask for confirmation", False, "boolean", aliases=["y"])
PARAM_FLAG = CliCommandParameterDescriptor("param", "A report parameter: key=value (repeat the flag for more)", False, "string")
TZ_FLAG = CliCommandParameterDescriptor("tz", "IANA time zone of the run (default UTC)", False, "string")


class UsageError(Exception):
    """A missing or wrong flag, shown as the error line."""


class Cancelled(Exception):
    """A prompt was cancelled."""


def terminal_caller() -> ReportsCaller:
    """The signed-in user running the command (the executor already checked the permission), else the terminal as the system."""
    try:
        from qodalis_cli.services.cli_command_executor_service import command_auth

        ctx = command_auth.get()
    except ImportError:  # pragma: no cover - without the server package
        ctx = None
    caller = caller_from_auth(ctx)
    return caller if caller.name else caller.renamed("terminal")


def fail(out: CliOutput, error: BaseException) -> int:
    if isinstance(error, ReportError):
        out.error(f"{error.message} ({error.code})" + (f" at {error.extra['path']}" if error.extra.get("path") else ""))
    elif isinstance(error, Cancelled):
        out.warning("Cancelled.")
    else:
        out.error(str(error) if isinstance(error, UsageError) else f"Error: {error}")
    return 1


# --- arguments --------------------------------------------------------------------------------------------------------

def arg(command: CliProcessCommand, name: str) -> Optional[str]:
    v = (command.args or {}).get(name)
    if isinstance(v, list):
        v = v[-1] if v else None
    if isinstance(v, bool):
        return None
    return str(v) if v is not None and v != "" else None


def args_all(command: CliProcessCommand, name: str) -> List[str]:
    v = (command.args or {}).get(name)
    items = v if isinstance(v, list) else [v]
    return [str(i) for i in items if i is not None and i is not True and i != ""]


def flag(command: CliProcessCommand, name: str) -> bool:
    v = (command.args or {}).get(name)
    if isinstance(v, list):
        v = v[-1] if v else None
    return v is True or (isinstance(v, str) and v.lower() in ("true", "1", "yes", ""))


def has(command: CliProcessCommand, name: str) -> bool:
    return name in (command.args or {})


def csv(text: Optional[str]) -> List[str]:
    return [p.strip() for p in (text or "").split(",") if p.strip()]


def positionals(command: CliProcessCommand) -> List[str]:
    return get_positionals(command)


def run_args(command: CliProcessCommand) -> "tuple[dict, str]":
    """``--param key=value`` (repeated) and ``--tz``."""
    params: dict = {}
    for item in args_all(command, "param"):
        k, eq, v = item.partition("=")
        if not eq or not k.strip():
            raise UsageError(f'--param needs key=value, got "{item}"')
        params[k.strip()] = v
    return params, arg(command, "tz") or "UTC"


# --- prompts: a flag answers, else the prompt, else a usage error -----------------------------------------------------

async def ask_text(out: CliOutput, command: CliProcessCommand, name: str, message: str, *, required: bool = True, default: Optional[str] = None) -> Optional[str]:
    given = arg(command, name)
    if given is not None:
        return given
    if out.interactive:
        value = await out.input(message, default=default)
        if value is None:
            raise Cancelled()
        return value.strip() or default
    if default is not None:
        return default
    if required:
        raise UsageError(f"missing --{name} ({message})")
    return None


async def ask_select(out: CliOutput, command: CliProcessCommand, name: str, message: str, options: Sequence[Any], *, default: Optional[str] = None,
                     strict: bool = True, required: bool = True) -> Optional[str]:
    """``options``: values or ``{label, value}``. A flag value outside them is a usage error when ``strict``."""
    values = [o["value"] if isinstance(o, dict) else o for o in options]
    given = arg(command, name)
    if given is not None:
        if strict and values and given not in values:
            raise UsageError(f'--{name} "{given}" is not one of: {", ".join(values)}')
        return given
    if out.interactive:
        value = await out.select(message, options, default=default)
        if value is None:
            raise Cancelled()
        return value
    if default is not None:
        return default
    if required:
        raise UsageError(f"missing --{name} ({message}; one of: {', '.join(values[:12])})")
    return None


async def ask_multi(out: CliOutput, command: CliProcessCommand, name: str, message: str, options: Sequence[Any], *, default: Optional[List[str]] = None) -> List[str]:
    values = [o["value"] if isinstance(o, dict) else o for o in options]
    given = csv(arg(command, name))
    if given:
        bad = [g for g in given if values and g not in values]
        if bad:
            raise UsageError(f'--{name}: {", ".join(bad)} not one of: {", ".join(values)}')
        return given
    if out.interactive:
        picked = await out.multi_select(message, options, default=default)
        if picked is None:
            raise Cancelled()
        return picked
    if default is not None:
        return default
    raise UsageError(f"missing --{name} ({message})")


async def ask_confirm(out: CliOutput, command: CliProcessCommand, name: str, message: str, *, default: Optional[bool] = None) -> bool:
    """True when ``--<name>`` is on the line; else asks (or ``default`` without a prompt)."""
    if flag(command, name):
        return True
    if has(command, name):
        return False
    if out.interactive:
        return await out.confirm(message, default=default, flag=name)
    if default is not None:
        return default
    raise UsageError(f"missing --{name} ({message})")


async def confirm_destructive(out: CliOutput, command: CliProcessCommand, message: str) -> bool:
    if flag(command, "yes") or flag(command, "y"):
        return True
    if out.interactive:
        return await out.confirm(message, default=False, flag="yes")
    raise UsageError(f"missing --yes ({message})")


def permission_options(service: ReportsService) -> List[dict]:
    """The permission catalog: ``label`` ``name — description``, grouped by the prefix of the label, in group order."""
    source = getattr(service, "permission_catalog", None)
    entries = source() if callable(source) else None
    entries = [e if isinstance(e, dict) else {"name": getattr(e, "name", ""), "description": getattr(e, "description", ""), "group": getattr(e, "group", "")} for e in (entries or REPORTS_PERMISSION_ENTRIES)]
    entries.sort(key=lambda e: ((e.get("group") or "~"), e["name"]))
    return [{"value": e["name"], "label": f"{e.get('group') or 'Other'} · {e['name']}" + (f" — {e['description']}" if e.get("description") else "")} for e in entries]


# --- output of runs ---------------------------------------------------------------------------------------------------

def _plain(v: Any) -> str:
    if v is None:
        return ""
    return json.dumps(v) if isinstance(v, (dict, list)) else str(v)


def chart_output(out: CliOutput, title: Optional[str], data: dict) -> None:
    """Decision 22: line, area, scatter and combo as a sparkline of the first series; bar and donut as a bar chart."""
    series = data.get("series") or []
    if not series:
        return
    first = series[0]
    if data["kind"] in ("bar", "donut"):
        out.bar([{"label": str(c)[:40], "value": v if v is not None else 0} for c, v in zip(data["categories"], first["values"])], title=title)
    else:
        out.sparkline([v if v is not None else 0 for v in first["values"]], title=title or first.get("label"))


def write_run(out: CliOutput, run: dict, d: dict, max_rows: int = 50) -> None:
    out.heading(run["reportTitle"], icon="file")
    entries = {"Run": run["id"], "Started": run["startedAt"], "Status": run["status"], "Duration": f"{run['duration']} ms"}
    for p in d["parameters"]:
        v = run["params"].get(p["key"])
        entries[p.get("label") or p["key"]] = _plain(v)
    out.key_value(entries)
    for ds_id, ds in run["datasets"].items():
        if ds.get("error"):
            out.error(f"{ds_id}: {ds['error']['message']}")
    for b in d["blocks"]:
        title = b.get("title")
        if b["type"] == "stat":
            s = run["stats"].get(b["id"])
            ds = run["datasets"].get(b["dataset"]) or {"columns": []}
            col0 = next((c for c in ds["columns"] if c["key"] == b["value"]), None)
            value = format_value(s["value"], b.get("format"), col0, run["timeZone"]) if s and s.get("value") is not None else "–"
            change = ""
            if s and s.get("change") is not None:
                change = f" ({'+' if s['change'] >= 0 else ''}{round(s['change'] * 1000) / 10}% vs previous period)"
            out.key_value({b.get("label") or title or b["value"]: f"{value}{change}"})
            if s and s.get("sparkline"):
                out.sparkline(s["sparkline"])
        elif b["type"] == "table":
            ds = run["datasets"].get(b["dataset"])
            if not ds or ds.get("error"):
                continue
            if title:
                out.heading(title, level=2)
            cols = ds["columns"]
            if b.get("columns"):
                shown = [i for k in b["columns"] for i, c in enumerate(cols) if c["key"] == k]
            else:
                shown = [i for i, c in enumerate(cols) if not c.get("hidden")]
            out.table([[format_value(r[i], None, cols[i], run["timeZone"]) for i in shown] for r in ds["rows"][:max_rows]],
                      [col.text(cols[i].get("label") or cols[i]["key"]) for i in shown])
            if ds["rowCount"] > max_rows:
                out.info(f"Showing {max_rows} of {ds['rowCount']} rows; export the report for all of them.")
        elif b["type"] == "chart":
            data = run["charts"].get(b["id"])
            if data:
                chart_output(out, title, data)
        elif b["type"] == "text":
            t = run["texts"].get(b["id"])
            if t:
                out.text(t)


class ReportsProcessor(CliCommandProcessor):
    """Base of the sub-commands: the service, the error line, ``run`` returns the exit code."""

    value_required = False

    def __init__(self, service: ReportsService) -> None:
        self.service = service

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        try:
            return await self.run(command, out) or 0
        except Exception as exc:  # noqa: BLE001 - shown to the user
            return fail(out, exc)

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:  # pragma: no cover - abstract
        raise NotImplementedError


class Group(ReportsProcessor):
    """A command that only holds sub-commands."""

    def __init__(self, service: ReportsService, children: list) -> None:
        super().__init__(service)
        self._processors = children

    @property
    def processors(self) -> list:
        return self._processors

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        out.info(f"{self.command}: " + ", ".join(p.command for p in self._processors))
        return 0
