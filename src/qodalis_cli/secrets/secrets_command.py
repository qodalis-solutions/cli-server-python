"""``secrets``: list, status, set, rm, reveal, migrate and rekey.  Each sub-command needs the permission of its API route; only ``reveal`` prints a value.
``set`` asks for the value without echo when the terminal can; otherwise ``--value`` (the history keeps it)."""

from __future__ import annotations

import re
from typing import Any, Callable, Optional

from qodalis_cli_server_abstractions import (
    CLI_SECRET_NAME_PATTERN,
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliOutput,
    CliProcessCommand,
    CliPromptUnavailableError,
    CliSecretError,
    CliSecretFilter,
    CliSecretSetOptions,
    ICliCommandProcessor,
    col,
    get_positionals,
)
from qodalis_cli_server_abstractions.config import has_cli_permission

from ..services.cli_command_executor_service import get_cli_caller
from .secrets_controller import (
    SECRETS_ADMIN,
    SECRETS_READ,
    SECRETS_REVEAL,
    SECRETS_WRITE,
    CliSecretsApiOptions,
    secret_audit_entry,
)

_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _fail(out: CliOutput, message: str) -> int:
    out.error(f"Error: {message}")
    return 1


def _text(command: CliProcessCommand, name: str) -> Optional[str]:
    value = (command.args or {}).get(name)
    return value if isinstance(value, str) and value else None


def _int_arg(command: CliProcessCommand, name: str, fallback: int, high: int) -> int:
    raw = (command.args or {}).get(name)
    if isinstance(raw, bool):
        return fallback
    n = raw if isinstance(raw, int) else int(raw) if isinstance(raw, str) and raw.isdigit() else None
    return n if n is not None and 1 <= n <= high else fallback


def _printable(value: Any) -> str:
    return _CONTROL.sub(" ", str("" if value is None else value))


def _holds(permission: str) -> bool:
    caller = get_cli_caller()
    return caller is None or has_cli_permission(caller.permissions, permission)


async def _audit(options: CliSecretsApiOptions, event: str, details: str) -> None:
    if options.audit is None:
        return
    caller = get_cli_caller()
    try:
        await options.audit(secret_audit_entry(event, getattr(caller, "user_name", None) or "anonymous", details))
    except Exception:  # noqa: BLE001 - a failing audit store never fails the change
        pass


def _vault_error(out: CliOutput, err: BaseException) -> int:
    """The error of the vault as one line."""
    return _fail(out, str(err))


def _name_of(command: CliProcessCommand, out: CliOutput, usage: str) -> Optional[str]:
    positionals = get_positionals(command)
    name = _text(command, "name") or (positionals[0] if positionals else None)
    if not name:
        _fail(out, f"usage: {usage}")
        return None
    if not CLI_SECRET_NAME_PATTERN.match(name):
        _fail(out, f"{_printable(name)} is not a valid secret name")
        return None
    return name


_NAME = CliCommandParameterDescriptor("name", "The secret name", True, "string")

#: The vault, once it started (the command is registered before the settings store settles).
VaultOptions = Callable[[], Optional[CliSecretsApiOptions]]


class _SecretsProcessor(CliCommandProcessor):
    def __init__(self, vault: VaultOptions) -> None:
        self._vault = vault

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        options = self._vault()
        if options is None:
            return _fail(out, "the secrets vault is not started yet")
        # A caller who is not signed in is refused what the routes refuse them (the admin permissions, unless the host allows anonymous administration)
        if get_cli_caller() is None and options.anonymous_can is not None:
            for permission in self.required_permissions or []:
                if not options.anonymous_can(permission):
                    return _fail(out, f"forbidden: missing permission {permission}")
        try:
            return await self.run(command, out, options)
        except (CliSecretError, CliPromptUnavailableError) as err:
            return _vault_error(out, err)

    async def run(self, command: CliProcessCommand, out: CliOutput, options: CliSecretsApiOptions) -> int:  # pragma: no cover - abstract
        raise NotImplementedError


class SecretsListProcessor(_SecretsProcessor):
    command = "list"
    description = "Lists the secrets: names, owners and state, never values"
    required_permissions = [SECRETS_READ]
    parameters = [
        CliCommandParameterDescriptor("owner", "Only the secrets of this plugin (`none`: the shared ones)", False, "string"),
        CliCommandParameterDescriptor("q", "Only names or descriptions containing this text", False, "string"),
        CliCommandParameterDescriptor("page", "Page, from 1", False, "number", None, 1),
        CliCommandParameterDescriptor("size", "Rows per page (1 to 100)", False, "number", None, 20),
    ]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: CliSecretsApiOptions) -> int:
        owner = _text(command, "owner")
        filter = CliSecretFilter(page=_int_arg(command, "page", 1, 1_000_000), size=_int_arg(command, "size", 20, 100), q=_text(command, "q"))
        if owner is not None:
            filter.owner = None if owner == "none" else owner
        result = await options.secrets.list(filter)
        if not result["items"]:
            out.info("No secrets.")
            return 0
        out.table(
            [
                [_printable(s.name), s.owner or "(shared)", "yes" if s.managed else "", s.version, s.rotated_at, "" if s.readable else f"unreadable (needs {s.kid})", _printable(s.description or "")]
                for s in result["items"]
            ],
            [col.code("Name"), col.text("Owner"), col.text("Managed"), col.number("Version"), col.text("Rotated"), col.text("State"), col.text("Description")],
        )
        out.info(f"{result['total']} secret(s)")
        return 0


class SecretsStatusProcessor(_SecretsProcessor):
    command = "status"
    description = "The vault: where the master key comes from, unreadable secrets, plain-text settings"
    required_permissions = [SECRETS_READ]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: CliSecretsApiOptions) -> int:
        s = options.secrets.status()
        plain = await options.plain_text_settings()
        out.key_value({
            "Backend": options.backend,
            "Key source": s.key_source,
            "Key id": s.kid or "(none yet)",
            "Previous keys": ", ".join(s.previous_kids) or "(none)",
            "Writable": "yes" if s.writable else "no",
            "Unreadable": str(s.unreadable),
            "Need a rekey": str(s.needs_rekey),
            "Plain-text settings": str(len(plain)),
        })
        if s.key_source == "generated":
            out.warning("The master key is kept in secrets.key next to the data it protects: set QCLI_SECRETS_KEY to keep it elsewhere.")
        if not s.writable:
            out.warning("The vault is read-only: set QCLI_SECRETS_KEY.")
        if s.unreadable:
            out.warning(f"{s.unreadable} secret(s) cannot be read with this server's keys (QCLI_SECRETS_KEY_PREVIOUS may hold the key they need).")
        return 0


class SecretsSetProcessor(_SecretsProcessor):
    command = "set"
    description = "Creates or replaces a secret; asks for the value without echoing it"
    required_permissions = [SECRETS_WRITE]
    parameters = [
        _NAME,
        CliCommandParameterDescriptor("description", "What the secret is for", False, "string"),
        CliCommandParameterDescriptor("value", "The value; WARNING: the terminal history keeps it. Leave it out to be asked without echo", False, "string"),
    ]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: CliSecretsApiOptions) -> int:
        name = _name_of(command, out, "secrets set <name> [--description <text>]")
        if not name:
            return 1
        existing = await options.secrets.describe(name)
        if existing is not None and existing.managed:
            return _fail(out, f"{_printable(name)} is managed by the server: change the setting or connection it belongs to")
        raw = (command.args or {}).get("value")
        value = raw if isinstance(raw, str) else None
        if value is None:
            if not out.interactive:
                return _fail(out, "this terminal cannot ask for the value: pass --value (the terminal history keeps it)")
            value = await out.password(f"Value of {_printable(name)}")
            if not value:
                return _fail(out, "no value given")
        description = _text(command, "description")
        await options.secrets.set(name, value, CliSecretSetOptions(description=description) if description is not None else None)
        await _audit(options, "secrets.set" if existing else "secrets.create", name)
        out.success(f"{'Replaced' if existing else 'Created'} {_printable(name)}.")
        return 0


class SecretsRmProcessor(_SecretsProcessor):
    command = "rm"
    description = "Deletes a secret (refused while a setting or connection uses it, unless --force)"
    required_permissions = [SECRETS_WRITE]
    parameters = [_NAME, CliCommandParameterDescriptor("force", "Delete although it is used", False, "boolean")]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: CliSecretsApiOptions) -> int:
        name = _name_of(command, out, "secrets rm <name> [--force]")
        if not name:
            return 1
        existing = await options.secrets.describe(name)
        if existing is None:
            return _fail(out, f"no secret {_printable(name)}")
        if existing.managed:
            return _fail(out, f"{_printable(name)} is managed by the server: it is removed with the setting or connection it belongs to")
        uses = options.used_by(name)
        if uses and (command.args or {}).get("force") is not True:
            return _fail(out, f"{_printable(name)} is used by {len(uses)} setting(s) or connection(s): add --force to delete it anyway")
        await options.secrets.delete(name)
        await _audit(options, "secrets.delete", f"{name} (forced, used by {len(uses)})" if uses else name)
        out.success(f"Deleted {_printable(name)}.")
        return 0


class SecretsRevealProcessor(_SecretsProcessor):
    command = "reveal"
    description = "Shows the value of a secret (needs a reason; audited)"
    required_permissions = [SECRETS_REVEAL]
    parameters = [_NAME, CliCommandParameterDescriptor("reason", "Why the value is needed (3 to 200 characters)", True, "string")]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: CliSecretsApiOptions) -> int:
        name = _name_of(command, out, "secrets reveal <name> --reason <text>")
        if not name:
            return 1
        reason = (_text(command, "reason") or "").strip()
        if len(reason) < 3 or len(reason) > 200:
            return _fail(out, "give --reason <text>: 3 to 200 characters")
        info = await options.secrets.describe(name)
        if info is None:
            return _fail(out, f"no secret {_printable(name)}")
        value = await options.secrets.get(name)
        if value is None:
            return _fail(out, f"{_printable(name)} cannot be read with this server's keys (it needs {info.kid})")
        await _audit(options, "secrets.reveal", f"{name}: {reason}")
        out.text(value)
        return 0


class SecretsMigrateProcessor(_SecretsProcessor):
    command = "migrate"
    description = "Moves the secret settings that hold plain text into the vault (safe to repeat)"
    required_permissions = [SECRETS_ADMIN]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: CliSecretsApiOptions) -> int:
        result = await options.migrate()
        await _audit(options, "secrets.migrate", f"{result['moved']} moved, {result['failed']} failed")
        if result["failed"]:
            out.warning(f"{result['moved']} setting(s) moved, {result['failed']} failed (see the server log).")
        else:
            out.success(f"{result['moved']} setting(s) moved into the vault.")
        return 1 if result["failed"] else 0


class SecretsRekeyProcessor(_SecretsProcessor):
    command = "rekey"
    description = "Wraps the data keys of the secrets under the current master key (values are not re-encrypted)"
    required_permissions = [SECRETS_ADMIN]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: CliSecretsApiOptions) -> int:
        result = await options.secrets.rekey()
        await _audit(options, "secrets.rekey", f"{result['rewrapped']} re-wrapped, {result['unreadable']} unreadable")
        unreadable = f", {result['unreadable']} unreadable (their key is not known)" if result["unreadable"] else ""
        out.success(f"{result['rewrapped']} secret(s) re-wrapped{unreadable}.")
        return 0


class CliSecretsCommandProcessor(CliCommandProcessor):
    command = "secrets"
    description = "Encrypted secrets that settings and connections refer to (the secrets vault)"
    module = "secrets"
    icon = "🔐"

    def __init__(self, options: VaultOptions) -> None:
        self._status = SecretsStatusProcessor(options)
        self._processors: list[ICliCommandProcessor] = [
            SecretsListProcessor(options), self._status, SecretsSetProcessor(options), SecretsRmProcessor(options),
            SecretsRevealProcessor(options), SecretsMigrateProcessor(options), SecretsRekeyProcessor(options),
        ]

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return self._processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Without a sub-command: the status (the root has no permission of its own, so it is checked here)."""
        if not _holds(SECRETS_READ):
            return _fail(out, f"forbidden: missing permission {SECRETS_READ}")
        return await self._status.handle_output(command, out)
