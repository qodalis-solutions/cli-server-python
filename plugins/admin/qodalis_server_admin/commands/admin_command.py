"""``admin``: server administration from the terminal (status, command modules, WebSocket clients, logs, Console
plugins)."""

from __future__ import annotations

import asyncio
import json
import math
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Optional

from qodalis_server_abstractions import (
    CliCommandExample,
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliModule,
    CliOutput,
    CliProcessCommand,
    ICliCommandProcessor,
    col,
    get_positionals,
)
from qodalis_server_abstractions.logs import QD_LOG_MAX_LIMIT, QdLogQueryOptions, normalize_log_level

from ..controllers.status_controller import DEFAULT_HISTORY_MINUTES, MAX_HISTORY_MINUTES
from .admin_console_command import AdminConsoleProcessor
from .admin_error_pages_command import ErrorPagesCommandDeps, error_page_processors
from .admin_output import JSON_PARAM, confirmed, yes_param
from .admin_plugin_show_command import MODULE_TONES, AdminPluginShowDeps, AdminPluginsShowProcessor
from .admin_restart_command import AdminRestartProcessor
from .admin_updates_command import AdminUpdatesProcessor
from ..services.console_marketplace import ConsoleMarketplace
from ..services.log_ring_buffer import LOG_LEVELS, LogRingBuffer
from ..services.module_registry import ModuleRegistry
from ..services.status_history import StatusHistory, summarize_status_history
from ..services.time_range import RangeError, parse_since

#: The permission the ``admin`` command needs (the Console's).
ADMIN_ACCESS_PERMISSION = "admin:access"
#: The permission ``admin logs`` needs besides ``admin:access`` (as the log socket and event audience do).
LOGS_READ_PERMISSION = "logs:read"
#: The module of the ``admin`` command (``admin plugins disable`` refuses it: that would disable this command).
ADMIN_MODULE_NAME = "admin"

_JSON = CliCommandParameterDescriptor("json", "Print the result as JSON", False, "boolean")
MAX_LOG_LINES = 1000


@dataclass
class AdminCommandDeps:
    """What the ``admin`` command reads: the same services the admin routes use."""

    status: Callable[[], dict[str, Any]]
    status_history: StatusHistory
    module_registry: ModuleRegistry
    log_buffer: LogRingBuffer
    event_socket_manager: Any
    installed_plugins: Callable[[], list[Any]]
    #: Console plugins from the marketplace (``admin console``); ``None`` when the marketplace is off.
    marketplace: Optional[ConsoleMarketplace] = None
    #: The server's restart service (``admin restart``); ``None`` on a server without one.
    restart: Any = None
    #: Server plugins from the marketplace (``admin plugins search|installed|install|update|remove``).
    server_marketplace: Any = None
    #: The plugins' dependency graph (``admin plugins deps``); ``None``: the command is not offered.
    dependency_graph: Optional[Callable[[], dict[str, Any]]] = None
    #: What this start loaded through the plugin entries (``admin plugins show``).
    plugin_states: Optional[Callable[[], list[Any]]] = None
    #: The update checker (``admin updates``); ``None``: the command is not offered.
    updates: Any = None
    #: The log store a plugin published (``logs.store``), looked up at each run: ``admin logs`` reads its history from it, else from the buffer.
    log_store: Optional[Callable[[], Any]] = None
    #: The settings of the pages the server answers itself and of maintenance (``admin maintenance``, ``admin error-pages``); ``None``: not offered.
    error_pages: Optional[ErrorPagesCommandDeps] = None


def _json(value: Any) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False, default=str)


def _flag(command: CliProcessCommand, name: str) -> bool:
    value = (command.args or {}).get(name)
    return value is True or (isinstance(value, str) and value.lower() in ("true", "1", ""))


def _num(n: Any) -> str:
    """A number as JavaScript prints it (``110``, ``3.5``)."""
    if isinstance(n, float) and n.is_integer():
        return str(int(n))
    return str(n)


def short_time(iso: str) -> str:
    """``2026-11-25T10:04:05.123Z`` -> ``2026-11-25 10:04:05``."""
    return re.sub(r"(\.\d+)?(Z|[+-]00:00)$", "", iso.replace("T", " ", 1))


def format_duration(seconds: float) -> str:
    """7384 -> ``2 h 3 min``; under a minute ``42 s``; from a day ``3 d 4 h``."""
    s = max(0, int(math.floor(seconds)))
    if s < 60:
        return f"{s} s"
    d, h, m = s // 86_400, (s % 86_400) // 3600, (s % 3600) // 60
    if d > 0:
        return f"{d} d {h} h"
    return f"{h} h {m} min" if h > 0 else f"{m} min"


def format_table(headers: list[str], rows: list[list[str]]) -> str:
    """Aligned columns: every column but the last padded to its widest cell."""
    widths = [max(len(h), *(len(r[i]) if i < len(r) else 0 for r in rows)) for i, h in enumerate(headers)]

    def line(cells: list[str]) -> str:
        return "  ".join(c if i == len(cells) - 1 else c.ljust(widths[i]) for i, c in enumerate(cells)).rstrip()

    return "\n".join([line(headers), *(line(r) for r in rows)])


def _int_arg(command: CliProcessCommand, names: list[str], fallback: int, maximum: int, label: str) -> int | str:
    """A whole number flag from 1 to ``maximum``: ``fallback`` when absent, an error text when invalid."""
    args = command.args or {}
    raw = next((args[n] for n in names if args.get(n) is not None), None)
    if raw is None:
        return fallback
    try:
        n = float(raw) if raw is not True else math.nan
    except (TypeError, ValueError):
        n = math.nan
    if not n.is_integer() or n < 1 or n > maximum:
        return f"Error: {label} must be a whole number from 1 to {maximum}"
    return int(n)


def _pct(n: Any) -> str:
    return f"{_num(n)}%"


def _mb(n: Any) -> str:
    return f"{_num(n)} MB"


def _round_half_up(n: float) -> int:
    """Rounds as JavaScript's ``Math.round`` (0.5 up), so the servers print the same."""
    return int(math.floor(n + 0.5))


def format_memory_size(megabytes: float) -> str:
    """512 -> ``512 MB``; from 1024 MB in GB with one decimal: 16384 -> ``16 GB``, 10035 -> ``9.8 GB``."""
    if megabytes < 1024:
        return f"{_round_half_up(megabytes)} MB"
    return f"{_num(_round_half_up(megabytes / 1024 * 10) / 10)} GB"


def format_memory_line(status: dict[str, Any]) -> str:
    """The Memory line of ``admin status``: the process, then the machine's (or
    the container's) use of the RAM the server can use:
    ``146 MB (process) · machine 9.8 GB of 16 GB used (61%)``,
    ``... · container 300 MB of 512 MB used (59%)``. Only the process memory
    when the total is unknown; the total alone when the use is."""
    process = _mb(status["memoryUsageMb"])
    total = status.get("systemMemoryTotalMb")
    if not isinstance(total, (int, float)) or total <= 0:
        return process
    limited = bool(status.get("memoryLimited"))
    scope = "container" if limited else "machine"
    used = status.get("systemMemoryUsedMb")
    if not isinstance(used, (int, float)):
        system = f"{scope}{' limit' if limited else ''} {format_memory_size(total)}"
    else:
        percent = _round_half_up(used / total * 100)
        system = f"{scope} {format_memory_size(used)} of {format_memory_size(total)} used ({percent}%)"
    return f"{process} (process) · {system}"


class AdminStatusProcessor(CliCommandProcessor):
    command = "status"
    read_only = True
    description = (
        "Shows the server status: version, uptime, platform, memory, CPU, connections; "
        "--history summarizes the recent samples"
    )
    parameters = [
        CliCommandParameterDescriptor(
            "history", "Summarize the samples of the last minutes instead (count, min/avg/max memory and CPU)",
            False, "boolean",
        ),
        CliCommandParameterDescriptor(
            "minutes",
            f"With --history: how many minutes back (1-{MAX_HISTORY_MINUTES}, default {DEFAULT_HISTORY_MINUTES})",
            False, "number",
        ),
        _JSON,
    ]
    examples = [
        CliCommandExample("admin status", "The status now"),
        CliCommandExample("admin status --history --minutes 15", "Memory and CPU over the last 15 minutes"),
    ]

    def __init__(self, deps: AdminCommandDeps) -> None:
        self._deps = deps

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Output v2: one typed key-value (uptime as a duration, start as a datetime, commands and jobs as
        numbers, features as tags) and the actions History and Logs; ``--history`` a typed key-value of the
        samples."""
        if _flag(command, "history"):
            return self._history(command, out)
        if (command.args or {}).get("minutes") is not None:
            out.error("Error: --minutes goes with --history")
            return 1
        status = self._deps.status()
        plugins = self._deps.installed_plugins()
        server = plugins[0] if plugins else None
        if _flag(command, "json"):
            info = {"id": server.id, "version": server.version or None} if server is not None else None
            out.text(_json({"server": info, **status}))
            return 0
        cpu = status.get("cpuUsagePercent")
        out.key_value([
            {"key": "Server",
             "value": f"{server.id}{' ' + server.version if server.version else ''}" if server is not None else "unknown"},
            {"key": "Platform", "value": f"{status['platform']} {status['platformVersion']} ({status['os']})"},
            {"key": "Uptime", "value": max(0, int(math.floor(status["uptimeSeconds"]))) * 1000, "type": "duration"},
            {"key": "Started", "value": status["startedAt"], "type": "datetime"},
            *_app_entries(status.get("app")),
            {"key": "Memory", "value": format_memory_line(status)},
            {"key": "CPU", "value": "n/a" if cpu is None else _pct(cpu)},
            {"key": "Connections",
             "value": f"{status['activeWsConnections']} WebSocket, {status['activeShellSessions']} shell"},
            {"key": "Commands", "value": status["registeredCommands"], "type": "number"},
            {"key": "Jobs", "value": status["registeredJobs"], "type": "number"},
            {"key": "Features", "value": list(status.get("enabledFeatures") or []), "type": "tags"},
        ])
        out.actions([
            {"label": "History", "command": "admin status --history"},
            {"label": "Logs", "command": "admin logs"},
        ])
        return 0

    def _history(self, command: CliProcessCommand, out: CliOutput) -> int:
        minutes = _int_arg(command, ["minutes"], DEFAULT_HISTORY_MINUTES, MAX_HISTORY_MINUTES, "--minutes")
        if isinstance(minutes, str):
            out.error(minutes)
            return 1
        history = self._deps.status_history
        summary = summarize_status_history(history.history(minutes))
        if _flag(command, "json"):
            out.text(_json({"minutes": minutes, "intervalSeconds": history.interval, **summary}))
            return 0
        if summary["count"] == 0:
            out.info(f"No status samples in the last {minutes} min.")
            return 0

        def r(x: dict[str, Any], unit: Callable[[Any], str]) -> str:
            return f"min {unit(x['min'])}  avg {unit(x['avg'])}  max {unit(x['max'])}"

        cpu = summary.get("cpuPercent")
        out.heading(f"Last {minutes} min", level=2, icon="clock")
        out.key_value([
            {"key": "Samples", "value": summary["count"], "type": "number"},
            {"key": "Interval", "value": history.interval * 1000, "type": "duration"},
            {"key": "From", "value": summary["from"], "type": "datetime"},
            {"key": "To", "value": summary["to"], "type": "datetime"},
            {"key": "Memory", "value": r(summary["memoryMb"], _mb)},
            {"key": "CPU", "value": r(cpu, _pct) if cpu else "n/a"},
            {"key": "Peak", "value": f"{summary['maxWsConnections']} WebSocket, {summary['maxShellSessions']} shell"},
        ])
        return 0


class AdminPluginsListProcessor(CliCommandProcessor):
    command = "list"
    read_only = True
    aliases = ["ls"]
    description = "Lists the command modules: id, name, version, enabled or disabled, commands"
    parameters = [_JSON]

    def __init__(self, registry: ModuleRegistry) -> None:
        self._registry = registry

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> None:
        """Output v2: a table ID, Name, Version, Status (enabled/disabled), Commands (number); each row opens
        ``admin plugins show <id>``."""
        modules = self._registry.list()
        if _flag(command, "json"):
            return out.text(_json(modules))
        if not modules:
            return out.info("No command modules registered.")
        out.table(
            [[m["id"], m["name"], m.get("version") or "-", "enabled" if m["enabled"] else "disabled", m["processorCount"]]
             for m in modules],
            [col.text("ID"), col.text("Name"), col.text("Version"), col.status("Status", MODULE_TONES),
             col.number("Commands")],
            row_command=[f"admin plugins show {m['id']}" for m in modules],
        )


class AdminPluginsSwitchProcessor(CliCommandProcessor):
    command = ""
    description = ""
    examples: list[CliCommandExample] = []
    accepts_value = True
    value_required = True

    def __init__(self, registry: ModuleRegistry, enable: bool) -> None:
        self._registry = registry
        self._enable = enable
        self.command = "enable" if enable else "disable"
        self.description = (
            "Enables a command module (its commands run again)" if enable
            else "Disables a command module after a confirm (--yes skips it): its commands are refused until it is enabled"
        )
        self._parameters = [JSON_PARAM] if enable else [yes_param("Disable"), JSON_PARAM]
        self.examples = [CliCommandExample(
            f"admin plugins {self.command} weather", f"{'Enable' if enable else 'Disable'} the weather module",
        )]

    @property
    def parameters(self) -> list[CliCommandParameterDescriptor]:  # type: ignore[override]
        return self._parameters

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Output v2: success ``Enabled|Disabled <id> (<n> command(s)).``, or info ``<id> is already
        enabled|disabled.``; disable asks ``Disable <id>? Its <n> command(s) is|are refused until it is enabled
        again.`` (flag ``yes``, also ``-y``). ``--json``: the module after the change with ``changed``."""
        words = get_positionals(command)
        if len(words) != 1:
            out.error(f"Error: name one module: admin plugins {self.command} <id> (admin plugins lists them)")
            return 1
        module_id = words[0]
        try:
            target = self._registry.get(module_id)
        except KeyError:
            out.error(f"Error: unknown module: {module_id} (admin plugins lists them)")
            return 1
        if not self._enable and target["id"] == ADMIN_MODULE_NAME:
            out.error("Error: the admin module cannot be disabled from the terminal: it would disable this command")
            return 1
        n = target["processorCount"]
        commands = f"{n} command{'' if n == 1 else 's'}"
        if not self._enable and target["enabled"] and not await confirmed(
            out, command,
            f"Disable {target['id']}? Its {commands} {'is' if n == 1 else 'are'} refused until it is enabled again.",
        ):
            out.info("Not disabled.")
            return 0
        result = self._registry.set_enabled(module_id, self._enable)
        assert result is not None
        module, changed = result
        if (command.args or {}).get("json"):
            out.text(_json({**module, "changed": changed}))
            return 0
        if not changed:
            out.info(f"{module['id']} is already {'enabled' if self._enable else 'disabled'}.")
        else:
            out.success(f"{'Enabled' if self._enable else 'Disabled'} {module['id']} ({commands}).")
        return 0


class AdminPluginsProcessor(CliCommandProcessor):
    command = "plugins"
    aliases = ["modules"]
    description = "Plugins and command modules: list them, show one, enable or disable one; plugin dependencies (deps); server plugins from the plugin store: search, info, installed, install, update, remove"
    parameters = [_JSON]

    def __init__(self, deps: "AdminCommandDeps") -> None:
        registry = deps.module_registry
        self._list = AdminPluginsListProcessor(registry)
        self._processors: list[ICliCommandProcessor] = [
            self._list,
            AdminPluginsShowProcessor(AdminPluginShowDeps(
                registry=registry,
                states=deps.plugin_states or (lambda: []),
                dependency_graph=deps.dependency_graph,
                server_marketplace=deps.server_marketplace,
                can_restart=deps.restart is not None,
            )),
            AdminPluginsSwitchProcessor(registry, True),
            AdminPluginsSwitchProcessor(registry, False),
        ]
        if deps.dependency_graph is not None:
            from .admin_plugin_deps_command import AdminPluginsDepsProcessor

            self._processors.append(AdminPluginsDepsProcessor(deps.dependency_graph))
        if deps.server_marketplace is not None:
            from .admin_server_plugins_command import server_plugin_processors

            self._processors.extend(server_plugin_processors(deps.server_marketplace, deps.restart is not None))

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return self._processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> None:
        return await self._list.handle_output(command, out)


class AdminClientsProcessor(CliCommandProcessor):
    command = "clients"
    read_only = True
    description = "Lists the connected WebSocket clients: id, type, connected since, address"
    parameters = [_JSON]

    def __init__(self, event_socket_manager: Any) -> None:
        self._manager = event_socket_manager

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> None:
        """Output v2: an info line ``<n> client(s)``, a table ID, Type, Connected (datetime), Address."""
        clients = list(self._manager.get_clients())
        if _flag(command, "json"):
            return out.text(_json(clients))
        if not clients:
            return out.info("No WebSocket clients connected.")
        out.info(f"{len(clients)} client(s)")
        out.table(
            [[str(c.get("id", "")), str(c.get("type", "")), c.get("connectedAt") or None, c.get("remoteAddress") or "-"]
             for c in clients],
            [col.text("ID"), col.text("Type"), col.datetime("Connected"), col.text("Address")],
        )


def format_log_line(entry: dict[str, Any]) -> str:
    """One entry as a line of ``admin logs``: time, level, [source], message."""
    source = entry.get("source") or ""
    return f"{short_time(entry['timestamp'])} {entry['level'].ljust(5)} {f'[{source}] ' if source else ''}{entry['message']}"


#: Tones of the log levels.
LOG_LEVEL_TONES = {"DEBUG": "muted", "INFO": "info", "WARN": "warning", "ERROR": "error"}


async def _newest_from_store(
    store: Any, level: Optional[str], search: Optional[str], service: Optional[str], since: Optional[datetime], limit: int,
) -> tuple[list[dict[str, Any]], Optional[int], bool]:
    """The newest ``limit`` entries of a log store, oldest first, read in pages of at most 500 (the store answers newest first)."""
    levels = [name for name in (normalize_log_level(part) for part in (level or "").split(",")) if name]
    entries: list[dict[str, Any]] = []
    total: Optional[int] = None
    has_more = False
    while len(entries) < limit:
        page = await store.query(QdLogQueryOptions(
            levels=levels, search=search, service=service, since=since, limit=min(QD_LOG_MAX_LIMIT, limit - len(entries)), offset=len(entries),
        ))
        total, has_more = page.total, page.has_more
        entries.extend(entry.to_dict() for entry in page.entries)
        if not page.entries or not page.has_more:
            break
    entries.reverse()
    return entries, total, has_more


class AdminLogsProcessor(CliCommandProcessor):
    command = "logs"
    read_only = True
    description = "Shows the latest server log entries (oldest first), filtered by level, text, source and time"
    required_permissions = [LOGS_READ_PERMISSION]
    parameters = [
        CliCommandParameterDescriptor("level", "Only these levels, comma-separated: debug, info, warn, error", False, "string"),
        CliCommandParameterDescriptor(
            "search", "Only entries with this text in the message or the source (case-insensitive)", False, "string",
        ),
        CliCommandParameterDescriptor("service", "Only entries of this source", False, "string"),
        CliCommandParameterDescriptor(
            "since", "Only entries since a duration ago (30s, 5m, 1h, 7d) or an ISO 8601 date", False, "string",
        ),
        CliCommandParameterDescriptor(
            "limit", f"How many entries (1-{MAX_LOG_LINES}, default 50)", False, "number", aliases=["n"], default_value=50,
        ),
        _JSON,
    ]
    examples = [
        CliCommandExample("admin logs", "The last 50 entries"),
        CliCommandExample("admin logs --level warn,error --since 1h", "Warnings and errors of the last hour"),
        CliCommandExample("admin logs --search timeout -n 200", "The last 200 entries mentioning timeout"),
    ]

    def __init__(self, log_buffer: LogRingBuffer, log_store: Optional[Callable[[], Any]] = None) -> None:
        self._buffer = log_buffer
        self._store = log_store or (lambda: None)

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Output v2: ``Last <n> of <total> entries`` (info) when there are more, then a table Time (datetime), Level
        (status), Source, Message, oldest first. Exit 1 for a bad argument."""
        limit = _int_arg(command, ["limit", "n"], 50, MAX_LOG_LINES, "--limit")
        if isinstance(limit, str):
            out.error(limit)
            return 1
        args = command.args or {}
        values: dict[str, Optional[str]] = {}
        for name in ("level", "search", "service", "since"):
            v = args.get(name)
            if v is None:
                values[name] = None
                continue
            if v is True or str(v).strip() == "":
                out.error(f"Error: --{name} needs a value")
                return 1
            values[name] = str(v).strip()
        level = values["level"]
        if level is not None:
            bad = [
                part for part in (p.strip().upper() for p in level.split(","))
                if part and ("WARN" if part == "WARNING" else part) not in LOG_LEVELS
            ]
            if bad:
                out.error(f"Error: unknown level {', '.join(b.lower() for b in bad)} (debug, info, warn, error)")
                return 1
            level = re.sub(r"\bwarning\b", "warn", level, flags=re.IGNORECASE)
        since: Optional[datetime] = None
        if values["since"] is not None:
            try:
                since = parse_since(values["since"], "--since")
            except RangeError as exc:
                out.error(f"Error: {exc}")
                return 1
        store = self._store()
        has_more = False
        if store is not None:
            # The newest ``limit`` entries from the log store (it answers newest first), oldest first like tail
            try:
                page, total, has_more = await _newest_from_store(store, level, values["search"], values["service"], since, limit)
            except Exception as exc:  # noqa: BLE001 - a store that cannot be reached is an error of the command
                out.error(f"The log store ({store.name}) is unavailable: {str(exc) or type(exc).__name__}")
                return 1
        else:
            entries, _ = self._buffer.query(level=level, search=values["search"], since=since, limit=10**9)
            service = values["service"]
            if service is not None:
                # The entries of this source (the logger name)
                entries = [e for e in entries if (e.get("source") or "").lower() == service.lower()]
            total = len(entries)
            # The newest ``limit`` entries, oldest first (like tail)
            page = entries[max(0, total - limit):]
        if _flag(command, "json"):
            out.text(_json({"entries": page, "total": total}))
            return 0
        if not page:
            out.info("No log entries match.")
            return 0
        if total is not None and total > len(page):
            out.info(f"Last {len(page)} of {total} entries")
        elif total is None and has_more:
            out.info(f"Last {len(page)} entries")
        out.table(
            [[e["timestamp"], e["level"], e.get("source") or "-", e["message"]] for e in page],
            [col.datetime("Time"), col.status("Level", LOG_LEVEL_TONES), col.text("Source"), col.text("Message")],
        )
        return 0


def _app_entries(app: Any) -> list[dict[str, Any]]:
    """The host application's lines of ``admin status`` (``app`` of ``GET /status``): name, version, built."""
    if not isinstance(app, dict):
        return []
    entries: list[dict[str, Any]] = []
    label = " ".join(str(app[k]) for k in ("name", "version") if app.get(k))
    if label:
        entries.append({"key": "App", "value": label})
    if app.get("builtAt"):
        entries.append({"key": "Built", "value": app["builtAt"], "type": "datetime"})
    return entries


class CliAdminCommandProcessor(CliCommandProcessor):
    """``admin``: ``status [--history]``, ``plugins [list|show|enable|disable <id>|deps|search|info|installed|install|
    update|remove]``, ``clients``, ``logs [...]``, ``restart [status]``, ``updates [check]``, ``console [list|search|
    info|config|install|update|remove]``.  Needs
    ``admin:access`` on a protected server; ``logs`` also ``logs:read``, ``console install|update|remove`` also
    ``console:install``.  Server settings are the core ``config`` command."""

    command = "admin"
    description = "Server administration: status, plugins and command modules, WebSocket clients, logs, restart, updates, Console plugins"
    module = ADMIN_MODULE_NAME
    icon = "🛠️"
    required_permissions = [ADMIN_ACCESS_PERMISSION]

    def __init__(self, deps: AdminCommandDeps) -> None:
        self._status = AdminStatusProcessor(deps)
        self._processors: list[ICliCommandProcessor] = [
            self._status,
            AdminPluginsProcessor(deps),
            AdminClientsProcessor(deps.event_socket_manager),
            AdminLogsProcessor(deps.log_buffer, deps.log_store),
        ]
        if deps.marketplace is not None:
            self._processors.append(AdminConsoleProcessor(deps.marketplace))
        if deps.restart is not None:
            self._processors.append(AdminRestartProcessor(deps.restart))
        if deps.updates is not None:
            self._processors.append(AdminUpdatesProcessor(deps.updates))
        if deps.error_pages is not None:
            self._processors.extend(error_page_processors(deps.error_pages))

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return self._processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """``admin`` alone: the status."""
        return await self._status.handle_output(command, out)


class AdminModule(CliModule):
    """The ``admin`` terminal command, registered by ``mount_plugin``."""

    name = ADMIN_MODULE_NAME
    description = "Server administration from the terminal: status, command modules, WebSocket clients, logs, Console plugins"
    icon = "🛠️"

    def __init__(self, processor: CliAdminCommandProcessor, version: str) -> None:
        self._processor = processor
        self._version = version

    @property
    def version(self) -> str:  # type: ignore[override]
        return self._version

    @property
    def processors(self) -> list[ICliCommandProcessor]:  # type: ignore[override]
        return [self._processor]
