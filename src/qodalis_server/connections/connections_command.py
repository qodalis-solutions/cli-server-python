"""``connections``: list, show, add, set, rm, test, default and types.  Each sub-command needs the permission of its API route and no output carries a
secret value.  A secret field comes with ``--set key=value`` or, in an interactive terminal, ``--ask key`` (no echo)."""

from __future__ import annotations

import re
from typing import Any, Callable, Optional

from qodalis_server_abstractions import (
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliOutput,
    CliProcessCommand,
    CliPromptUnavailableError,
    QdSecretError,
    ICliCommandProcessor,
    col,
    get_positionals,
    is_secret_reference,
    secret_reference_name,
)
from qodalis_server_abstractions.config import QD_CONNECTION_NAME_PATTERN, has_qd_permission
from qodalis_server_abstractions.connections import QdConnectionError, QdConnectionInput

from ..secrets.secret_access import SecretPerson
from ..services.cli_command_executor_service import get_qd_caller
from .connections_controller import CONNECTIONS_READ, CONNECTIONS_WRITE, QdConnectionsApiOptions, connection_audit_entry

_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _fail(out: CliOutput, message: str) -> int:
    out.error(f"Error: {message}")
    return 1


def _text(command: CliProcessCommand, name: str) -> Optional[str]:
    value = (command.args or {}).get(name)
    return value if isinstance(value, str) and value else None


def _printable(value: Any) -> str:
    return _CONTROL.sub(" ", str("" if value is None else value))


def _holds(permission: str) -> bool:
    caller = get_qd_caller()
    return caller is None or has_qd_permission(caller.permissions, permission)


async def _audit(options: QdConnectionsApiOptions, event: str, details: str) -> None:
    if options.audit is None:
        return
    caller = get_qd_caller()
    try:
        await options.audit(connection_audit_entry(event, getattr(caller, "user_name", None) or "anonymous", details))
    except Exception:  # noqa: BLE001 - a failing audit store never fails the change
        pass


_NAME = CliCommandParameterDescriptor("name", "The connection name", True, "string")
_SET = CliCommandParameterDescriptor("set", "A field: key=value (repeat it); secret://<name> points a secret field at a shared secret; key= clears the field", False, "string")
_ASK = CliCommandParameterDescriptor("ask", "A secret field to ask for without echo (repeat it)", False, "string")


def _person_of(options: QdConnectionsApiOptions) -> Optional[SecretPerson]:
    """The caller of the command as the rules of the vault judge them (without the option: the CLI caller, an administrator)."""
    return options.person_of() if options.person_of is not None else None


def _service_error(out: CliOutput, err: BaseException) -> int:
    """The error of the service as one line."""
    return _fail(out, _printable(err))


def _set_pairs(command: CliProcessCommand) -> Any:
    """The ``[(key, value)]`` of a repeated ``--set key=value`` (one text or a list), or an error text."""
    raw = (command.args or {}).get("set")
    # ``--set a=1 --set b=2`` may arrive as a list; a terminal that keeps only the last ``--set`` still gets the rest as words after it (``--set a=1 b=2``)
    extra = [w for w in get_positionals(command)[1:] if "=" in w]
    items = [*(raw if isinstance(raw, list) else [raw] if isinstance(raw, str) else []), *extra]
    pairs: list[tuple[str, str]] = []
    for item in items:
        text = str(item)
        at = text.find("=")
        if at < 1:
            return f"{_printable(text)} is not key=value"
        pairs.append((text[:at], text[at + 1:]))
    return pairs


def _field_value(descriptor: Any, key: str, raw: str) -> Any:
    """A typed value of a field from the text of ``--set key=value`` (``secret://name`` points a secret field at a shared secret; empty clears)."""
    f = next((x for x in descriptor.fields if x.key == key), None) if descriptor is not None else None
    if raw == "":
        return None
    if f is not None and f.type == "secret" and is_secret_reference(raw):
        return {"secretRef": secret_reference_name(raw)}
    if f is not None and f.type == "number":
        try:
            n = float(raw)
        except ValueError:
            return raw
        return int(n) if n.is_integer() else n
    if f is not None and f.type == "boolean":
        return True if raw == "true" else False if raw == "false" else raw
    return raw


def _asks_of(command: CliProcessCommand) -> list[str]:
    raw = (command.args or {}).get("ask")
    return [str(x) for x in (raw if isinstance(raw, list) else [raw] if isinstance(raw, str) else []) if x]


Service = Callable[[], Optional[QdConnectionsApiOptions]]


class _ConnectionsProcessor(CliCommandProcessor):
    def __init__(self, service: Service) -> None:
        self._service = service

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        options = self._service()
        if options is None:
            return _fail(out, "the connections service is not started yet")
        # A caller who is not signed in is refused what the routes refuse them (the admin permissions, unless the host allows anonymous administration)
        if get_qd_caller() is None and options.anonymous_can is not None:
            for permission in self.required_permissions or []:
                if not options.anonymous_can(permission):
                    return _fail(out, f"forbidden: missing permission {permission}")
        return await self.run(command, out, options)

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdConnectionsApiOptions) -> int:  # pragma: no cover - abstract
        raise NotImplementedError

    @staticmethod
    def name_of(command: CliProcessCommand, out: CliOutput, usage: str) -> Optional[str]:
        positionals = get_positionals(command)
        name = _text(command, "name") or (positionals[0] if positionals else None)
        if not name:
            _fail(out, f"usage: {usage}")
            return None
        if not QD_CONNECTION_NAME_PATTERN.match(name):
            _fail(out, f"{_printable(name)} is not a valid connection name")
            return None
        return name

    @staticmethod
    async def patch(command: CliProcessCommand, out: CliOutput, descriptor: Any, asks: list[str]) -> Optional[dict[str, Any]]:
        """The patch of ``--set`` pairs, with the secret fields named by ``--ask`` asked without echo when the terminal can."""
        pairs = _set_pairs(command)
        if isinstance(pairs, str):
            _fail(out, pairs)
            return None
        settings: dict[str, Any] = {}
        for key, raw in pairs:
            settings[key] = _field_value(descriptor, key, raw)
        for key in asks:
            f = next((x for x in descriptor.fields if x.key == key), None) if descriptor is not None else None
            if f is None or f.type != "secret":
                _fail(out, f"{_printable(key)} is not a secret field of this type")
                return None
            if not out.interactive:
                _fail(out, f"this terminal cannot ask for {_printable(key)}: pass --set {_printable(key)}=<value> (the terminal history keeps it)")
                return None
            value = await out.password(f.label or key)
            if value:
                settings[key] = value
        return settings


class ConnectionsListProcessor(_ConnectionsProcessor):
    command = "list"
    read_only = True
    description = "Lists the connections: name, type, kind, origin and which one is the default of its kind"
    required_permissions = [CONNECTIONS_READ]
    parameters = [CliCommandParameterDescriptor("kind", "Only this kind (sql, redis, ...)", False, "string")]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdConnectionsApiOptions) -> int:
        result = options.connections.list(kind=_text(command, "kind"))
        if not result["items"]:
            out.info("No connections.")
            return 0
        out.table(
            [
                [_printable(c.name), c.type, c.kind, c.origin, "default" if c.is_default else "", ("ok" if c.last_test.ok else "failed") if c.last_test else "", _printable(c.description or "")]
                for c in result["items"]
            ],
            [col.code("Name"), col.text("Type"), col.text("Kind"), col.text("Origin"), col.text("Default"), col.text("Last test"), col.text("Description")],
        )
        out.info(f"{result['total']} connection(s)")
        return 0


class ConnectionsShowProcessor(_ConnectionsProcessor):
    command = "show"
    read_only = True
    description = "Shows a connection and where it is used (never a secret value)"
    required_permissions = [CONNECTIONS_READ]
    parameters = [_NAME]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdConnectionsApiOptions) -> int:
        name = self.name_of(command, out, "connections show <name>")
        if not name:
            return 1
        c = options.connections.get(name)
        if c is None:
            return _fail(out, f"no connection {_printable(name)}")
        fields: dict[str, str] = {
            "Name": _printable(c.name), "Type": c.type, "Kind": c.kind, "Origin": c.origin, "Default": "yes" if c.is_default else "no", "Version": str(c.version),
        }
        for key, value in c.settings.items():
            fields[_printable(key)] = _printable(value if isinstance(value, str) else _json(value))
        for key, s in c.secrets.items():
            fields[_printable(key)] = (f"(shared secret {_printable(s['secretRef'])})" if s.get("secretRef") else "(set)") if s.get("isSet") else "(not set)"
        out.key_value(fields)
        uses = options.connections.used_by(name)
        if uses:
            out.info("Used by:")
            out.list([
                f"setting {u.provider}.{u.section}.{u.key}{' (needs a restart)' if u.requires_restart else ''}" if u.kind == "setting"
                else f"source {u.source}" if u.kind == "source" else f"plugin {u.plugin}"
                for u in uses
            ])
        return 0


def _json(value: Any) -> str:
    import json

    return json.dumps(value, separators=(",", ":"))


class ConnectionsAddProcessor(_ConnectionsProcessor):
    command = "add"
    description = "Creates a connection of a type (see `connections types`); the first of a kind becomes its default"
    required_permissions = [CONNECTIONS_WRITE]
    parameters = [
        _NAME,
        CliCommandParameterDescriptor("type", "The connection type (postgres, redis, ...)", True, "string"),
        CliCommandParameterDescriptor("description", "What the connection is for", False, "string"),
        _SET, _ASK,
        CliCommandParameterDescriptor("default", "Make it the default of its kind", False, "boolean"),
    ]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdConnectionsApiOptions) -> int:
        name = self.name_of(command, out, "connections add <name> --type <type> [--set key=value ...] [--default]")
        if not name:
            return 1
        type_ = _text(command, "type")
        if not type_:
            return _fail(out, "give --type <type> (see `connections types`)")
        descriptor = next((t for t in options.connections.types() if t.id == type_), None)
        try:
            settings = await self.patch(command, out, descriptor, _asks_of(command))
            if settings is None:
                return 1
            record = await options.connections.create(QdConnectionInput(
                name=name, type=type_, description=_text(command, "description"), settings=settings, default=(command.args or {}).get("default") is True,
            ), caller=_person_of(options))
        except (QdConnectionError, QdSecretError, CliPromptUnavailableError) as err:
            return _service_error(out, err)
        await _audit(options, "connections.create", record.name)
        out.success(f"Created {_printable(record.name)}{f' (the default {record.kind} connection)' if record.is_default else ''}.")
        return 0


class ConnectionsSetProcessor(_ConnectionsProcessor):
    command = "set"
    description = "Changes fields of a connection: a field left out stays, key= clears it"
    required_permissions = [CONNECTIONS_WRITE]
    parameters = [_NAME, CliCommandParameterDescriptor("description", "What the connection is for", False, "string"), _SET, _ASK]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdConnectionsApiOptions) -> int:
        name = self.name_of(command, out, "connections set <name> --set key=value ...")
        if not name:
            return 1
        current = options.connections.get(name)
        if current is None:
            return _fail(out, f"no connection {_printable(name)}")
        descriptor = next((t for t in options.connections.types() if t.id == current.type), None)
        try:
            settings = await self.patch(command, out, descriptor, _asks_of(command))
            if settings is None:
                return 1
            raw = (command.args or {}).get("description")
            description = raw if isinstance(raw, str) else None
            if not settings and description is None:
                return _fail(out, "nothing to change: give --set key=value")
            _, restart = await options.connections.update(name, settings, current.version, description=description, caller=_person_of(options))
        except (QdConnectionError, QdSecretError, CliPromptUnavailableError) as err:
            return _service_error(out, err)
        await _audit(options, "connections.update", name)
        out.success(f"Updated {_printable(name)}.")
        if restart:
            out.warning(f"{len(restart)} setting(s) that use it need a restart to take it.")
        return 0


class ConnectionsRmProcessor(_ConnectionsProcessor):
    command = "rm"
    destructive = True
    description = "Deletes a connection (refused while a setting or source uses it, unless --force)"
    required_permissions = [CONNECTIONS_WRITE]
    parameters = [_NAME, CliCommandParameterDescriptor("force", "Delete although it is used", False, "boolean")]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdConnectionsApiOptions) -> int:
        name = self.name_of(command, out, "connections rm <name> [--force]")
        if not name:
            return 1
        try:
            uses = len(options.connections.used_by(name))
            if not await options.connections.delete(name, force=(command.args or {}).get("force") is True):
                return _fail(out, f"no connection {_printable(name)}")
        except QdConnectionError as err:
            if err.code == "in_use":
                return _fail(out, f"{_printable(name)} is used by {len(err.used_by or [])} setting(s) or source(s): add --force to delete it anyway")
            return _service_error(out, err)
        await _audit(options, "connections.delete", f"{name} (forced, used by {uses})" if uses else name)
        out.success(f"Deleted {_printable(name)}.")
        return 0


class ConnectionsTestProcessor(_ConnectionsProcessor):
    command = "test"
    read_only = True
    description = "Tries a connection: with its plugin's driver, else only whether the host answers"
    required_permissions = [CONNECTIONS_WRITE]
    parameters = [_NAME]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdConnectionsApiOptions) -> int:
        name = self.name_of(command, out, "connections test <name>")
        if not name:
            return 1
        try:
            result = await options.connections.test(name)
        except (QdConnectionError, QdSecretError) as err:
            return _service_error(out, err)
        await _audit(options, "connections.test", name)
        detail = f"{' ' + _printable(result.message) if result.message else ''}{f' (server {_printable(result.server_version)})' if result.server_version else ''} [{result.latency_ms} ms]"
        if not result.ok:
            return _fail(out, f"{_printable(name)} failed:{detail}")
        if result.level == "reachable":
            out.warning(f"{_printable(name)} is reachable.{detail}")
        else:
            out.success(f"{_printable(name)} works.{detail}")
        return 0


class ConnectionsDefaultProcessor(_ConnectionsProcessor):
    command = "default"
    description = "Makes a connection the default of its kind"
    required_permissions = [CONNECTIONS_WRITE]
    parameters = [_NAME]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdConnectionsApiOptions) -> int:
        name = self.name_of(command, out, "connections default <name>")
        if not name:
            return 1
        try:
            await options.connections.set_default(name)
        except QdConnectionError as err:
            return _service_error(out, err)
        await _audit(options, "connections.default", name)
        record = options.connections.get(name)
        out.success(f"{_printable(name)} is the default {record.kind if record else ''} connection.")
        return 0


class ConnectionsTypesProcessor(_ConnectionsProcessor):
    command = "types"
    read_only = True
    description = "Lists the connection types and their fields (a field marked * is a secret)"
    required_permissions = [CONNECTIONS_READ]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdConnectionsApiOptions) -> int:
        out.table(
            [
                [
                    t.id, t.title, t.kind,
                    ", ".join(f"{f.key}{'*' if f.type == 'secret' else ''}{' (required)' if f.validation is not None and f.validation.required else ''}" for f in t.fields),
                    "yes" if options.connections.testable(t.id) else "host only",
                ]
                for t in options.connections.types()
            ],
            [col.code("Type"), col.text("Title"), col.text("Kind"), col.text("Fields"), col.text("Testable")],
        )
        return 0


class CliConnectionsCommandProcessor(CliCommandProcessor):
    command = "connections"
    description = "Connections to databases, Redis and other systems that settings and plugins pick by name"
    module = "connections"
    icon = "🔌"

    def __init__(self, options: Service) -> None:
        self._list = ConnectionsListProcessor(options)
        self._processors: list[ICliCommandProcessor] = [
            self._list, ConnectionsShowProcessor(options), ConnectionsAddProcessor(options), ConnectionsSetProcessor(options), ConnectionsRmProcessor(options),
            ConnectionsTestProcessor(options), ConnectionsDefaultProcessor(options), ConnectionsTypesProcessor(options),
        ]

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return self._processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Without a sub-command: the list (the root has no permission of its own, so it is checked here)."""
        if not _holds(CONNECTIONS_READ):
            return _fail(out, f"forbidden: missing permission {CONNECTIONS_READ}")
        return await self._list.handle_output(command, out)
