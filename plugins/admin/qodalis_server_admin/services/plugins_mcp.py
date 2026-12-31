"""The plugin tools of the admin plugin: ``plugins_search``, ``plugins_info``, ``plugins_installed``, ``plugins_plan`` (read), ``plugins_install``,
``plugins_update``, ``plugins_settings_set`` (change), ``plugins_remove`` (destructive) and ``plugins_settings_get`` (read).

Each calls the service the ``admin plugins`` command uses; the changes have a preview that shows the plan and installs nothing.  A secret setting is read
as ``{secret, set}`` and written only with a ``secret://`` reference.  Ported from the Node ``mcp-plugins.ts``."""

from __future__ import annotations

import json
import re
from typing import Any, Awaitable, Callable, Optional

from qodalis_server_abstractions.config import QdConfigError
from qodalis_server_abstractions.secrets import QD_SECRET_REFERENCE_PREFIX, is_secret_reference

from ..commands.admin_output import terminal_actor
from ..commands.admin_server_plugins_command import plan_problems, plan_rows, server_store_status
from .console_marketplace import ConsoleMarketplaceError
from .server_plugin_marketplace import PLUGINS_INSTALL_PERMISSION, SERVER_PLUGIN_PLATFORM, ServerPluginMarketplace

ADMIN_ACCESS = "admin:access"
RESTART_TEXT = "Restart the server to apply it: it runs after a restart."
RESTART_TITLE = "Restart required"
SECRET_MESSAGE = "is a secret: pass a secret:// reference to a secret of the vault (for example secret://db-password), never the value"
AI_SETTINGS = re.compile(r"^ai(-.+)?$", re.IGNORECASE)

Refuse = Callable[[list[str]], Optional[str]]


def anonymous_refusal_of(builder: Any) -> Refuse:
    """The server's rule for a call with no caller (``builder.anonymous_admin_allowed``: ``allow_anonymous_admin``, or a server that asks for sign-in).
    A host that does not provide it gets the strict one: a call with no caller is refused, so the tools that change the server never run anonymously by default."""
    from qodalis_server import get_qd_caller
    from qodalis_server.security import anonymous_admin_refused

    allowed = getattr(builder, "anonymous_admin_allowed", None)

    def refuse(permissions: list[str]) -> Optional[str]:
        if get_qd_caller() is not None:
            return None
        if callable(allowed) and allowed():
            return None
        return anonymous_admin_refused(", ".join(permissions))

    if callable(allowed):
        return refuse
    return lambda permissions: None if get_qd_caller() is not None else (
        "sign-in required: this server does not provide the anonymous-admin rule, so a call needs a signed-in caller"
    )


def _schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


def _str(value: Any) -> Optional[str]:
    return value.strip() if isinstance(value, str) and value.strip() != "" else None


def _done(structured: dict[str, Any], text: str, blocks: Optional[list[dict[str, Any]]] = None) -> Any:
    from qodalis_server.mcp import McpToolResult

    return McpToolResult(text=text, structured=json.loads(json.dumps(structured, default=str)), is_error=False, blocks=blocks)


def _error(text: str, structured: Optional[dict[str, Any]] = None) -> Any:
    from qodalis_server.mcp import McpToolResult

    return McpToolResult(text=text, structured=structured, is_error=True)


def _refusal(err: ConsoleMarketplaceError) -> Any:
    return _error(err.message, {"error": err.message, "status": err.status, **(err.details or {})})


async def _guarded(fn: Callable[[], Awaitable[Any]]) -> Any:
    """Runs a store call: a refusal of the plugin store or of the install is an error result, anything else is raised."""
    try:
        return await fn()
    except ConsoleMarketplaceError as exc:
        return _refusal(exc)


def _callout(tone: str, value: str, title: Optional[str] = None) -> dict[str, Any]:
    return {"type": "callout", "tone": tone, **({"title": title} if title else {}), "value": value}


def _plan_blocks(plan: dict[str, Any], from_version: Optional[str], notes: list[str]) -> list[dict[str, Any]]:
    """The plan as a table block; a callout when it cannot be carried out, and one when the change needs a restart."""
    blocks: list[dict[str, Any]] = [
        {"type": "table", "headers": ["Plugin", "Action", "Version", "From", "Detail"], "rows": plan_rows(plan, from_version)},
        *(_callout("info", note) for note in notes),
    ]
    if not plan.get("ok"):
        blocks.append(_callout("danger", plan_problems(plan), "The plan cannot be carried out as is"))
    # A restart applies the change: not when the plan cannot be carried out, nor when an update changes nothing
    elif not (plan.get("action") == "update" and from_version == plan["plugin"].get("version")):
        blocks.append(_callout("warning", RESTART_TEXT, RESTART_TITLE))
    return blocks


def _entry_view(section: str, e: dict[str, Any]) -> dict[str, Any]:
    """A setting as the model sees it: a secret (or any sensitive setting) only says whether it is set, never its value."""
    base: dict[str, Any] = {"key": f"{section}.{e['key']}", "type": e.get("type")}
    if e.get("description"):
        base["description"] = e["description"]
    if e.get("mutable") is False:
        base["mutable"] = False
    if e.get("requiresRestart"):
        base["requiresRestart"] = True
    if e.get("type") == "secret" or e.get("sensitive"):
        return {**base, "secret": True, "set": e.get("isSet") is True, **({"secretRef": e["secretRef"]} if e.get("secretRef") else {})}
    value = e["value"] if e.get("value") is not None else e.get("default")
    return {**base, "value": value, "default": e.get("default"), **({"source": e["source"]} if e.get("source") else {})}


class PluginsMcpToolProvider:
    """The nine ``plugins_*`` tools.  ``refuse`` is the server's rule for anonymous callers on a server without sign-in (the one the commands and
    ``config_set`` apply); it is required, and fails closed (see :func:`anonymous_refusal_of`)."""

    name = "plugins"

    def __init__(self, marketplace: ServerPluginMarketplace, config: Any, refuse: Refuse) -> None:
        self.marketplace = marketplace
        self.config = config
        self.refuse = refuse

    def _installed_version(self, name: str) -> Optional[str]:
        return next((r.get("version") for r in self.marketplace.installed_records() if r.get("name") == name), None)

    async def _plan_of(self, action: str, args: dict[str, Any]) -> dict[str, Any]:
        return await self.marketplace.plan(action, _str(args.get("name")), None if action == "remove" else _str(args.get("version")))

    @staticmethod
    def _as_carried_out(action: str, args: dict[str, Any], plan: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        """The plan as the call will really carry it out: ``force`` turns the plugins an update or a removal breaks from a refusal into what will happen
        (named in a note, they wait for their dependencies); ``withDependencies: false`` leaves the required plugins out, and the note says which."""
        name = plan["plugin"]["name"]
        if action == "install" and args.get("withDependencies") is False:
            left = [*(f"{i['name']} {i['version']}" for i in [*plan.get("install", []), *plan.get("update", [])]),
                    *(c["id"] for c in plan.get("conflicts", []) if c.get("kind") != "dependent")]
            left = list(dict.fromkeys(left))
            note = (f"withDependencies is false: only {name} is installed{'; left out: ' + ', '.join(left) if left else ''}. "
                    "It shows needs-dependencies until the plugins it requires are there.")
            alone = {**plan, "ok": True, "install": [], "update": [], "satisfied": [], "capabilities": [], "optional": [], "conflicts": [], "dependents": []}
            return alone, [note]
        if action == "update" and args.get("force") is True:
            breaking = [c for c in plan.get("conflicts", []) if c.get("reason") == "breaks-dependent"]
            if not breaking:
                return plan, []
            rest = [c for c in plan["conflicts"] if c.get("reason") != "breaks-dependent"]
            return ({**plan, "conflicts": rest, "ok": not rest},
                    [f"force is true: {c.get('message')}; it is updated anyway and {c['id']} waits for its dependencies (needs-dependencies)." for c in breaking])
        if action == "remove" and args.get("force") is True and plan.get("dependents"):
            return ({**plan, "ok": True},
                    [f"force is true: {d['name']} requires {name} ({d.get('range')}); it is removed anyway and {d['name']} waits for its dependencies (needs-dependencies)."
                     for d in plan["dependents"]])
        return plan, []

    def _preview(self, action: str) -> Callable[[dict[str, Any], Any], Awaitable[dict[str, Any]]]:
        """A preview: the plan as blocks; a refusal of the store becomes a callout, nothing is installed."""
        async def preview(args: dict[str, Any], ctx: Any) -> dict[str, Any]:
            refused = self.refuse([PLUGINS_INSTALL_PERMISSION])
            if refused:
                return {"blocks": [_callout("danger", refused, "Not allowed")]}
            try:
                plan = await self._plan_of(action, args)
            except ConsoleMarketplaceError as exc:
                return {"blocks": [_callout("danger", exc.message, "The plugin store refuses it")]}
            plan, notes = self._as_carried_out(action, args, plan)
            from_version = self._installed_version(plan["plugin"]["name"]) if action == "update" else None
            return {"blocks": _plan_blocks(plan, from_version, notes)}
        return preview

    async def _settings_provider(self, plugin: str, ctx: Any) -> Optional[str]:
        """The config provider that holds a plugin's settings: the one it registered, else a provider named like it (plugins added in code)."""
        installed = next((p for p in await self.marketplace.installed() if p.get("name") == plugin), None)
        if installed is not None and installed.get("settings"):
            return installed["settings"]
        providers = await self.config.list(self._config_context(ctx))
        return next((p["id"] for p in providers if p.get("id") == plugin), None)

    @staticmethod
    def _config_context(ctx: Any) -> Any:
        from qodalis_server.config.config_command import config_context_of_auth

        return config_context_of_auth(getattr(ctx, "auth", None), "mcp")

    @staticmethod
    def _config_error(exc: QdConfigError) -> Any:
        body = exc.to_dict()
        return _error(json.dumps(body, ensure_ascii=False), body)

    def get_tools(self, context: Any) -> list[Any]:
        from qodalis_server.mcp import McpTool

        marketplace = self.marketplace
        read = [ADMIN_ACCESS]
        change = [ADMIN_ACCESS, PLUGINS_INSTALL_PERMISSION]
        name_arg = {"name": {"type": "string", "description": "The plugin: its name in the Plugin store (for example weather)"}}
        version_arg = {"version": {"type": "string", "description": "A version; the newest compatible one when left out"}}

        async def search(args: dict[str, Any], ctx: Any) -> Any:
            async def run() -> Any:
                result = await marketplace.search(_str(args.get("query")), page_size=50, platform=_str(args.get("platform")))
                items = []
                for p in result["items"]:
                    status, detail = server_store_status(p)
                    platform = p.get("platform") or {}
                    publisher = p.get("publisher") or {}
                    items.append({
                        "status": status, "detail": detail, "name": p["name"], "title": p.get("title") or p["name"], "package": platform.get("package"),
                        "latest": platform.get("latest"), "publisher": publisher.get("name"), "verified": bool(publisher.get("verified")),
                    })
                lines = "".join(f"\n{i['name']} {i['latest'] or ''} ({i['status']})" for i in items)
                return _done({"items": items, "total": result["total"]}, f"{len(items)} of {result['total']} plugin(s){lines}")
            return await _guarded(run)

        async def info(args: dict[str, Any], ctx: Any) -> Any:
            async def run() -> Any:
                p = await marketplace.details(str(args.get("name")))
                versions = [v for v in (p.get("versions") if isinstance(p.get("versions"), list) else []) if (v.get("platform") or SERVER_PLUGIN_PLATFORM) == SERVER_PLUGIN_PLATFORM]
                status, detail = server_store_status(p)
                platform = p.get("platform") or {}
                publisher = p.get("publisher") or {}
                details = {
                    "name": p["name"], "title": p.get("title") or p["name"], "description": p.get("description"), "status": status, "detail": detail,
                    "package": platform.get("package"), "latest": platform.get("latest"), "installed": p.get("installed"), "publisher": publisher.get("name"),
                    "verified": bool(publisher.get("verified")), "versions": versions,
                }
                text = f"{details['title']} ({details['name']}): {status}{', ' + detail if detail else ''}; latest {details['latest'] or 'none'}; {len(versions)} version(s)"
                return _done(details, text)
            return await _guarded(run)

        async def installed(args: dict[str, Any], ctx: Any) -> Any:
            async def run() -> Any:
                plugins = await marketplace.installed(check_updates=True)
                lines = "".join(f"\n{p['name']} {p['version']} ({p['status']}{', update available' if p.get('updateAvailable') else ''})" for p in plugins)
                return _done({"plugins": plugins}, f"{len(plugins)} plugin(s) installed{lines}")
            return await _guarded(run)

        async def plan_tool(args: dict[str, Any], ctx: Any) -> Any:
            async def run() -> Any:
                plan = await self._plan_of(str(args.get("action")), args)
                version = f" {plan['plugin']['version']}" if plan["plugin"].get("version") else ""
                text = (
                    f"{'Can be done' if plan['ok'] else 'Cannot be done as is'}: {plan['action']} {plan['plugin']['name']}{version}; {len(plan['install'])} to install, "
                    f"{len(plan['update'])} to update, {len(plan['dependents'])} dependent(s), {len(plan['conflicts'])} conflict(s)"
                    f"{'' if plan['ok'] else chr(10) + plan_problems(plan)}"
                )
                return _done(dict(plan), text)
            return await _guarded(run)

        def restart_blocks(r: dict[str, Any]) -> Optional[list[dict[str, Any]]]:
            return [_callout("warning", RESTART_TEXT, RESTART_TITLE)] if r.get("restartRequired") else None

        def restart_note(r: dict[str, Any]) -> str:
            return RESTART_TEXT if r.get("restartRequired") else "No restart needed."

        async def install(args: dict[str, Any], ctx: Any) -> Any:
            async def run() -> Any:
                refused = self.refuse([PLUGINS_INSTALL_PERMISSION])
                if refused:
                    return _error(refused)
                r = await marketplace.install_plugin(_str(args.get("name")), _str(args.get("version")), terminal_actor(), dependencies=args.get("withDependencies") is not False)
                with_it = [i for i in r.get("installed") or [] if i["name"] != r["name"]]
                also = f" with {', '.join(i['name'] + ' ' + i['version'] for i in with_it)}" if with_it else ""
                return _done(dict(r), f"Installed {r['name']} {r['version']}{also}. {restart_note(r)}", restart_blocks(r))
            return await _guarded(run)

        async def update(args: dict[str, Any], ctx: Any) -> Any:
            async def run() -> Any:
                refused = self.refuse([PLUGINS_INSTALL_PERMISSION])
                if refused:
                    return _error(refused)
                r = await marketplace.update_plugin(_str(args.get("name")), _str(args.get("version")), terminal_actor(), force=args.get("force") is True)
                if r.get("changed") is False:
                    return _done(dict(r), f"{r['name']} is already at {r['version']}.")
                return _done(dict(r), f"Updated {r['name']} from {r['previousVersion']} to {r['version']}. {restart_note(r)}", restart_blocks(r))
            return await _guarded(run)

        async def remove(args: dict[str, Any], ctx: Any) -> Any:
            async def run() -> Any:
                refused = self.refuse([PLUGINS_INSTALL_PERMISSION])
                if refused:
                    return _error(refused)
                r = await marketplace.remove_plugin(_str(args.get("name")), terminal_actor(), force=args.get("force") is True)
                return _done(dict(r), f"Removed {r['name']} ({r['package']}@{r['version']}). {restart_note(r)}", restart_blocks(r))
            return await _guarded(run)

        tools = [
            McpTool(
                name="plugins_search",
                description="Search the Plugin store's server plugins by words (this server's package, version, whether it can be installed); platform: this (default), all, node, python or dotnet",
                input_schema=_schema({"query": {"type": "string", "description": "Words to search for; empty lists plugins"}, "platform": {"type": "string", "description": "this (default), all, node, python or dotnet"}}, []),
                call=search, required_permissions=read, annotations={"readOnlyHint": True},
            ),
            McpTool(
                name="plugins_info",
                description="One server plugin of the Plugin store: this server's package, its versions with what each needs, the publisher, whether it is installed",
                input_schema=_schema(name_arg, ["name"]), call=info, required_permissions=read, annotations={"readOnlyHint": True},
            ),
            McpTool(
                name="plugins_installed",
                description="The server plugins installed from the Plugin store: package, version, status (loaded, pending restart, needs configuration, failed), whether an update is available. The plugins built into this server's code are not listed here: server_info names every loaded plugin.",
                input_schema=_schema({}, []), call=installed, required_permissions=read, annotations={"readOnlyHint": True},
            ),
            McpTool(
                name="plugins_plan",
                description="What installing, updating or removing a plugin does: the plugins installed or updated with it, those already there, the conflicts and the plugins that need it; changes nothing",
                input_schema=_schema({**name_arg, **version_arg, "action": {"type": "string", "enum": ["install", "update", "remove"], "description": "install, update or remove"}}, ["name", "action"]),
                call=plan_tool, required_permissions=read, annotations={"readOnlyHint": True},
            ),
            McpTool(
                name="plugins_install",
                description="Install a server plugin from the Plugin store with the plugins it requires (withDependencies false: alone); refused when the plan has conflicts; it runs after a restart. Show the plan to the person first (the preview)",
                input_schema=_schema({**name_arg, **version_arg, "withDependencies": {"type": "boolean", "default": True, "description": "Install the plugins it requires too (default true)"}}, ["name"]),
                call=install, required_permissions=change, annotations={"readOnlyHint": False, "destructiveHint": False},
                preview=self._preview("install"),
            ),
            McpTool(
                name="plugins_update",
                description="Update an installed server plugin to the newest compatible version (or version) with what it requires; refused when installed plugins need the current version, unless force; it runs after a restart",
                input_schema=_schema({**name_arg, **version_arg, "force": {"type": "boolean", "description": "Update even when installed plugins require the current version"}}, ["name"]),
                call=update, required_permissions=change, annotations={"readOnlyHint": False, "destructiveHint": False}, preview=self._preview("update"),
            ),
            McpTool(
                name="plugins_remove",
                description="Remove a server plugin installed from the Plugin store; refused while installed plugins require it, unless force; it runs until a restart. Cannot be undone",
                input_schema=_schema({**name_arg, "force": {"type": "boolean", "description": "Remove it even when installed plugins require it"}}, ["name"]),
                call=remove, required_permissions=change, annotations={"readOnlyHint": False, "destructiveHint": True}, preview=self._preview("remove"),
            ),
        ]
        if self.config is not None:
            tools += self._settings_tools(McpTool)
        return tools

    def _settings_tools(self, McpTool: Any) -> list[Any]:
        config = self.config

        async def settings_get(args: dict[str, Any], ctx: Any) -> Any:
            async def run() -> Any:
                plugin = str(args.get("plugin"))
                provider = await self._settings_provider(plugin, ctx)
                if not provider:
                    return _error(f"{plugin} has no settings (not installed, not loaded, or it registers none)")
                try:
                    view = await config.get(provider, self._config_context(ctx))
                except QdConfigError as exc:
                    return self._config_error(exc)
                sections = [s for s in view["sections"] if args.get("section") is None or s["id"] == args.get("section")]
                settings = [_entry_view(s["id"], e) for s in sections for e in s["entries"]]
                values = {s["key"]: ({"secret": True, "set": s["set"]} if s.get("secret") else s["value"]) for s in settings}

                def line(s: dict[str, Any]) -> str:
                    shown = ("(secret, set)" if s["set"] else "(secret, not set)") if s.get("secret") else json.dumps(s["value"])
                    return f"{s['key']} = {shown}"

                return _done({"plugin": plugin, "provider": provider, "values": values, "settings": settings}, f"{plugin}: {len(settings)} setting(s)\n" + "\n".join(line(s) for s in settings))
            return await _guarded(run)

        async def settings_set(args: dict[str, Any], ctx: Any) -> Any:
            async def run() -> Any:
                refused = self.refuse(["config:write"])
                if refused:
                    return _error(refused)
                plugin = str(args.get("plugin"))
                provider = await self._settings_provider(plugin, ctx)
                if not provider:
                    return _error(f"{plugin} has no settings (not installed, not loaded, or it registers none)")
                # The assistant's own settings: the provider the plugin resolves to counts, not only the name it was asked by
                if AI_SETTINGS.match(provider):
                    return _error("The assistant cannot change its own settings.")
                values = args.get("values") or {}
                context = self._config_context(ctx)
                try:
                    view = await config.get(provider, context)
                    by_section: dict[str, dict[str, Any]] = {}
                    problems: dict[str, str] = {}
                    for path, value in values.items():
                        dot = path.find(".")
                        section_id = path[:dot] if dot > 0 else (view["sections"][0]["id"] if len(view["sections"]) == 1 else None)
                        key = path[dot + 1:] if dot > 0 else path
                        section = next((s for s in view["sections"] if s["id"] == section_id), None)
                        entry = next((e for e in section["entries"] if e["key"] == key), None) if section else None
                        if section_id is None or entry is None:
                            problems[path] = f"unknown setting of {plugin}: write <section>.<key>"
                            continue
                        nxt = value
                        if entry.get("type") == "secret" or entry.get("sensitive"):
                            if value is None:
                                nxt = None
                            elif is_secret_reference(value):
                                nxt = {"secretRef": value[len(QD_SECRET_REFERENCE_PREFIX):]}
                            else:
                                problems[path] = f"{key} {SECRET_MESSAGE}"
                                continue
                        by_section.setdefault(section_id, {})[key] = nxt
                    if problems:
                        return _error("nothing changed: " + "; ".join(f"{k}: {m}" for k, m in problems.items()), {"errors": problems})
                    if not by_section:
                        return _error("nothing to change: values is empty")
                    changed: list[str] = []
                    restart = False
                    for section_id, changes in by_section.items():
                        result = await config.update(provider, section_id, {"changes": changes}, context)
                        changed += [f"{section_id}.{k}" for k in changes]
                        restart = restart or (isinstance(result, dict) and result.get("requiresRestart") is True)
                    structured: dict[str, Any] = {"plugin": plugin, "provider": provider, "changed": changed}
                    if restart:
                        structured["requiresRestart"] = True
                    return _done(structured, f"Changed {', '.join(changed)}{'. A restart is needed to apply it.' if restart else '.'}")
                except QdConfigError as exc:
                    return self._config_error(exc)
            return await _guarded(run)

        return [
            McpTool(
                name="plugins_settings_get",
                description="The settings of a plugin as <section>.<key>: value, default, type; a secret shows only { secret: true, set } and never its value",
                input_schema=_schema({"plugin": {"type": "string", "description": "The plugin (plugins_installed)"}, "section": {"type": "string", "description": "Only this section (optional)"}}, ["plugin"]),
                call=settings_get, required_permissions=[ADMIN_ACCESS, "config:read"], annotations={"readOnlyHint": True},
            ),
            McpTool(
                name="plugins_settings_set",
                description=(
                    "Change settings of a plugin: values maps <section>.<key> to the new value (null resets to the default). A secret setting takes only a secret:// "
                    "reference to a secret of the vault, never the value; answers per-key errors when invalid"
                ),
                input_schema=_schema({"plugin": {"type": "string", "description": "The plugin (plugins_installed)"}, "values": {"type": "object", "description": "<section>.<key> to the new value"}}, ["plugin", "values"]),
                call=settings_set, required_permissions=[ADMIN_ACCESS, "config:write"], annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True},
            ),
        ]
