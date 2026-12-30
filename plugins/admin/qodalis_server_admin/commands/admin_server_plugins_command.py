"""``admin plugins search|info|installed|install|update|remove``: server plugins from the plugin store (Python packages
installed at runtime, running after a restart).  The same output as the Node server (``docs/output-v2-commands.md``
of server-node)."""

from __future__ import annotations

from typing import Any, Optional

from qodalis_server_abstractions import (
    CliCommandExample,
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliOutput,
    CliProcessCommand,
    ICliCommandProcessor,
    col,
    get_positionals,
)

from ..services.console_marketplace import ConsoleMarketplaceError
from ..services.server_plugin_marketplace import (
    PLUGINS_INSTALL_PERMISSION,
    SERVER_PLUGIN_PLATFORM,
    SERVER_PLUGIN_PLATFORM_FILTERS,
    ServerPluginMarketplace,
)
from .admin_output import (
    JSON_PARAM,
    RESTART_ACTION,
    RESTART_TEXT,
    RESTART_TITLE,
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

_DRY_RUN = CliCommandParameterDescriptor(
    "dry-run", "Show the plan (what else is installed, updated or affected) and change nothing", False, "boolean",
)


def _force_param(what: str) -> CliCommandParameterDescriptor:
    return CliCommandParameterDescriptor("force", f"{what} even when installed plugins require it", False, "boolean")


def _spec(text: str) -> tuple[str, Any]:
    """``jobs@1.0.0b31`` (or ``jobs==1.0.0b31``) -> name and version (a scoped name keeps its leading ``@``)."""
    if "==" in text:
        name, _, version = text.partition("==")
        return name, version or None
    at = text.rfind("@")
    return (text[:at], text[at + 1:]) if at > 0 else (text, None)


def _conflict_hint(err: ConsoleMarketplaceError) -> Optional[str]:
    """The hint under a refused install: ``--no-deps`` installs it alone."""
    if (err.details or {}).get("code") == "dependency-conflict":
        return "Install it alone with --no-deps (it then waits for its dependencies)."
    return None


def _write_restart(out: CliOutput, r: dict[str, Any], actions: list[dict[str, Any]], can_restart: bool) -> None:
    """After a change: the restart callout and action, or the line saying none is needed."""
    if r.get("restartRequired"):
        out.callout("warning", RESTART_TEXT, title=RESTART_TITLE)
        if can_restart:
            actions.append(dict(RESTART_ACTION))
    else:
        out.info("No restart needed: the server already runs this.")


def _write_with_it(out: CliOutput, r: dict[str, Any]) -> None:
    """The plugins installed or updated with it."""
    others = [i for i in r.get("installed") or [] if i["name"] != r["name"]]
    if others:
        out.info(f"With the plugins it requires: {', '.join(i['name'] + ' ' + i['version'] for i in others)}.")


def _write_needs(out: CliOutput, r: dict[str, Any]) -> None:
    """Python only: the settings the plugin store says it needs (``needsConfiguration``)."""
    needs = r.get("needsConfiguration") or []
    if needs:
        out.info(f"Settings to fill in after the restart: {', '.join(needs)} (config, or the Console).")


def server_store_status(p: dict[str, Any]) -> tuple[str, str]:
    """A plugin's status in the plugin store (``installed``, ``update available``, ``installable``, ``blocked``,
    ``in code``) and its detail."""
    installed = p.get("installed") if isinstance(p.get("installed"), dict) else None
    platform = p.get("platform") or None
    if installed is not None and installed.get("source") == "code":
        detail = "added in code" + (f" {installed['version']}" if installed.get("version") else "")
        if p.get("updateAvailable"):
            detail += ", newer version in the plugin store"
        return "in code", detail
    if platform and platform.get("installed"):
        return ("update available" if p.get("updateAvailable") else "installed"), f"installed {platform['installed']}"
    if p.get("allowed"):
        needs = p.get("needsConfiguration") or []
        return "installable", f"then set {', '.join(needs)}" if needs else ""
    reason = f" ({p['autoInstallReason']})" if p.get("autoInstallReason") else ""
    return "blocked", f"{p.get('blockedReason') or ''}{reason}"


def _platforms_of(p: dict[str, Any]) -> list[str]:
    """This server's platform first when the plugin has a package for it, then the others."""
    return [*([SERVER_PLUGIN_PLATFORM] if p.get("platform") else []),
            *(x for x in p.get("otherPlatforms") or [] if x != SERVER_PLUGIN_PLATFORM)]


def _package_of(p: dict[str, Any]) -> str:
    platform = p.get("platform") or None
    return platform["package"] if platform else f"(not for {SERVER_PLUGIN_PLATFORM})"


class AdminServerPluginsSearchProcessor(CliCommandProcessor):
    command = "search"
    read_only = True
    description = "Searches the plugin store's server plugins: this server's package, version, platforms, whether it can be installed"
    accepts_value = True
    parameters = [
        CliCommandParameterDescriptor(
            "platform", f"Whose plugins: {', '.join(SERVER_PLUGIN_PLATFORM_FILTERS)} (default this: the ones for this server)", False, "string",
        ),
        JSON_PARAM,
    ]
    examples = [
        CliCommandExample("admin plugins search jobs", "Server plugins about jobs"),
        CliCommandExample("admin plugins search --platform=all", "Every server plugin, also the ones for other platforms"),
    ]

    def __init__(self, marketplace: ServerPluginMarketplace) -> None:
        self._marketplace = marketplace

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Output v2: a table Plugin, Package, Version, Platforms (tags), Publisher, Verified (bool), Status (status),
        Detail; each row opens ``admin plugins info <name>``; ``<n> of <total> shown`` when the store has more."""

        async def run() -> None:
            query = " ".join(get_positionals(command))
            platform = (command.args or {}).get("platform")
            result = await self._marketplace.search(query, page_size=50, platform=None if platform is None else str(platform))
            if (command.args or {}).get("json"):
                return out.text(json_text(result))
            items = result["items"]
            if not items:
                return out.info(f'No server plugins match "{query}".' if query else "The plugin store lists no server plugins.")
            rows = []
            for p in items:
                status, detail = server_store_status(p)
                publisher = p.get("publisher") if isinstance(p.get("publisher"), dict) else {}
                rows.append([
                    p["name"], _package_of(p), (p.get("platform") or {}).get("latest") or None, _platforms_of(p),
                    publisher.get("name") or None, bool(publisher.get("verified")), status, detail,
                ])
            out.table(
                rows,
                [
                    col.text("Plugin"), col.text("Package"), col.text("Version"), col.tags("Platforms"),
                    col.text("Publisher"), col.bool("Verified"), col.status("Status", STORE_STATUS_TONES),
                    col.text("Detail"),
                ],
                row_command=[f"admin plugins info {p['name']}" for p in items],
            )
            if result["total"] > len(items):
                out.info(f"{len(items)} of {result['total']} shown")

        return await store_call(out, run)


class AdminServerPluginsInfoProcessor(CliCommandProcessor):
    command = "info"
    read_only = True
    description = "Shows a server plugin of the plugin store: this server's package, the versions, what each needs, whether it is installed"
    accepts_value = True
    value_required = True
    parameters = [JSON_PARAM]
    examples = [CliCommandExample("admin plugins info weather", "The weather plugin in the plugin store")]

    def __init__(self, marketplace: ServerPluginMarketplace) -> None:
        self._marketplace = marketplace

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Output v2: a heading (the title), a key-value Plugin, Package, Latest, Installed, Status (status), Detail,
        Publisher, Verified (bool), Platforms (tags), Description; a table of this server's versions Version,
        Published (datetime), Server (the range it needs), Requires, Allowed (bool), Reason; actions Install / Update /
        Show / Remove by its state."""

        async def run() -> Optional[int]:
            words = get_positionals(command)
            if len(words) != 1:
                out.error("Error: name one plugin: admin plugins info <name>")
                return 1
            p = await self._marketplace.details(words[0])
            if (command.args or {}).get("json"):
                out.text(json_text(p))
                return 0
            status, detail = server_store_status(p)
            installed = p.get("installed") if isinstance(p.get("installed"), dict) else None
            publisher = p.get("publisher") if isinstance(p.get("publisher"), dict) else {}
            out.heading(str(p.get("title") or p["name"]), icon="plug")
            entries: list[dict[str, Any]] = [
                {"key": "Plugin", "value": p["name"]},
                {"key": "Package", "value": _package_of(p)},
                {"key": "Latest", "value": (p.get("platform") or {}).get("latest") or "-"},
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
                {"key": "Platforms", "value": _platforms_of(p), "type": "tags"},
            ]
            if p.get("description"):
                entries.append({"key": "Description", "value": p["description"]})
            out.key_value(entries)
            versions = [
                v for v in (p.get("versions") if isinstance(p.get("versions"), list) else [])
                if isinstance(v, dict) and (v.get("platform") or SERVER_PLUGIN_PLATFORM) == SERVER_PLUGIN_PLATFORM
            ]
            if versions:
                out.heading("Versions", level=2)
                out.table(
                    [
                        [
                            v.get("version"),
                            v["publishedAt"] if isinstance(v.get("publishedAt"), str) else None,
                            v.get("serverRange") or None,
                            ", ".join(f"{k} {r}" for k, r in v["requires"].items()) if isinstance(v.get("requires"), dict) else "",
                            v.get("allowed") is not False,
                            v.get("blockedReason") or "",
                        ]
                        for v in versions
                    ],
                    [col.text("Version"), col.datetime("Published"), col.code("Server"), col.text("Requires"),
                     col.bool("Allowed"), col.text("Reason")],
                )
            actions: list[dict[str, Any]] = []
            if installed is None and p.get("allowed"):
                actions.append({"label": "Install", "command": f"admin plugins install {p['name']}"})
            if installed is not None and installed.get("source") == "marketplace":
                if p.get("updateAvailable"):
                    actions.append({"label": "Update", "command": f"admin plugins update {p['name']}"})
                actions.append({"label": "Show", "command": f"admin plugins show {p['name']}"})
                actions.append({"label": "Remove", "command": f"admin plugins remove {p['name']}", "tone": "error"})
            write_actions(out, actions)
            return 0

        return await store_call(out, run)


def needs_configuration_text(name: str, settings: Optional[str], missing: Optional[list[str]]) -> str:
    """What a plugin in ``needs-configuration`` needs: the settings, how to save them, the restart."""
    what = ", ".join(missing) if missing else "its required settings"
    how = f"config set {settings}.<section>.<key> <value>" if settings else "config set"
    return f"{name} loaded without its commands: {what} need a value. Save them ({how}), then restart the server."


class AdminServerPluginsInstalledProcessor(CliCommandProcessor):
    command = "installed"
    read_only = True
    description = "Lists the server plugins installed from the plugin store: package, version, status (loaded, pending restart, failed, needs configuration)"
    parameters = [JSON_PARAM]

    def __init__(self, marketplace: ServerPluginMarketplace, can_restart: bool = True) -> None:
        self._marketplace = marketplace
        self._can_restart = can_restart

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Output v2: an info line (count, plugin store, install mode), a table Plugin, Package, Version, Update
        (bool), Status (status), Error, Installed (datetime), By (each row opens ``admin plugins show <name>``); a
        callout per plugin needing settings, one for the changes waiting for a restart; actions Update <name>,
        Configure <name>, Restart."""
        from .admin_plugin_deps_command import PLUGIN_STATUS_TONES

        async def run() -> None:
            plugins = await self._marketplace.installed(check_updates=True)
            if (command.args or {}).get("json"):
                return out.text(json_text(plugins))
            info = self._marketplace.info()
            url, install = info["marketplaceUrl"], info["install"]
            if not plugins:
                return out.info(f"No server plugins installed from the plugin store ({url}, install: {install}; admin plugins search <query> finds some).")
            out.info(f"{len(plugins)} server plugin(s) from {url} (install: {install})")
            out.table(
                [
                    [p["name"], p["package"], p["version"], bool(p.get("updateAvailable")), p["status"], p.get("error") or "",
                     p.get("installedAt") or None, p.get("installedBy") or "-"]
                    for p in plugins
                ],
                [
                    col.text("Plugin"), col.text("Package"), col.text("Version"), col.bool("Update"),
                    col.status("Status", PLUGIN_STATUS_TONES), col.text("Error"), col.datetime("Installed"),
                    col.text("By"),
                ],
                row_command=[f"admin plugins show {p['name']}" for p in plugins],
            )
            actions = [{"label": f"Update {p['name']}", "command": f"admin plugins update {p['name']}"}
                       for p in plugins if p.get("updateAvailable")]
            for p in plugins:
                if p["status"] != "needs-configuration":
                    continue
                out.callout("warning", needs_configuration_text(p["name"], p.get("settings"), p.get("missing")),
                            title=f"{p['name']} needs configuration")
                if p.get("settings"):
                    actions.append({"label": f"Configure {p['name']}", "command": f"config get {p['settings']}"})
            waiting = [p for p in plugins if p["status"] in ("pending", "removed")]
            if waiting:
                out.callout("warning", f"{', '.join(p['name'] for p in waiting)}: {RESTART_TEXT}", title=RESTART_TITLE)
                if self._can_restart:
                    actions.append(dict(RESTART_ACTION))
            write_actions(out, actions)

        return await store_call(out, run)


#: Tones of the plan's actions.
PLAN_ACTION_TONES = {
    "install": "info",
    "update": "info",
    "remove": "warning",
    "keep": "success",
    "capability": "muted",
    "optional": "muted",
    "requires it": "warning",
    "conflict": "error",
}


def plan_rows(plan: dict[str, Any], from_version: Optional[str] = None) -> list[list[Any]]:
    """The rows of the plan table Plugin, Action (status), Version, From, Detail: the plugin first, then what comes with it
    (the command writes them, the ``plugins_*`` tools' previews show them)."""
    rows: list[list[Any]] = [[plan["plugin"]["name"], plan["action"], plan["plugin"].get("version"), from_version or "", ""]]
    for i in plan.get("install") or []:
        rows.append([i["name"], "install", i.get("version"), "", f"required by {', '.join(i.get('requiredBy') or [])} ({i.get('range')})"])
    for u in plan.get("update") or []:
        rows.append([u["name"], "update", u.get("version"), u.get("from") or "", f"required by {', '.join(u.get('requiredBy') or [])} ({u.get('range')})"])
    for s in plan.get("satisfied") or []:
        source = "plugin store" if s.get("source") == "marketplace" else s.get("source")
        rows.append([s["name"], "keep", s.get("version"), "", f"{s.get('range')}, {source}"])
    for c in plan.get("capabilities") or []:
        by = c.get("providedBy") or []
        rows.append([c["capability"], "capability", None, "", f"provided by {', '.join(by)}" if by else "nobody provides it"])
    for o in plan.get("optional") or []:
        rows.append([o["name"], "optional", o.get("version"), "", f"used ({o.get('range')})" if o.get("installed") else f"not installed ({o.get('range')})"])
    for d in plan.get("dependents") or []:
        rows.append([d["name"], "requires it", d.get("version"), "", d.get("range")])
    for c in plan.get("conflicts") or []:
        rows.append([c["id"], "conflict", c.get("found"), "", c.get("message")])
    return rows


def _write_plan(out: CliOutput, plan: dict[str, Any], from_version: Optional[str] = None) -> None:
    """The plan as a table Plugin, Action (status), Version, From, Detail: the plugin first, then what comes with it."""
    out.table(plan_rows(plan, from_version), [col.text("Plugin"), col.status("Action", PLAN_ACTION_TONES), col.text("Version"), col.text("From"),
                     col.text("Detail")])


def _plan_involves_others(plan: dict[str, Any]) -> bool:
    """Whether the plan does more than the change asked for (other plugins installed, updated, kept, affected)."""
    return any(plan.get(k) for k in ("install", "update", "satisfied", "capabilities", "optional", "dependents", "conflicts"))


def plan_problems(plan: dict[str, Any]) -> str:
    """One line per conflict, or the dependents of a removal."""
    if plan.get("conflicts"):
        return "\n".join(c.get("message") or "" for c in plan["conflicts"])
    if plan.get("dependents"):
        names = ", ".join(f"{d['name']} ({d.get('range')})" for d in plan["dependents"])
        return f"Installed plugins require it: {names}; --force removes it anyway."
    return "The plugin store refuses it."


def _installed_version(marketplace: ServerPluginMarketplace, name: str) -> Optional[str]:
    return next((r.get("version") for r in marketplace.installed_records() if r.get("name") == name), None)


async def _preview(
    out: CliOutput, command: CliProcessCommand, marketplace: ServerPluginMarketplace, action: str, name: str,
    version: Optional[str],
) -> tuple[Optional[dict[str, Any]], Optional[int]]:
    """The plan before a change: ``(plan, None)``, ``(None, None)`` when it cannot be read (the change itself then says
    why). ``--dry-run``: the plan table and a callout, ``(None, exit code)``."""
    if arg_flag(command, "dry-run"):
        async def dry() -> int:
            plan = await marketplace.plan(action, name, version)
            if (command.args or {}).get("json"):
                out.text(json_text(plan))
                return 0 if plan.get("ok") else 1
            from_version = _installed_version(marketplace, plan["plugin"]["name"]) if plan.get("action") == "update" else None
            _write_plan(out, plan, from_version)
            if plan.get("ok"):
                out.callout("info", "Nothing was changed (--dry-run).", title="The plan can be carried out")
                return 0
            out.callout("danger", plan_problems(plan), title="The plan cannot be carried out as is")
            return 1

        return None, await store_call(out, dry)
    try:
        return await marketplace.plan(action, name, version), None
    except ConsoleMarketplaceError:
        return None, None


class AdminServerPluginsInstallProcessor(CliCommandProcessor):
    command = "install"
    description = "Installs a server plugin from the plugin store (this server's package, the newest compatible version or name@version) with the plugins it requires; runs after a restart"
    accepts_value = True
    value_required = True
    required_permissions = [PLUGINS_INSTALL_PERMISSION]
    parameters = [
        CliCommandParameterDescriptor("no-deps", "Install the plugin alone, not the plugins it requires (it waits for them)", False, "boolean"),
        _DRY_RUN,
        yes_param("Install"),
        JSON_PARAM,
    ]
    examples = [
        CliCommandExample("admin plugins install weather", "The newest compatible version"),
        CliCommandExample("admin plugins install jobs@1.0.0b31", "A given version"),
        CliCommandExample("admin plugins install store --dry-run", "What would be installed with it"),
        CliCommandExample("admin plugins install store --no-deps", "Without the plugins it requires"),
    ]

    def __init__(self, marketplace: ServerPluginMarketplace, can_restart: bool = True) -> None:
        self._marketplace = marketplace
        self._can_restart = can_restart

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Output v2: the plan table when other plugins come with it; the confirm ``Install <name> <version>[ with <n>
        other plugin(s)]?`` (default yes); a progress done with ``Installed ...`` (failed with the refusal); info lines
        for what came with it; the restart callout and action."""
        words = get_positionals(command)
        if len(words) != 1:
            out.error("Error: name one plugin: admin plugins install <name>[@version]")
            return 1
        name, version = _spec(words[0])
        deps = (command.args or {}).get("deps")
        no_deps = arg_flag(command, "no-deps") or deps is False or deps == "false"
        plan: Optional[dict[str, Any]] = None
        if not no_deps:
            plan, code = await _preview(out, command, self._marketplace, "install", name, version)
            if code is not None:
                return code
        elif arg_flag(command, "dry-run"):
            out.info("Installed alone (--no-deps): nothing else is installed with it. Nothing was changed (--dry-run).")
            return 0
        as_json = bool((command.args or {}).get("json"))
        if plan is not None and plan.get("ok"):
            if not as_json and _plan_involves_others(plan):
                _write_plan(out, plan)
            others = len(plan.get("install") or [])
            target = plan["plugin"].get("version")
            question = f"Install {plan['plugin']['name']}{' ' + target if target else ''}{f' with {others} other plugin(s)' if others else ''}?"
            if not await confirmed(out, command, question, default_yes=True):
                out.info("Not installed.")
                return 0
        r = await under_progress(
            out, f"Installing {words[0]} ...",
            lambda: self._marketplace.install_plugin(name, version, terminal_actor(), dependencies=not no_deps),
            lambda x: f"Installed {x['name']}: {x['package']}=={x['version']}.",
            hint=_conflict_hint, quiet=as_json,
        )
        if isinstance(r, int):
            return r
        if as_json:
            out.text(json_text(r))
            return 0
        _write_with_it(out, r)
        if no_deps and r.get("requires"):
            out.info(f"Not installed with it (--no-deps): {', '.join(r['requires'])}.")
        _write_needs(out, r)
        actions: list[dict[str, Any]] = []
        _write_restart(out, r, actions, self._can_restart)
        write_actions(out, actions)
        return 0


class AdminServerPluginsUpdateProcessor(CliCommandProcessor):
    command = "update"
    description = "Updates an installed server plugin to the newest compatible version (or name@version) with what it requires; refused when installed plugins need the current version, unless --force; runs after a restart"
    accepts_value = True
    value_required = True
    required_permissions = [PLUGINS_INSTALL_PERMISSION]
    parameters = [_force_param("Update it"), _DRY_RUN, yes_param("Update"), JSON_PARAM]
    examples = [
        CliCommandExample("admin plugins update weather", "To the newest compatible version"),
        CliCommandExample("admin plugins update store --dry-run", "What would be updated with it"),
    ]

    def __init__(self, marketplace: ServerPluginMarketplace, can_restart: bool = True) -> None:
        self._marketplace = marketplace
        self._can_restart = can_restart

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Output v2: the plan table when other plugins are involved; the confirm ``Update <name> from <a> to <b>[ with
        <n> other plugin(s)]?`` (default yes) when it changes anything; a progress done with ``Updated ...``; the
        restart callout and action. Already current: the progress line only."""
        words = get_positionals(command)
        if len(words) != 1:
            out.error("Error: name one plugin: admin plugins update <name>[@version]")
            return 1
        name, version = _spec(words[0])
        force = arg_flag(command, "force")
        plan, code = await _preview(out, command, self._marketplace, "update", name, version)
        if code is not None:
            return code
        as_json = bool((command.args or {}).get("json"))
        current = _installed_version(self._marketplace, plan["plugin"]["name"]) if plan is not None else None
        if plan is not None and plan["plugin"].get("version") != current and (plan.get("ok") or force):
            if not as_json and _plan_involves_others(plan):
                _write_plan(out, plan, current)
            others = len(plan.get("install") or []) + len(plan.get("update") or [])
            question = (
                f"Update {plan['plugin']['name']} from {current} to {plan['plugin'].get('version')}"
                f"{f' with {others} other plugin(s)' if others else ''}?"
            )
            if not await confirmed(out, command, question, default_yes=True):
                out.info("Not updated.")
                return 0
        r = await under_progress(
            out, f"Updating {words[0]} ...",
            lambda: self._marketplace.update_plugin(name, version, terminal_actor(), force=force),
            lambda x: (
                f"{x['name']} is already at {x['version']}." if x.get("changed") is False
                else f"Updated {x['name']} from {x.get('previousVersion')} to {x['version']}."
            ),
            quiet=as_json,
        )
        if isinstance(r, int):
            return r
        if as_json:
            out.text(json_text(r))
            return 0
        if r.get("changed") is False:
            return 0
        _write_with_it(out, r)
        _write_needs(out, r)
        actions: list[dict[str, Any]] = []
        _write_restart(out, r, actions, self._can_restart)
        write_actions(out, actions)
        return 0


class AdminServerPluginsRemoveProcessor(CliCommandProcessor):
    command = "remove"
    destructive = True
    aliases = ["uninstall"]
    description = "Removes a server plugin installed from the plugin store after a confirm (--yes skips it; refused while installed plugins require it, unless --force); it runs until a restart"
    accepts_value = True
    value_required = True
    required_permissions = [PLUGINS_INSTALL_PERMISSION]
    parameters = [_force_param("Remove it (and do not ask)"), _DRY_RUN, yes_param("Remove"), JSON_PARAM]
    examples = [
        CliCommandExample("admin plugins remove weather", "Asks, then removes it"),
        CliCommandExample("admin plugins remove contacts --dry-run", "Which installed plugins require it"),
        CliCommandExample("admin plugins remove weather --yes", "Without asking"),
    ]

    def __init__(self, marketplace: ServerPluginMarketplace, can_restart: bool = True) -> None:
        self._marketplace = marketplace
        self._can_restart = can_restart

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Output v2: the plan table when installed plugins require it; the confirm ``Remove the server plugin <name>
        <version>?`` (flag ``yes``, also ``-y`` and ``--force``; no default) when the removal can be done; the result
        line; the restart callout and action."""
        words = get_positionals(command)
        if len(words) != 1:
            out.error("Error: name one plugin: admin plugins remove <name>")
            return 1
        force = arg_flag(command, "force")
        plan, code = await _preview(out, command, self._marketplace, "remove", words[0], None)
        if code is not None:
            return code
        as_json = bool((command.args or {}).get("json"))
        if plan is not None and (plan.get("ok") or force):
            if not as_json and _plan_involves_others(plan):
                _write_plan(out, plan)
            target = plan["plugin"].get("version")
            question = f"Remove the server plugin {plan['plugin']['name']}{' ' + target if target else ''}?"
            if not await confirmed(out, command, question, also_yes=["force"]):
                out.info("Not removed.")
                return 0

        async def run() -> None:
            r = await self._marketplace.remove_plugin(words[0], terminal_actor(), force=force)
            if as_json:
                return out.text(json_text(r))
            out.success(f"Removed {r['name']} ({r['package']}=={r['version']}).")
            actions: list[dict[str, Any]] = []
            _write_restart(out, r, actions, self._can_restart)
            write_actions(out, actions)

        return await store_call(out, run)


def server_plugin_processors(marketplace: ServerPluginMarketplace, can_restart: bool = True) -> list[ICliCommandProcessor]:
    """``admin plugins search|info|installed|install|update|remove``."""
    return [
        AdminServerPluginsSearchProcessor(marketplace),
        AdminServerPluginsInfoProcessor(marketplace),
        AdminServerPluginsInstalledProcessor(marketplace, can_restart),
        AdminServerPluginsInstallProcessor(marketplace, can_restart),
        AdminServerPluginsUpdateProcessor(marketplace, can_restart),
        AdminServerPluginsRemoveProcessor(marketplace, can_restart),
    ]
