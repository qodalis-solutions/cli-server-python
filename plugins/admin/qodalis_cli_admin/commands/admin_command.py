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

from qodalis_cli_server_abstractions import (
    CliCommandExample,
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliCommandRefusal,
    CliModule,
    CliOutput,
    CliProcessCommand,
    ICliCommandProcessor,
    col,
    get_positionals,
)

from ..controllers.status_controller import DEFAULT_HISTORY_MINUTES, MAX_HISTORY_MINUTES
from .admin_restart_command import AdminRestartProcessor
from ..services.console_marketplace import (
    CONSOLE_INSTALL_PERMISSION,
    ConsoleMarketplace,
    ConsoleMarketplaceActor,
    ConsoleMarketplaceError,
)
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


#: Tones of a command module's status.
MODULE_TONES = {"enabled": "success", "disabled": "muted"}


class AdminPluginsListProcessor(CliCommandProcessor):
    command = "list"
    aliases = ["ls"]
    description = "Lists the command modules: id, name, version, enabled or disabled, commands"
    parameters = [_JSON]

    def __init__(self, registry: ModuleRegistry) -> None:
        self._registry = registry

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> None:
        """Output v2: a table ID, Name, Version, Status (enabled/disabled), Commands (number)."""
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
        )


class AdminPluginsSwitchProcessor(CliCommandProcessor):
    command = ""
    description = ""
    examples: list[CliCommandExample] = []
    value_required = True

    def __init__(self, registry: ModuleRegistry, enable: bool) -> None:
        self._registry = registry
        self._enable = enable
        self.command = "enable" if enable else "disable"
        self.description = (
            "Enables a command module (its commands run again)" if enable
            else "Disables a command module: its commands are refused until it is enabled"
        )
        self.examples = [CliCommandExample(
            f"admin plugins {self.command} weather", f"{'Enable' if enable else 'Disable'} the weather module",
        )]

    async def handle_async(self, command: CliProcessCommand, cancellation_event: asyncio.Event | None = None) -> str:
        words = get_positionals(command)
        if len(words) != 1:
            return f"Error: name one module: admin plugins {self.command} <id> (admin plugins lists them)"
        module_id = words[0]
        try:
            target = self._registry.get(module_id)
        except KeyError:
            return f"Error: unknown module: {module_id} (admin plugins lists them)"
        if not self._enable and target["id"] == ADMIN_MODULE_NAME:
            return "Error: the admin module cannot be disabled from the terminal: it would disable this command"
        result = self._registry.set_enabled(module_id, self._enable)
        assert result is not None
        module, changed = result
        state = "enabled" if self._enable else "disabled"
        if not changed:
            return f"{module['id']} is already {state}."
        n = module["processorCount"]
        return f"{'Enabled' if self._enable else 'Disabled'} {module['id']} ({n} command{'' if n == 1 else 's'})."


class AdminPluginsProcessor(CliCommandProcessor):
    command = "plugins"
    aliases = ["modules"]
    description = "Command modules: list them, enable or disable one; plugin dependencies (deps); server plugins from the plugin store: search, installed, install, update, remove"
    parameters = [_JSON]

    def __init__(self, registry: ModuleRegistry, server_marketplace: Any = None, dependency_graph: Any = None) -> None:
        self._list = AdminPluginsListProcessor(registry)
        self._processors: list[ICliCommandProcessor] = [
            self._list, AdminPluginsSwitchProcessor(registry, True), AdminPluginsSwitchProcessor(registry, False),
        ]
        if dependency_graph is not None:
            from .admin_plugin_deps_command import AdminPluginsDepsProcessor

            self._processors.append(AdminPluginsDepsProcessor(dependency_graph))
        if server_marketplace is not None:
            from .admin_server_plugins_command import server_plugin_processors

            self._processors.extend(server_plugin_processors(server_marketplace))

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return self._processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> None:
        return await self._list.handle_output(command, out)


class AdminClientsProcessor(CliCommandProcessor):
    command = "clients"
    description = "Lists the connected WebSocket clients: id, type, connected since, address"
    parameters = [_JSON]

    def __init__(self, event_socket_manager: Any) -> None:
        self._manager = event_socket_manager

    async def handle_async(self, command: CliProcessCommand, cancellation_event: asyncio.Event | None = None) -> str:
        clients = list(self._manager.get_clients())
        if _flag(command, "json"):
            return _json(clients)
        if not clients:
            return "No WebSocket clients connected."
        rows = [
            [str(c.get("id", "")), str(c.get("type", "")), short_time(str(c.get("connectedAt", ""))), c.get("remoteAddress") or "-"]
            for c in clients
        ]
        return "\n".join([f"{len(clients)} client(s)", format_table(["ID", "Type", "Connected", "Address"], rows)])


def format_log_line(entry: dict[str, Any]) -> str:
    """One entry as a line of ``admin logs``: time, level, [source], message."""
    source = entry.get("source") or ""
    return f"{short_time(entry['timestamp'])} {entry['level'].ljust(5)} {f'[{source}] ' if source else ''}{entry['message']}"


class AdminLogsProcessor(CliCommandProcessor):
    command = "logs"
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

    def __init__(self, log_buffer: LogRingBuffer) -> None:
        self._buffer = log_buffer

    async def handle_async(self, command: CliProcessCommand, cancellation_event: asyncio.Event | None = None) -> str:
        limit = _int_arg(command, ["limit", "n"], 50, MAX_LOG_LINES, "--limit")
        if isinstance(limit, str):
            return limit
        args = command.args or {}
        values: dict[str, Optional[str]] = {}
        for name in ("level", "search", "service", "since"):
            v = args.get(name)
            if v is None:
                values[name] = None
                continue
            if v is True or str(v).strip() == "":
                return f"Error: --{name} needs a value"
            values[name] = str(v).strip()
        level = values["level"]
        if level is not None:
            bad = [
                part for part in (p.strip().upper() for p in level.split(","))
                if part and ("WARN" if part == "WARNING" else part) not in LOG_LEVELS
            ]
            if bad:
                return f"Error: unknown level {', '.join(b.lower() for b in bad)} (debug, info, warn, error)"
            level = re.sub(r"\bwarning\b", "warn", level, flags=re.IGNORECASE)
        since: Optional[datetime] = None
        if values["since"] is not None:
            try:
                since = parse_since(values["since"], "--since")
            except RangeError as exc:
                return f"Error: {exc}"
        entries, _ = self._buffer.query(level=level, search=values["search"], since=since, limit=10**9)
        service = values["service"]
        if service is not None:
            # The entries of this source (the logger name)
            entries = [e for e in entries if (e.get("source") or "").lower() == service.lower()]
        total = len(entries)
        # The newest ``limit`` entries, oldest first (like tail)
        page = entries[max(0, total - limit):]
        if _flag(command, "json"):
            return _json({"entries": page, "total": total})
        if not page:
            return "No log entries match."
        header = [f"Last {len(page)} of {total} entries"] if total > len(page) else []
        return "\n".join([*header, *(format_log_line(e) for e in page)])


def _terminal_actor() -> ConsoleMarketplaceActor:
    """Who runs the command: the signed-in caller, else ``anonymous`` (a server without sign-in)."""
    try:
        from qodalis_cli import get_cli_caller  # the server package, optional here
    except ImportError:  # pragma: no cover
        return ConsoleMarketplaceActor(user_name="anonymous", anonymous=True)
    caller = get_cli_caller()
    if caller is None:
        return ConsoleMarketplaceActor(user_name="anonymous", anonymous=True)
    return ConsoleMarketplaceActor(user_name=caller.user_name, user_id=caller.user_id)


async def _marketplace_call(fn: Callable[[], Any]) -> str:
    """Runs a marketplace call, turning its refusals into ``Error: <reason>`` (and a line per setting refused)."""
    try:
        return await fn()
    except ConsoleMarketplaceError as exc:
        text = "\n".join([f"Error: {exc.message}", *(f"  {k}: {m}" for k, m in (exc.errors or {}).items())])
        # Sign-in required / missing permission: exit code 1, as on Node
        return CliCommandRefusal(text) if exc.status == 403 else text


_CONFIG = CliCommandParameterDescriptor(
    "config", "The values of the plugin's settings, a JSON object: --config '{\"refreshSeconds\":60}'", False, "string",
)


def _config_arg(command: CliProcessCommand) -> Any:
    """``--config``: a JSON object (text, or already parsed by the client); ``None`` when absent.  400 when it is not one."""
    raw = (command.args or {}).get("config")
    if raw is None:
        return None
    value: Any = raw
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
        except ValueError:
            value = None
    if not isinstance(value, dict):
        raise ConsoleMarketplaceError(400, 'invalid --config: use a JSON object, e.g. --config \'{"key":"value"}\'')
    return value


def _setting_text(value: Any) -> str:
    """A setting's value as printed: strings as they are, anything else as JSON."""
    if value is None:
        return "(none)"
    return value if isinstance(value, str) else json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _after_change(name: str, has_config: bool, warnings: Optional[list[str]]) -> list[str]:
    """The warnings, and where to see the settings, after an install or update."""
    return [*(f"Warning: {w}" for w in warnings or []), *([f"Its settings: admin console info {name}"] if has_config else [])]


class AdminConsoleListProcessor(CliCommandProcessor):
    command = "list"
    aliases = ["ls"]
    description = "Lists the Console plugins installed from the plugin store: page id, package, version, who installed them"
    parameters = [_JSON]

    def __init__(self, marketplace: ConsoleMarketplace) -> None:
        self._marketplace = marketplace

    async def handle_async(self, command: CliProcessCommand, cancellation_event: asyncio.Event | None = None) -> str:
        plugins = await self._marketplace.installed(check_updates=True)
        if _flag(command, "json"):
            return _json(plugins)
        info = self._marketplace.info()
        url, install = info["marketplaceUrl"], info["install"]
        if not plugins:
            return f"No Console plugins installed (plugin store {url}, install: {install}; admin console search <query> finds some)."
        rows = [
            [
                p["id"], p["name"], f"{p['version']}{' (update available)' if p.get('updateAvailable') else ''}",
                short_time(p["installedAt"]), p["installedBy"] or "-",
            ]
            for p in plugins
        ]
        return "\n".join([
            f"{len(plugins)} Console plugin(s) from {url} (install: {install})",
            format_table(["ID", "Package", "Version", "Installed", "By"], rows),
        ])


class AdminConsoleSearchProcessor(CliCommandProcessor):
    command = "search"
    description = "Searches the plugin store's Console plugins: package, version, publisher, whether it can be installed"
    parameters = [_JSON]
    examples = [CliCommandExample("admin console search tickets", "Console plugins about tickets")]

    def __init__(self, marketplace: ConsoleMarketplace) -> None:
        self._marketplace = marketplace

    async def handle_async(self, command: CliProcessCommand, cancellation_event: asyncio.Event | None = None) -> str:
        async def run() -> str:
            query = " ".join(get_positionals(command))
            result = await self._marketplace.search(query, page_size=50)
            if _flag(command, "json"):
                return _json(result)
            items = result["items"]
            if not items:
                return f'No Console plugins match "{query}".' if query else "The plugin store lists no Console plugins."

            def status(p: dict[str, Any]) -> str:
                if p.get("installed") and p["installed"].get("source") == "code":
                    v = p["installed"].get("version")
                    more = ", newer version in the plugin store" if p.get("updateAvailable") else ""
                    return f"added in code{' ' + v if v else ''}{more}"
                if p.get("installed"):
                    v = p["installed"]["version"]
                    return f"installed {v}, update available" if p.get("updateAvailable") else f"installed {v}"
                return "installable" if p.get("allowed") else f"blocked: {p.get('blockedReason')}"

            rows = []
            for p in items:
                publisher = p.get("publisher") if isinstance(p.get("publisher"), dict) else {}
                requires = p.get("requires")
                missing = f"; needs server plugin {requires['serverPackage']}" if requires and not requires.get("installed") else ""
                version = p.get("version") if p.get("version") is not None else p.get("latest")
                rows.append([
                    p["name"], str(version if version is not None else "-"),
                    f"{publisher.get('name') or '-'}{' (verified)' if publisher.get('verified') else ''}",
                    f"{status(p)}{missing}",
                ])
            more = [f"{len(items)} of {result['total']} shown"] if result["total"] > len(items) else []
            return "\n".join([format_table(["Package", "Version", "Publisher", "Status"], rows), *more])

        return await _marketplace_call(run)


class AdminConsoleInstallProcessor(CliCommandProcessor):
    command = "install"
    description = "Installs a Console plugin from the plugin store (the newest version this Console runs, or name@version)"
    value_required = True
    required_permissions = [CONSOLE_INSTALL_PERMISSION]
    examples = [
        CliCommandExample("admin console install @qodalis/console-module-jobs", "The newest version"),
        CliCommandExample("admin console install @acme/console-plugin-tickets@1.2.0", "A given version"),
        CliCommandExample(
            "admin console install @acme/console-plugin-tickets --config '{\"refreshSeconds\":60}'", "With values for its settings",
        ),
    ]
    parameters = [_CONFIG]

    def __init__(self, marketplace: ConsoleMarketplace) -> None:
        self._marketplace = marketplace

    async def handle_async(self, command: CliProcessCommand, cancellation_event: asyncio.Event | None = None) -> str:
        async def run() -> str:
            words = get_positionals(command)
            if len(words) != 1:
                return "Error: name one package: admin console install <name>[@version]"
            spec = words[0]
            at = spec.rfind("@")
            name, version = (spec[:at], spec[at + 1:]) if at > 0 else (spec, None)
            plugin = await self._marketplace.install_plugin(name, version, _terminal_actor(), _config_arg(command))
            return "\n".join([
                f'Installed {plugin["name"]}@{plugin["version"]}: the Console page "{plugin["title"]}" (/x/{plugin["id"]}).',
                *_after_change(plugin["name"], plugin["hasConfig"], plugin.get("warnings")),
            ])

        return await _marketplace_call(run)


class AdminConsoleUpdateProcessor(CliCommandProcessor):
    command = "update"
    description = (
        "Updates an installed Console plugin to the newest version this Console runs (settings the new version "
        "still accepts are kept)"
    )
    value_required = True
    required_permissions = [CONSOLE_INSTALL_PERMISSION]
    parameters = [_CONFIG]

    def __init__(self, marketplace: ConsoleMarketplace) -> None:
        self._marketplace = marketplace

    async def handle_async(self, command: CliProcessCommand, cancellation_event: asyncio.Event | None = None) -> str:
        async def run() -> str:
            words = get_positionals(command)
            if len(words) != 1:
                return "Error: name one package: admin console update <name>"
            config = _config_arg(command)
            result = await self._marketplace.update_plugin(words[0], None, _terminal_actor(), config)
            plugin = result["plugin"]
            if not result["changed"]:
                applied = " Its settings were changed." if config else ""
                return f"{plugin['name']} is already at {plugin['version']}, the newest version.{applied}"
            dropped = result["configDropped"]
            return "\n".join([
                f"Updated {plugin['name']} from {result['previousVersion']} to {plugin['version']}.",
                *([f"Settings dropped (the new version no longer accepts them): {', '.join(dropped)}"] if dropped else []),
                *_after_change(plugin["name"], plugin["hasConfig"], result.get("warnings")),
            ])

        return await _marketplace_call(run)


class AdminConsoleRemoveProcessor(CliCommandProcessor):
    command = "remove"
    aliases = ["uninstall"]
    description = "Removes an installed Console plugin: its page and its files"
    value_required = True
    required_permissions = [CONSOLE_INSTALL_PERMISSION]

    def __init__(self, marketplace: ConsoleMarketplace) -> None:
        self._marketplace = marketplace

    async def handle_async(self, command: CliProcessCommand, cancellation_event: asyncio.Event | None = None) -> str:
        async def run() -> str:
            words = get_positionals(command)
            if len(words) != 1:
                return "Error: name one package: admin console remove <name>"
            plugin = await self._marketplace.remove_plugin(words[0], _terminal_actor())
            return f"Removed {plugin['name']}@{plugin['version']} (the page {plugin['id']})."

        return await _marketplace_call(run)


class AdminConsoleInfoProcessor(CliCommandProcessor):
    command = "info"
    description = "Shows an installed Console plugin: version, page, files, and its settings with their values"
    value_required = True
    parameters = [_JSON]
    examples = [CliCommandExample("admin console info @acme/console-plugin-tickets", "The plugin and its settings")]

    def __init__(self, marketplace: ConsoleMarketplace) -> None:
        self._marketplace = marketplace

    async def handle_async(self, command: CliProcessCommand, cancellation_event: asyncio.Event | None = None) -> str:
        async def run() -> str:
            words = get_positionals(command)
            if len(words) != 1:
                return "Error: name one package: admin console info <name>"
            info = await self._marketplace.plugin_info(words[0])
            if _flag(command, "json"):
                return _json(info)
            p = info["plugin"]
            files = ", ".join(f"{f.get('file')} ({f.get('size')} bytes)" for f in info["files"])
            lines = [
                f"{p['name']}@{p['version']}",
                f"  Page        {p['title']} (/x/{p['id']})",
                f"  Installed   {short_time(p['installedAt'])}{' by ' + p['installedBy'] if p['installedBy'] else ''}",
                f"  Files       {files}",
            ]
            settings = info["settings"]
            if not settings:
                return "\n".join([*lines, "  Settings    none"])
            lines.append(f"Settings (config set console-plugins.{p['id']}.<key> <value>; version {info['configVersion']}):")

            def rule(s: dict[str, Any]) -> str:
                v = s.get("validation") or {}
                parts = [
                    "required" if v.get("required") else "",
                    f"min {_num(v['min'])}" if v.get("min") is not None else "",
                    f"max {_num(v['max'])}" if v.get("max") is not None else "",
                    f"pattern {v['pattern']}" if v.get("pattern") is not None else "",
                    f"one of {', '.join(v['options'])}" if v.get("options") else "",
                ]
                return "; ".join(x for x in parts if x)

            lines.append(format_table(
                ["Key", "Value", "Type", "Default", "Rule"],
                [
                    [
                        s["key"], f"{_setting_text(s['value'])}{'' if s['isDefault'] else ' *'}", s["type"],
                        _setting_text(s["default"]), rule(s) or "-",
                    ]
                    for s in settings
                ],
            ))
            if any(not s["isDefault"] for s in settings):
                lines.append("* changed from the default")
            return "\n".join(lines)

        return await _marketplace_call(run)


class AdminConsoleProcessor(CliCommandProcessor):
    command = "console"
    #: ``admin dashboard ...``, the command's name before the rename, still works.
    aliases = ["dashboard"]
    description = "Console plugins from the plugin store: list the installed ones, search, info, install, update, remove"
    parameters = [_JSON]

    def __init__(self, marketplace: ConsoleMarketplace) -> None:
        self._list = AdminConsoleListProcessor(marketplace)
        self._processors: list[ICliCommandProcessor] = [
            self._list,
            AdminConsoleSearchProcessor(marketplace),
            AdminConsoleInfoProcessor(marketplace),
            AdminConsoleInstallProcessor(marketplace),
            AdminConsoleUpdateProcessor(marketplace),
            AdminConsoleRemoveProcessor(marketplace),
        ]

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return self._processors

    async def handle_async(self, command: CliProcessCommand, cancellation_event: asyncio.Event | None = None) -> str:
        return await self._list.handle_async(command, cancellation_event)


class CliAdminCommandProcessor(CliCommandProcessor):
    """``admin``: ``status [--history]``, ``plugins [list|enable|disable <id>]``, ``clients``, ``logs [...]``,
    ``restart [status]``, ``console [list|search|info|install|update|remove]`` (alias ``dashboard``).  Needs
    ``admin:access`` on a protected server; ``logs`` also ``logs:read``, ``console install|update|remove`` also
    ``console:install`` (or its old name ``dashboard:install``).  Server settings are the core ``config`` command."""

    command = "admin"
    description = "Server administration: status, command modules, WebSocket clients, logs, Console plugins"
    module = ADMIN_MODULE_NAME
    icon = "🛠️"
    required_permissions = [ADMIN_ACCESS_PERMISSION]

    def __init__(self, deps: AdminCommandDeps) -> None:
        self._status = AdminStatusProcessor(deps)
        self._processors: list[ICliCommandProcessor] = [
            self._status,
            AdminPluginsProcessor(deps.module_registry, deps.server_marketplace, deps.dependency_graph),
            AdminClientsProcessor(deps.event_socket_manager),
            AdminLogsProcessor(deps.log_buffer),
        ]
        if deps.marketplace is not None:
            self._processors.append(AdminConsoleProcessor(deps.marketplace))
        if deps.restart is not None:
            self._processors.append(AdminRestartProcessor(deps.restart))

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
