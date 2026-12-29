"""``config``: the server's configuration from the terminal."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Optional

from qodalis_cli_server_abstractions import (
    CliCommandExample,
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliCommandRefusal,
    CliOutput,
    CliProcessCommand,
    ICliCommandProcessor,
    col,
    get_positionals,
)
from qodalis_cli_server_abstractions.config import (
    CliConfigCaller,
    CliConfigContext,
    CliConfigError,
    CliConfigPermissions,
    CliConfigStoreDescription,
    ICliConfigService,
    cli_config_context,
    describe_cli_config_store_line,
    describe_cli_config_store_name,
    parse_cli_config_input,
)

from ..security import auth_can
from ..services.cli_command_executor_service import command_auth

#: ``--expected-version``: the section version a change is based on.  Not
#: ``--version``: the web CLI answers that global flag itself (it prints the
#: command's version), so it would never reach the server; raw API callers
#: may still send it.
_EXPECTED_VERSION = CliCommandParameterDescriptor(
    "expected-version", "The section version the change is based on (refused when stale)", False, "string",
)


def _expected_version_of(command: CliProcessCommand) -> Optional[str]:
    args = command.args or {}
    value = args.get("expected-version", args.get("version"))
    return str(value) if value is not None and value is not True else None


def config_context_of_auth(auth: Any, via: str) -> CliConfigContext:
    """The config context of a server auth context (``None``: a server without authentication)."""
    if auth is None:
        return cli_config_context(None, via)
    user = getattr(auth, "user", None)
    caller = CliConfigCaller(
        user_id=getattr(user, "id", None) or getattr(auth, "user_id", None),
        user_name=getattr(user, "name", None) or getattr(auth, "user_name", None),
        permissions=tuple(getattr(auth, "permissions", None) or ()),
        groups=tuple(getattr(auth, "groups", None) or ()),
        token_id=getattr(auth, "token_id", None),
    )
    return cli_config_context(caller, via, has_permission=lambda p: auth_can(auth, p))


def _context() -> CliConfigContext:
    """The caller of the command (protected servers), as a config context."""
    return config_context_of_auth(command_auth.get(), "terminal")


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def format_config_value(entry: dict[str, Any]) -> str:
    """A value as printed: strings as they are, anything else as JSON; secrets as set / not set."""
    if entry.get("sensitive"):
        return "(set)" if entry.get("isSet") else "(not set)"
    value = entry.get("value")
    if value is None:
        return "(none)"
    return value if isinstance(value, str) else _json(value)


def _error_text(exc: BaseException) -> str:
    if isinstance(exc, CliConfigError):
        version = f" (current version {exc.version})" if exc.version is not None else ""
        lines = [f"Error: {exc.message}{version}"]
        lines.extend(f"  {key}: {message}" for key, message in (exc.errors or {}).items())
        text = "\n".join(lines)
        # Sign-in required / missing permission: exit code 1, as on Node
        return CliCommandRefusal(text) if exc.status == 403 else text
    return f"Error: {exc}"


async def _resolve_path(service: ICliConfigService, path: str) -> tuple[dict, Optional[dict], Optional[str]]:
    """Resolves ``provider[.section[.key]]``: the provider id has no dots; the
    section is the longest section id the rest starts with (ids and keys may
    contain dots)."""
    provider_id, _, rest = path.partition(".")
    provider = await service.get(provider_id, _context())
    if not rest:
        return provider, None, None
    candidates = [s for s in provider["sections"] if rest == s["id"] or rest.startswith(s["id"] + ".")]
    if not candidates:
        raise ValueError(f"unknown config section: {provider_id}.{rest}")
    section = max(candidates, key=lambda s: len(s["id"]))
    key = rest[len(section["id"]) + 1:] if len(rest) > len(section["id"]) else None
    return provider, section, key or None


def _section_title(provider: str, section: dict) -> str:
    """A section's title: ``cors.cors  CORS  (version 3)``, ``(read-only)`` without a version."""
    title = f"  {section['title']}" if section["title"] != section["id"] else ""
    version = f"  (version {section['version']})" if section["version"] is not None else "  (read-only)"
    return f"{provider}.{section['id']}{title}{version}"


def _write_section(out: CliOutput, provider: str, section: dict) -> None:
    """A section as a panel: a table Key, Value, Type, Source, Mutable (bool), Restart (bool); ``(no settings)``
    when empty."""

    def build(inner: CliOutput) -> None:
        if not section["entries"]:
            inner.text("(no settings)")
            return
        inner.table(
            [[e["key"], format_config_value(e), e["type"], e["source"], bool(e["mutable"]), bool(e["requiresRestart"])]
             for e in section["entries"]],
            [col.code("Key"), col.text("Value"), col.text("Type"), col.text("Source"), col.bool("Mutable"),
             col.bool("Restart")],
            row_command=[f"config get {provider}.{section['id']}.{e['key']}" for e in section["entries"]],
        )

    out.panel(_section_title(provider, section), build)


def _fmt_number(n: Any) -> str:
    return str(int(n)) if isinstance(n, float) and n.is_integer() else str(n)


def _write_entry(out: CliOutput, provider: str, section: dict, e: dict) -> None:
    """One setting: a heading (its path), a typed key-value, the action Reset when it can change."""
    path = f"{provider}.{section['id']}.{e['key']}"
    out.heading(path, icon="key" if e.get("sensitive") else None)
    v = e.get("validation") or {}
    rules = [
        "required" if v.get("required") else "",
        f"min {_fmt_number(v['min'])}" if v.get("min") is not None else "",
        f"max {_fmt_number(v['max'])}" if v.get("max") is not None else "",
        f"pattern {v['pattern']}" if v.get("pattern") is not None else "",
        f"one of {', '.join(v['options'])}" if v.get("options") else "",
    ]
    rules = [r for r in rules if r]
    entries: list[dict[str, Any]] = [{"key": "Label", "value": e["label"]}]
    if e["description"]:
        entries.append({"key": "Description", "value": e["description"]})
    entries.append({"key": "Type", "value": e["type"]})
    entries.append({"key": "Value", "value": format_config_value(e)})
    if not e["sensitive"]:
        entries.append({"key": "Default", "value": format_config_value({"value": e["default"], "sensitive": False})})
    entries.append({"key": "Source", "value": e["source"]})
    entries.append({"key": "Origin", "value": e.get("origin") or "default"})
    entries.append({"key": "Mutable", "value": bool(e["mutable"]), "type": "bool"})
    entries.append({"key": "Restart required", "value": bool(e["requiresRestart"]), "type": "bool"})
    if rules:
        entries.append({"key": "Validation", "value": "; ".join(rules)})
    if section["version"] is not None:
        entries.append({"key": "Version", "value": section["version"]})
    out.key_value(entries)
    if e["mutable"] and section["version"] is not None:
        out.actions([{"label": "Reset", "command": f"config reset {path}"}])


def _write_error(out: CliOutput, exc: BaseException | str) -> int:
    """A config error as one error text (exit code 1)."""
    out.error(exc if isinstance(exc, str) else str(_error_text(exc)))
    return 1


class _ConfigSubcommand(CliCommandProcessor):
    value_required: Optional[bool] = True

    def __init__(self, service: ICliConfigService) -> None:
        self.service = service


class ConfigListProcessor(_ConfigSubcommand):
    command = "list"
    description = "Lists the config providers, the store each saves changes to, and their sections"
    value_required = None
    required_permissions = [CliConfigPermissions.READ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Output v2: a key-value Default store, then a table Provider, Title, Section, Settings (number), Version,
        Writable (bool), Store, From; one row per section (a provider without sections has one row), each opening
        ``config get``."""
        try:
            providers = await self.service.list(_context())
            out.key_value([{"key": "Default store",
                            "value": describe_cli_config_store_line(self.service.describe_default_store())}])
            if not providers:
                out.info("No config providers.")
                return 0
            rows: list[list[Any]] = []
            commands: list[str] = []
            for p in providers:
                store = p.get("store")
                store_name = describe_cli_config_store_name(CliConfigStoreDescription(**store)) if store else ""
                sources = (p.get("storage") or {}).get("sources") or []
                for s in p["sections"] or [None]:
                    rows.append([
                        p["id"], p["title"], s["id"] if s else "", len(s["entries"]) if s else None,
                        str(s["version"]) if s and s["version"] is not None else "", bool(p["writable"]),
                        store_name, ", ".join(sources),
                    ])
                    commands.append(f"config get {p['id']}.{s['id']}" if s else f"config get {p['id']}")
            out.table(
                rows,
                [col.text("Provider"), col.text("Title"), col.text("Section"), col.number("Settings"),
                 col.text("Version"), col.bool("Writable"), col.text("Store"), col.text("From")],
                row_command=commands,
            )
            return 0
        except Exception as exc:  # noqa: BLE001 - printed to the terminal
            return _write_error(out, exc)


class ConfigGetProcessor(_ConfigSubcommand):
    command = "get"
    description = "Shows a provider, a section or one setting: config get <provider>[.<section>[.<key>]]"
    required_permissions = [CliConfigPermissions.READ]
    examples = [
        CliCommandExample("config get cors", "Every section of the cors provider"),
        CliCommandExample("config get cors.cors.allowedOrigins", "One setting with its default, source and rules"),
    ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Output v2: a provider: a heading (id and title), its description, a panel per section; a section: its
        panel; a setting: a heading, a typed key-value and the action Reset."""
        try:
            positionals = get_positionals(command)
            if not positionals:
                return _write_error(out, "Error: usage: config get <provider>[.<section>[.<key>]]")
            provider, section, key = await _resolve_path(self.service, positionals[0])
            if section is None:
                out.heading(f"{provider['id']}  {provider['title']}")
                if provider["description"]:
                    out.text(provider["description"])
                for s in provider["sections"]:
                    _write_section(out, provider["id"], s)
                return 0
            if key is None:
                _write_section(out, provider["id"], section)
                return 0
            entry = next((e for e in section["entries"] if e["key"] == key), None)
            if entry is None:
                return _write_error(out, f"Error: unknown setting: {provider['id']}.{section['id']}.{key}")
            _write_entry(out, provider["id"], section, entry)
            return 0
        except Exception as exc:  # noqa: BLE001
            return _write_error(out, exc)


def _write_changed(out: CliOutput, verb: str, provider: str, section: str, key: str, result: dict, shown: str) -> int:
    """A success text, and a callout warning when the change needs a restart."""
    out.success(f"{verb} {provider}.{section}.{key}{f' = {shown}' if shown else ''} (version {result['version']})")
    if result["requiresRestart"]:
        out.callout("warning", "Restart the server for the change to take effect.")
    return 0


class ConfigSetProcessor(_ConfigSubcommand):
    command = "set"
    description = "Changes a setting: config set <provider>.<section>.<key> <value> [--expected-version v]"
    required_permissions = [CliConfigPermissions.WRITE]
    parameters = [_EXPECTED_VERSION]
    examples = [
        CliCommandExample(
            "config set cors.cors.allowedOrigins https://app.example.com,http://localhost:*",
            "A list: comma-separated or a JSON array",
        ),
        CliCommandExample(
            "config set mcp.mcp.readOnly true --expected-version 3", "Refused when the section changed since version 3",
        ),
        CliCommandExample('config set custom.custom.motd "Hello there"', "A free key of the custom provider"),
    ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Output v2: a success text, and a callout warning when the change needs a restart."""
        try:
            positionals = get_positionals(command)
            if len(positionals) < 2:
                return _write_error(out, "Error: usage: config set <provider>.<section>.<key> <value> [--expected-version v]")
            provider, section, key = await _resolve_path(self.service, positionals[0])
            if section is None or key is None:
                return _write_error(out, "Error: name a setting: <provider>.<section>.<key>")
            text = " ".join(positionals[1:])
            entry = next((e for e in section["entries"] if e["key"] == key), None)
            try:
                if entry is not None:
                    value = parse_cli_config_input(entry["type"], text)
                else:
                    # A new key of a free section: JSON when it parses (numbers, booleans, lists), else the text
                    try:
                        value = json.loads(text)
                    except ValueError:
                        value = text
            except ValueError as exc:
                return _write_error(out, f"Error: validation failed\n  {key}: {exc}")
            request: dict[str, Any] = {"changes": {key: value}}
            version = _expected_version_of(command)
            if version:
                request["version"] = version
            result = await self.service.update(provider["id"], section["id"], request, _context())
            updated = next((e for e in result["section"]["entries"] if e["key"] == key), None)
            shown = format_config_value(updated) if updated is not None else ""
            return _write_changed(out, "Updated", provider["id"], section["id"], key, result, shown)
        except Exception as exc:  # noqa: BLE001
            return _write_error(out, exc)


class ConfigResetProcessor(_ConfigSubcommand):
    command = "reset"
    description = (
        "Resets a setting to its default (clears a secret, removes a free key): config reset <provider>.<section>.<key>"
    )
    required_permissions = [CliConfigPermissions.WRITE]
    parameters = [_EXPECTED_VERSION]
    examples = [
        CliCommandExample("config reset cors.cors.allowedOrigins", "Back to the origins the server was started with"),
    ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Output v2: a success text, and a callout warning when the change needs a restart."""
        try:
            positionals = get_positionals(command)
            if not positionals:
                return _write_error(out, "Error: usage: config reset <provider>.<section>.<key>")
            provider, section, key = await _resolve_path(self.service, positionals[0])
            if section is None or key is None:
                return _write_error(out, "Error: name a setting: <provider>.<section>.<key>")
            request: dict[str, Any] = {"changes": {key: None}}
            version = _expected_version_of(command)
            if version:
                request["version"] = version
            result = await self.service.update(provider["id"], section["id"], request, _context())
            updated = next((e for e in result["section"]["entries"] if e["key"] == key), None)
            shown = format_config_value(updated) if updated is not None else ""
            return _write_changed(out, "Reset", provider["id"], section["id"], key, result, shown)
        except Exception as exc:  # noqa: BLE001
            return _write_error(out, exc)


class CliConfigCommandProcessor(CliCommandProcessor):
    """``config``: the server's configuration from the terminal.  ``list``,
    ``get <provider>[.<section>[.<key>]]``, ``set <provider>.<section>.<key>
    <value> [--expected-version v]``, ``reset <provider>.<section>.<key>``.
    ``config:read`` for the command, ``config:write`` for set and reset;
    secrets are accepted, never printed."""

    command = "config"
    description = "The server's configuration: list providers, show, change and reset settings"
    module = "config"
    icon = "⚙️"
    required_permissions = [CliConfigPermissions.READ]

    def __init__(self, service: ICliConfigService) -> None:
        self.service = service
        self._list = ConfigListProcessor(service)
        self._processors: list[ICliCommandProcessor] = [
            self._list, ConfigGetProcessor(service), ConfigSetProcessor(service), ConfigResetProcessor(service),
        ]

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return self._processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return await self._list.handle_output(command, out)
