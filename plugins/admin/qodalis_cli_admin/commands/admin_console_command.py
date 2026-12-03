"""``admin console [list|search|info|config|install|update|remove]`` (alias ``admin dashboard``): Console plugins from
the plugin store.  The same output as the Node server."""

from __future__ import annotations

import json
from typing import Any, Optional

from qodalis_cli_server_abstractions import (
    CliCommandExample,
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliOutput,
    CliProcessCommand,
    ICliCommandProcessor,
    col,
    get_positionals,
)

from ..services.console_marketplace import CONSOLE_INSTALL_PERMISSION, ConsoleMarketplace, ConsoleMarketplaceError
from ..services.console_plugin_config import CONSOLE_PLUGINS_CONFIG_PROVIDER_ID
from .admin_output import (
    JSON_PARAM,
    STORE_STATUS_TONES,
    arg_flag,
    confirmed,
    json_text,
    store_call,
    terminal_actor,
    under_progress,
    write_actions,
    yes_param,
)

_CONFIG = CliCommandParameterDescriptor(
    "config", "The values of the plugin's settings, a JSON object: --config '{\"refreshSeconds\":60}'", False, "string",
)


def _num(n: Any) -> str:
    """A number as JavaScript prints it (``110``, ``3.5``)."""
    if isinstance(n, float) and n.is_integer():
        return str(int(n))
    return str(n)


def config_arg(command: CliProcessCommand) -> Any:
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


def setting_text(value: Any) -> str:
    """A setting's value as printed: strings as they are, anything else as JSON."""
    if value is None:
        return "(none)"
    return value if isinstance(value, str) else json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _rule_text(s: dict[str, Any]) -> str:
    """``required; min 5; max 3600; pattern x; one of a, b``, or empty."""
    v = s.get("validation") or {}
    parts = [
        "required" if v.get("required") else "",
        f"min {_num(v['min'])}" if v.get("min") is not None else "",
        f"max {_num(v['max'])}" if v.get("max") is not None else "",
        f"pattern {v['pattern']}" if v.get("pattern") is not None else "",
        f"one of {', '.join(v['options'])}" if v.get("options") else "",
    ]
    return "; ".join(x for x in parts if x)


def _write_settings(out: CliOutput, info: dict[str, Any]) -> None:
    """The settings table: Key (code), Value, Type, Default, Rule, Changed (bool)."""
    out.table(
        [
            [s["key"], setting_text(s.get("value")), s.get("type"), setting_text(s.get("default")), _rule_text(s),
             not s.get("isDefault")]
            for s in info["settings"]
        ],
        [col.code("Key"), col.text("Value"), col.text("Type"), col.text("Default"), col.text("Rule"), col.bool("Changed")],
    )


def _write_warnings(out: CliOutput, warnings: Optional[list[str]]) -> None:
    """The warnings of an install or update (settings ignored), as one callout."""
    if warnings:
        out.callout("warning", "\n".join(warnings), title="Warning")


def console_store_status(p: dict[str, Any]) -> tuple[str, str]:
    """The status of a Console plugin in the plugin store (as ``admin plugins search``) and its detail."""
    installed = p.get("installed") if isinstance(p.get("installed"), dict) else None
    if installed is not None and installed.get("source") == "code":
        status = "in code"
        detail = "added in code" + (f" {installed['version']}" if installed.get("version") else "")
        if p.get("updateAvailable"):
            detail += ", newer version in the plugin store"
    elif installed is not None:
        status = "update available" if p.get("updateAvailable") else "installed"
        detail = f"installed {installed.get('version')}"
    else:
        status = "installable" if p.get("allowed") else "blocked"
        detail = "" if p.get("allowed") else (p.get("blockedReason") or "")
    requires = p.get("requires")
    if isinstance(requires, dict) and not requires.get("installed"):
        detail = f"{detail + '; ' if detail else ''}needs server plugin {requires.get('serverPackage')}"
    return status, detail


def _words(command: CliProcessCommand, out: CliOutput, usage: str) -> Optional[str]:
    """The one positional, or ``None`` after the error ``Error: name one package: <usage>``."""
    words = get_positionals(command)
    if len(words) != 1:
        out.error(f"Error: name one package: {usage}")
        return None
    return words[0]


class AdminConsoleListProcessor(CliCommandProcessor):
    command = "list"
    aliases = ["ls"]
    description = "Lists the Console plugins installed from the plugin store: page id, package, version, who installed them"
    parameters = [JSON_PARAM]

    def __init__(self, marketplace: ConsoleMarketplace) -> None:
        self._marketplace = marketplace

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Output v2: an info line (count, plugin store, install mode), a table ID, Package, Version, Update (bool),
        Installed (datetime), By (each row opens ``admin console info <name>``); actions Update <name> per update."""

        async def run() -> None:
            plugins = await self._marketplace.installed(check_updates=True)
            if (command.args or {}).get("json"):
                return out.text(json_text(plugins))
            info = self._marketplace.info()
            url, install = info["marketplaceUrl"], info["install"]
            if not plugins:
                return out.info(f"No Console plugins installed (plugin store {url}, install: {install}; admin console search <query> finds some).")
            out.info(f"{len(plugins)} Console plugin(s) from {url} (install: {install})")
            out.table(
                [[p["id"], p["name"], p["version"], bool(p.get("updateAvailable")), p.get("installedAt") or None,
                  p.get("installedBy") or "-"] for p in plugins],
                [col.text("ID"), col.text("Package"), col.text("Version"), col.bool("Update"), col.datetime("Installed"),
                 col.text("By")],
                row_command=[f"admin console info {p['name']}" for p in plugins],
            )
            write_actions(out, [{"label": f"Update {p['name']}", "command": f"admin console update {p['name']}"}
                                for p in plugins if p.get("updateAvailable")])

        return await store_call(out, run)


class AdminConsoleSearchProcessor(CliCommandProcessor):
    command = "search"
    description = "Searches the plugin store's Console plugins: package, version, publisher, whether it can be installed"
    accepts_value = True
    parameters = [JSON_PARAM]
    examples = [CliCommandExample("admin console search tickets", "Console plugins about tickets")]

    def __init__(self, marketplace: ConsoleMarketplace) -> None:
        self._marketplace = marketplace

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Output v2: a table Package, Version, Publisher, Verified (bool), Status (status), Detail (each row opens
        ``admin console info <name> --store``); ``<n> of <total> shown`` when the store has more."""

        async def run() -> None:
            query = " ".join(get_positionals(command))
            result = await self._marketplace.search(query, page_size=50)
            if (command.args or {}).get("json"):
                return out.text(json_text(result))
            items = result["items"]
            if not items:
                return out.info(f'No Console plugins match "{query}".' if query else "The plugin store lists no Console plugins.")
            rows = []
            for p in items:
                status, detail = console_store_status(p)
                publisher = p.get("publisher") if isinstance(p.get("publisher"), dict) else {}
                version = p.get("version") if p.get("version") is not None else p.get("latest")
                rows.append([p["name"], version, publisher.get("name") or None, bool(publisher.get("verified")), status, detail])
            out.table(
                rows,
                [col.text("Package"), col.text("Version"), col.text("Publisher"), col.bool("Verified"),
                 col.status("Status", STORE_STATUS_TONES), col.text("Detail")],
                row_command=[f"admin console info {p['name']} --store" for p in items],
            )
            if result["total"] > len(items):
                out.info(f"{len(items)} of {result['total']} shown")

        return await store_call(out, run)


class AdminConsoleInstallProcessor(CliCommandProcessor):
    command = "install"
    description = "Installs a Console plugin from the plugin store (the newest version this Console runs, or name@version)"
    accepts_value = True
    value_required = True
    required_permissions = [CONSOLE_INSTALL_PERMISSION]
    examples = [
        CliCommandExample("admin console install @qodalis/console-module-jobs", "The newest version"),
        CliCommandExample("admin console install @acme/console-plugin-tickets@1.2.0", "A given version"),
        CliCommandExample(
            "admin console install @acme/console-plugin-tickets --config '{\"refreshSeconds\":60}'", "With values for its settings",
        ),
    ]
    parameters = [_CONFIG, JSON_PARAM]

    def __init__(self, marketplace: ConsoleMarketplace) -> None:
        self._marketplace = marketplace

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Output v2: a progress ``Installing <spec> ...`` done with ``Installed <name>@<version>: the Console page
        "<title>" (/x/<id>).`` (failed with the refusal); the warnings as a callout; actions Settings, Info."""

        async def run() -> Optional[int]:
            spec = _words(command, out, "admin console install <name>[@version]")
            if spec is None:
                return 1
            at = spec.rfind("@")
            name, version = (spec[:at], spec[at + 1:]) if at > 0 else (spec, None)
            config = config_arg(command)
            as_json = bool((command.args or {}).get("json"))
            plugin = await under_progress(
                out, f"Installing {spec} ...",
                lambda: self._marketplace.install_plugin(name, version, terminal_actor(), config),
                lambda p: f'Installed {p["name"]}@{p["version"]}: the Console page "{p["title"]}" (/x/{p["id"]}).',
                quiet=as_json,
            )
            if isinstance(plugin, int):
                return plugin
            if as_json:
                out.text(json_text(plugin))
                return 0
            _write_warnings(out, plugin.get("warnings"))
            actions: list[dict[str, Any]] = []
            if plugin.get("hasConfig"):
                actions.append({"label": "Settings", "command": f"admin console config {plugin['name']}"})
            actions.append({"label": "Info", "command": f"admin console info {plugin['name']}"})
            write_actions(out, actions)
            return 0

        return await store_call(out, run)


class AdminConsoleUpdateProcessor(CliCommandProcessor):
    command = "update"
    description = (
        "Updates an installed Console plugin to the newest version this Console runs (settings the new version "
        "still accepts are kept)"
    )
    accepts_value = True
    value_required = True
    required_permissions = [CONSOLE_INSTALL_PERMISSION]
    parameters = [_CONFIG, JSON_PARAM]

    def __init__(self, marketplace: ConsoleMarketplace) -> None:
        self._marketplace = marketplace

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Output v2: a progress ``Updating <name> ...`` done with ``Updated <name> from <a> to <b>.`` or ``<name> is
        already at <v>, the newest version.[ Its settings were changed.]``; the settings dropped and the warnings as
        callouts; action Settings."""

        async def run() -> Optional[int]:
            name = _words(command, out, "admin console update <name>")
            if name is None:
                return 1
            config = config_arg(command)
            applied = " Its settings were changed." if config else ""
            as_json = bool((command.args or {}).get("json"))
            result = await under_progress(
                out, f"Updating {name} ...",
                lambda: self._marketplace.update_plugin(name, None, terminal_actor(), config),
                lambda r: (
                    f"Updated {r['plugin']['name']} from {r['previousVersion']} to {r['plugin']['version']}." if r["changed"]
                    else f"{r['plugin']['name']} is already at {r['plugin']['version']}, the newest version.{applied}"
                ),
                quiet=as_json,
            )
            if isinstance(result, int):
                return result
            if as_json:
                payload = {**result["plugin"], "configDropped": result["configDropped"]}
                if result.get("warnings"):
                    payload["warnings"] = result["warnings"]
                out.text(json_text(payload))
                return 0
            if not result["changed"]:
                return 0
            dropped = result["configDropped"]
            if dropped:
                out.callout("warning", f"Settings dropped (the new version no longer accepts them): {', '.join(dropped)}")
            _write_warnings(out, result.get("warnings"))
            if result["plugin"].get("hasConfig"):
                out.actions([{"label": "Settings", "command": f"admin console config {result['plugin']['name']}"}])
            return 0

        return await store_call(out, run)


class AdminConsoleRemoveProcessor(CliCommandProcessor):
    command = "remove"
    aliases = ["uninstall"]
    description = "Removes an installed Console plugin after a confirm (--yes skips it): its page, its files and its settings"
    accepts_value = True
    value_required = True
    required_permissions = [CONSOLE_INSTALL_PERMISSION]
    parameters = [yes_param("Remove"), JSON_PARAM]
    examples = [
        CliCommandExample("admin console remove @acme/console-plugin-tickets", "Asks, then removes it"),
        CliCommandExample("admin console remove @acme/console-plugin-tickets --yes", "Without asking"),
    ]

    def __init__(self, marketplace: ConsoleMarketplace) -> None:
        self._marketplace = marketplace

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Output v2: the confirm ``Remove the Console plugin <name>@<version> (the page <id>) and its settings?``
        (flag ``yes``, also ``-y``; no default) when it is installed, then ``Removed <name>@<version> (the page
        <id>).``"""

        async def run() -> Optional[int]:
            name = _words(command, out, "admin console remove <name>")
            if name is None:
                return 1
            # Asked only when it is installed: otherwise the removal says why it cannot
            record = self._marketplace.record_of(name)
            if record is not None and not await confirmed(
                out, command, f"Remove the Console plugin {record['name']}@{record['version']} (the page {record['id']}) and its settings?",
            ):
                out.info("Not removed.")
                return 0
            plugin = await self._marketplace.remove_plugin(name, terminal_actor())
            if (command.args or {}).get("json"):
                out.text(json_text(plugin))
                return 0
            out.success(f"Removed {plugin['name']}@{plugin['version']} (the page {plugin['id']}).")
            return 0

        return await store_call(out, run)


class AdminConsoleInfoProcessor(CliCommandProcessor):
    command = "info"
    description = "Shows an installed Console plugin: version, page, files, and its settings with their values; --store: the plugin store's entry and versions"
    accepts_value = True
    value_required = True
    parameters = [
        CliCommandParameterDescriptor("store", "The plugin store's entry (versions, publisher), installed or not", False, "boolean"),
        JSON_PARAM,
    ]
    examples = [
        CliCommandExample("admin console info @acme/console-plugin-tickets", "The plugin and its settings"),
        CliCommandExample("admin console info @acme/console-plugin-tickets --store", "Its versions in the plugin store"),
    ]

    def __init__(self, marketplace: ConsoleMarketplace) -> None:
        self._marketplace = marketplace

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Output v2: a heading ``<name>@<version>``, a key-value Page, Installed (datetime), By, Files (tags); the
        settings (heading, table, how to change one) or ``Settings: none``; actions Settings, Update, Remove."""

        async def run() -> Optional[int]:
            name = _words(command, out, "admin console info <name>")
            if name is None:
                return 1
            as_json = bool((command.args or {}).get("json"))
            if arg_flag(command, "store"):
                await self._store(name, as_json, out)
                return 0
            info = await self._marketplace.plugin_info(name)
            if as_json:
                out.text(json_text(info))
                return 0
            p = info["plugin"]
            settings = info["settings"]
            out.heading(f"{p['name']}@{p['version']}", icon="plug")
            entries: list[dict[str, Any]] = [
                {"key": "Page", "value": f"{p['title']} (/x/{p['id']})"},
                {"key": "Installed", "value": p.get("installedAt"), "type": "datetime"},
                {"key": "By", "value": p.get("installedBy") or "-"},
                {"key": "Files", "value": [f"{f.get('file')} ({f.get('size')} bytes)" for f in info["files"]], "type": "tags"},
            ]
            if not settings:
                entries.append({"key": "Settings", "value": "none"})
            out.key_value(entries)
            if settings:
                out.heading(f"Settings (version {info['configVersion']})", level=2)
                _write_settings(out, info)
                out.info(f"Change one: config set {CONSOLE_PLUGINS_CONFIG_PROVIDER_ID}.{p['id']}.<key> <value>")
            out.actions([
                *([{"label": "Settings", "command": f"admin console config {p['name']}"}] if settings else []),
                {"label": "Update", "command": f"admin console update {p['name']}"},
                {"label": "Remove", "command": f"admin console remove {p['name']}", "tone": "error"},
            ])
            return 0

        return await store_call(out, run)

    async def _store(self, name: str, as_json: bool, out: CliOutput) -> None:
        """``--store``: a heading (the title), a key-value Package, Latest, Installed, Status (status), Detail,
        Publisher, Verified; a table of the versions Version, Published (datetime), Allowed (bool), Reason; action
        Install when it can be."""
        p = await self._marketplace.details(name)
        if as_json:
            return out.text(json_text(p))
        status, detail = console_store_status(p)
        installed = p.get("installed") if isinstance(p.get("installed"), dict) else None
        publisher = p.get("publisher") if isinstance(p.get("publisher"), dict) else {}
        latest = p.get("latest")
        out.heading(str(p.get("title") or p["name"]), icon="plug")
        entries: list[dict[str, Any]] = [
            {"key": "Package", "value": p["name"]},
            {"key": "Latest", "value": latest if isinstance(latest, str) else "-"},
            {"key": "Installed", "value": (
                f"{installed.get('version') or 'unknown version'}{' (added in code)' if installed.get('source') == 'code' else ''}"
                if installed is not None else "no"
            )},
            {"key": "Status", "value": status, "type": "status", "tones": STORE_STATUS_TONES},
        ]
        if detail:
            entries.append({"key": "Detail", "value": detail})
        entries += [
            {"key": "Publisher", "value": publisher.get("name") or "-"},
            {"key": "Verified", "value": bool(publisher.get("verified")), "type": "bool"},
        ]
        out.key_value(entries)
        versions = [v for v in p.get("versions") or [] if isinstance(v, dict)]
        if versions:
            out.heading("Versions", level=2)
            out.table(
                [[v.get("version"), v["publishedAt"] if isinstance(v.get("publishedAt"), str) else None,
                  v.get("allowed") is not False, v.get("blockedReason") or ""] for v in versions],
                [col.text("Version"), col.datetime("Published"), col.bool("Allowed"), col.text("Reason")],
            )
        if installed is None and p.get("allowed"):
            out.actions([{"label": "Install", "command": f"admin console install {p['name']}"}])


class AdminConsoleConfigProcessor(CliCommandProcessor):
    command = "config"
    aliases = ["settings"]
    description = "Shows an installed Console plugin's settings and their values (they live in the config provider console-plugins: change them with config set)"
    accepts_value = True
    value_required = True
    parameters = [JSON_PARAM]
    examples = [CliCommandExample("admin console config @acme/console-plugin-tickets", "Its settings")]

    def __init__(self, marketplace: ConsoleMarketplace) -> None:
        self._marketplace = marketplace

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Output v2: a heading ``<name> settings``, the settings table, a callout info saying where they live and how
        to change one; actions Show in config, Change. ``--json``: ``{values, version}`` as
        ``GET .../installed/<name>/config``."""

        async def run() -> Optional[int]:
            name = _words(command, out, "admin console config <name>")
            if name is None:
                return 1
            if (command.args or {}).get("json"):
                out.text(json_text(await self._marketplace.plugin_config(name)))
                return 0
            info = await self._marketplace.plugin_info(name)
            p = info["plugin"]
            if not info["settings"]:
                out.info(f"{p['name']} has no settings.")
                return 0
            provider = CONSOLE_PLUGINS_CONFIG_PROVIDER_ID
            section = f"{provider}.{p['id']}"
            out.heading(f"{p['name']} settings", icon="key")
            _write_settings(out, info)
            out.callout(
                "info",
                f"They live in the config provider {provider}, section {p['id']} (version {info['configVersion']}): "
                f"config set {section}.<key> <value> changes one, config reset {section}.<key> restores its default.",
                title="Changing them",
            )
            out.actions([
                {"label": "Show in config", "command": f"config get {section}"},
                {"label": "Change", "command": f"config set {section}.{info['settings'][0]['key']} <value>"},
            ])
            return 0

        return await store_call(out, run)


class AdminConsoleProcessor(CliCommandProcessor):
    command = "console"
    #: ``admin dashboard ...``, the command's name before the rename, still works.
    aliases = ["dashboard"]
    description = "Console plugins from the plugin store: list the installed ones, search, info, config, install, update, remove"
    parameters = [JSON_PARAM]

    def __init__(self, marketplace: ConsoleMarketplace) -> None:
        self._list = AdminConsoleListProcessor(marketplace)
        self._processors: list[ICliCommandProcessor] = [
            self._list,
            AdminConsoleSearchProcessor(marketplace),
            AdminConsoleInfoProcessor(marketplace),
            AdminConsoleConfigProcessor(marketplace),
            AdminConsoleInstallProcessor(marketplace),
            AdminConsoleUpdateProcessor(marketplace),
            AdminConsoleRemoveProcessor(marketplace),
        ]

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return self._processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return await self._list.handle_output(command, out)
