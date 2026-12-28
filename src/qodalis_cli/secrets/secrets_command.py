"""``secrets``: list, status, set, rm, reveal, versions, restore, migrate and rekey.  Each sub-command needs the permission of its API route; only ``reveal``
prints a value.  ``set`` asks for the value without echo when the terminal can; otherwise ``--value`` (the history keeps it) or ``--file``."""

from __future__ import annotations

import base64
import json
import os
import re
from typing import Any, Callable, Optional

from qodalis_cli_server_abstractions import (
    CLI_SECRET_MAX_LARGE_BYTES,
    CLI_SECRET_TYPES,
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliOutput,
    CliProcessCommand,
    CliPromptUnavailableError,
    CliSecretError,
    CliSecretFilter,
    CliSecretPut,
    CliSecretSetOptions,
    ICliCommandProcessor,
    SecretFieldsError,
    col,
    get_positionals,
    is_valid_secret_name,
)
from qodalis_cli_server_abstractions.config import has_cli_permission

from ..services.cli_command_executor_service import get_cli_caller
from .secrets_controller import (
    SECRETS_ADMIN,
    SECRETS_READ,
    SECRETS_REVEAL,
    SECRETS_WRITE,
    CliSecretsApiOptions,
    _list_item,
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
    if not is_valid_secret_name(name):
        _fail(out, f"{_printable(name)} is not a valid secret name")
        return None
    return name


def _flag(command: CliProcessCommand, name: str) -> bool:
    value = (command.args or {}).get(name)
    return value is True or value == "true"


_NAME = CliCommandParameterDescriptor("name", "The secret name (a path such as prod/db/password)", True, "string")
_JSON = CliCommandParameterDescriptor("json", "Print the answer as JSON (what the API answers)", False, "boolean")


def _fields_text(names: list[str]) -> str:
    """What a list or version row says about a secret's fields."""
    return ", ".join(names)


def _info_json(options: CliSecretsApiOptions, info: Any) -> str:
    """A secret as the JSON of ``--json``: the metadata the API lists, never a value."""
    return json.dumps(_list_item(info, options.used_by(info.name)), ensure_ascii=False, separators=(",", ":"))


def _read_input_file(options: CliSecretsApiOptions, name: str) -> bytes:
    """A file the commands read a value from: a name inside ``<data_dir>/secrets-input``, never a path elsewhere on the server."""
    directory = options.input_dir
    if not directory:
        raise CliSecretError("invalid", "reading a file is not available on this server")
    outside = "the file is a name inside the secrets-input folder of the data folder (no absolute path, no ..)"
    if not name or os.path.isabs(name) or ".." in re.split(r"[\\/]", name) or "\0" in name:
        raise CliSecretError("invalid", outside)
    base = os.path.realpath(directory) if os.path.exists(directory) else None
    file = os.path.join(base, name) if base else None
    if not base or not file or not os.path.exists(file):
        raise CliSecretError("invalid", f"no file {_printable(name)} in the secrets-input folder")
    real = os.path.realpath(file)
    if real != base and not real.startswith(base + os.sep):
        raise CliSecretError("invalid", outside)
    if not os.path.isfile(real) or os.path.getsize(real) > CLI_SECRET_MAX_LARGE_BYTES * 2:
        raise CliSecretError("invalid", f"{_printable(name)} is not a file of a size a secret can hold")
    with open(real, "rb") as f:
        return f.read()


def _field_specs(command: CliProcessCommand) -> list[dict[str, Optional[str]]]:
    """The ``--field`` entries: names (asked without echo) or ``name=@file``; several with commas or repeated."""
    raw = (command.args or {}).get("field")
    items = raw if isinstance(raw, list) else [raw] if isinstance(raw, str) else []
    entries = [e.strip() for v in items for e in str(v).split(",") if e.strip()]
    out: list[dict[str, Optional[str]]] = []
    for entry in entries:
        at = entry.find("=@")
        out.append({"name": entry, "file": None} if at < 0 else {"name": entry[:at], "file": entry[at + 2:]})
    return out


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
        except SecretFieldsError as err:
            return _fail(out, "; ".join(f"{_printable(k)}: {v}" for k, v in err.fields.items()))
        except (CliSecretError, CliPromptUnavailableError) as err:
            return _vault_error(out, err)

    async def run(self, command: CliProcessCommand, out: CliOutput, options: CliSecretsApiOptions) -> int:  # pragma: no cover - abstract
        raise NotImplementedError


class SecretsListProcessor(_SecretsProcessor):
    command = "list"
    description = "Lists the secrets: names, types, owners and state, never values"
    required_permissions = [SECRETS_READ]
    parameters = [
        CliCommandParameterDescriptor("folder", "Only the secrets in this folder and below (`$settings` and `$connections`: the managed ones)", False, "string"),
        CliCommandParameterDescriptor("type", f"Only secrets of this type ({', '.join(CLI_SECRET_TYPES)})", False, "string"),
        CliCommandParameterDescriptor("owner", "Only the secrets of this plugin (`none`: the shared ones)", False, "string"),
        CliCommandParameterDescriptor("q", "Only names or descriptions containing this text", False, "string"),
        CliCommandParameterDescriptor("page", "Page, from 1", False, "number", None, 1),
        CliCommandParameterDescriptor("size", "Rows per page (1 to 100)", False, "number", None, 20),
        _JSON,
    ]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: CliSecretsApiOptions) -> int:
        owner = _text(command, "owner")
        type_ = _text(command, "type")
        if type_ is not None and type_ not in CLI_SECRET_TYPES:
            return _fail(out, f"type is one of {', '.join(CLI_SECRET_TYPES)}")
        raw_folder = (command.args or {}).get("folder")
        flt = CliSecretFilter(page=_int_arg(command, "page", 1, 1_000_000), size=_int_arg(command, "size", 20, 100), q=_text(command, "q"))
        if owner is not None:
            flt.owner = None if owner == "none" else owner
        if type_ is not None:
            flt.type = type_
        if isinstance(raw_folder, str):
            flt.folder = raw_folder.strip("/")
        result = await options.secrets.list(flt)
        if _flag(command, "json"):
            out.text(json.dumps({"items": [_list_item(i, options.used_by(i.name)) for i in result["items"]], "total": result["total"]}, ensure_ascii=False, separators=(",", ":")))
            return 0
        if not result["items"]:
            out.info("No secrets.")
            return 0
        out.table(
            [
                [_printable(s.name), s.type, s.owner or "(shared)", "yes" if s.managed else "", s.version, s.rotated_at, "" if s.readable else f"unreadable (needs {s.kid})", _printable(s.description or "")]
                for s in result["items"]
            ],
            [col.code("Name"), col.text("Type"), col.text("Owner"), col.text("Managed"), col.number("Version"), col.text("Rotated"), col.text("State"), col.text("Description")],
        )
        out.info(f"{result['total']} secret(s)")
        return 0


class SecretsStatusProcessor(_SecretsProcessor):
    command = "status"
    description = "The vault: where the master key comes from, unreadable secrets, plain-text settings"
    required_permissions = [SECRETS_READ]
    parameters = [_JSON]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: CliSecretsApiOptions) -> int:
        s = options.secrets.status()
        plain = await options.plain_text_settings()
        if _flag(command, "json"):
            out.text(json.dumps({
                "backend": options.backend, "keySource": s.key_source, **({"kid": s.kid} if s.kid else {}), "previousKids": list(s.previous_kids),
                "unreadable": s.unreadable, "needsRekey": s.needs_rekey, "writable": s.writable, "plainTextSettings": plain,
            }, ensure_ascii=False, separators=(",", ":")))
            return 0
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
    description = "Creates or changes a secret; the value is asked for without echo or read from a file, never taken from an argument"
    required_permissions = [SECRETS_WRITE]
    parameters = [
        _NAME,
        CliCommandParameterDescriptor("type", f"The type of a new secret: {', '.join(CLI_SECRET_TYPES)} (default text)", False, "string"),
        CliCommandParameterDescriptor("field", "A field of a login, keyvalue or certificate secret: its name (asked without echo) or name=@file (a file of the secrets-input folder); several with commas", False, "string"),
        CliCommandParameterDescriptor("file", "Read the value (text), the document (json) or the content (file) from this file of the secrets-input folder of the data folder", False, "string"),
        CliCommandParameterDescriptor("description", "What the secret is for", False, "string"),
        CliCommandParameterDescriptor("comment", "Why the value changes (kept with the version)", False, "string"),
        CliCommandParameterDescriptor("value", "Text secrets only. WARNING: the terminal history keeps it. Leave it out to be asked without echo or give --file", False, "string"),
        _JSON,
    ]

    async def _content(self, command: CliProcessCommand, out: CliOutput, options: CliSecretsApiOptions, name: str, type_: str) -> Optional[dict[str, Any]]:
        """The content of the write (``{"value": ...}`` or ``{"fields": ...}``): from ``--field``s, ``--file``, ``--value`` or a prompt."""
        file = _text(command, "file")
        specs = _field_specs(command)
        if type_ == "text":
            if specs:
                _fail(out, "a text secret has one value: use --file or a prompt, not --field")
                return None
            if file is not None:
                return {"value": _read_input_file(options, file).decode("utf-8", "replace")}
            raw = (command.args or {}).get("value")
            if isinstance(raw, str):
                return {"value": raw}
            if not out.interactive:
                _fail(out, "this terminal cannot ask for the value: pass --file <name> (a file of the secrets-input folder) or --value (the terminal history keeps it)")
                return None
            value = await out.password(f"Value of {_printable(name)}")
            if not value:
                _fail(out, "no value given")
                return None
            return {"value": value}
        if type_ == "json":
            if file is None:
                _fail(out, "a json secret is read from a file: pass --file <name> (a file of the secrets-input folder)")
                return None
            text = _read_input_file(options, file).decode("utf-8", "replace")
            try:
                return {"fields": {"$": json.loads(text)}}
            except ValueError:
                _fail(out, f"{_printable(file)} does not hold a JSON document")
                return None
        if type_ == "file":
            if file is None:
                _fail(out, "a file secret is read from a file: pass --file <name> (a file of the secrets-input folder)")
                return None
            return {"fields": {"content": base64.b64encode(_read_input_file(options, file)).decode("ascii"), "fileName": os.path.basename(file)}}
        if not specs:
            _fail(out, f"give the fields: --field <name>[,<name>...] (asked without echo) or --field <name>=@<file> (a {type_} secret)")
            return None
        fields: dict[str, Any] = {}
        for spec in specs:
            if spec["file"] is not None:
                fields[str(spec["name"])] = _read_input_file(options, str(spec["file"])).decode("utf-8", "replace")
                continue
            if not out.interactive:
                _fail(out, f"this terminal cannot ask for {_printable(spec['name'])}: pass --field {_printable(spec['name'])}=@<file> (a file of the secrets-input folder)")
                return None
            value = await out.password(f"{_printable(name)}: {_printable(spec['name'])}")
            if not value:
                _fail(out, f"no value given for {_printable(spec['name'])}")
                return None
            fields[str(spec["name"])] = value
        return {"fields": fields}

    async def run(self, command: CliProcessCommand, out: CliOutput, options: CliSecretsApiOptions) -> int:
        name = _name_of(command, out, "secrets set <name> [--type <type>] [--field <name>[,<name>]] [--file <name>] [--description <text>]")
        if not name:
            return 1
        existing = await options.secrets.describe(name)
        if existing is not None and existing.managed:
            return _fail(out, f"{_printable(name)} is managed by the server: change the setting or connection it belongs to")
        asked_type = _text(command, "type")
        if asked_type is not None and asked_type not in CLI_SECRET_TYPES:
            return _fail(out, f"type is one of {', '.join(CLI_SECRET_TYPES)}")
        type_ = asked_type or (existing.type if existing is not None else "text")
        content = await self._content(command, out, options, name, type_)
        if content is None:
            return 1
        caller = get_cli_caller()
        put = CliSecretPut(
            value=content.get("value"), fields=content.get("fields"), type=type_ if asked_type is not None or existing is None else None,
            description=_text(command, "description"), comment=_text(command, "comment"), by=getattr(caller, "user_name", None) or "anonymous",
        )
        info = await options.secrets.put(name, put)
        await _audit(options, "secrets.set" if existing else "secrets.create", name)
        if _flag(command, "json"):
            out.text(_info_json(options, info))
        else:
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
    description = "Shows the value of a secret, or of one field (needs a reason; audited)"
    required_permissions = [SECRETS_REVEAL]
    parameters = [
        _NAME,
        CliCommandParameterDescriptor("reason", "Why the value is needed (3 to 200 characters)", True, "string"),
        CliCommandParameterDescriptor("field", "One field of a typed secret (a json secret takes a dot path)", False, "string"),
        _JSON,
    ]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: CliSecretsApiOptions) -> int:
        name = _name_of(command, out, "secrets reveal <name> --reason <text> [--field <name>]")
        if not name:
            return 1
        reason = (_text(command, "reason") or "").strip()
        if len(reason) < 3 or len(reason) > 200:
            return _fail(out, "give --reason <text>: 3 to 200 characters")
        field = _text(command, "field")
        info = await options.secrets.describe(name)
        if info is None:
            return _fail(out, f"no secret {_printable(name)}")
        value = await options.secrets.get(name, field)
        if value is None:
            return _fail(out, f"{_printable(name)} has no field {_printable(field)}" if info.readable else f"{_printable(name)} cannot be read with this server's keys (it needs {info.kid})")
        await _audit(options, "secrets.reveal", f"{name}{f'#{field}' if field else ''}: {reason}")
        if _flag(command, "json"):
            out.text(json.dumps({"value": value}, ensure_ascii=False, separators=(",", ":")))
        else:
            out.text(value)
        return 0


class SecretsVersionsProcessor(_SecretsProcessor):
    command = "versions"
    description = "Lists the versions of a secret: who changed it, when and which fields, never values"
    required_permissions = [SECRETS_READ]
    parameters = [
        _NAME,
        CliCommandParameterDescriptor("page", "Page, from 1", False, "number", None, 1),
        CliCommandParameterDescriptor("size", "Rows per page (1 to 100)", False, "number", None, 20),
        _JSON,
    ]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: CliSecretsApiOptions) -> int:
        name = _name_of(command, out, "secrets versions <name>")
        if not name:
            return 1
        result = await options.secrets.versions(name, _int_arg(command, "page", 1, 1_000_000), _int_arg(command, "size", 20, 100))
        if _flag(command, "json"):
            out.text(json.dumps({"items": [v.to_dict() for v in result["items"]], "total": result["total"]}, ensure_ascii=False, separators=(",", ":")))
            return 0
        out.table(
            [
                [v.version, "current" if v.current else "", v.created_at, _printable(v.created_by or ""), _fields_text(v.changed_fields), "" if v.readable else "unreadable", _printable(v.comment or "")]
                for v in result["items"]
            ],
            [col.number("Version"), col.text("State"), col.text("When"), col.text("By"), col.text("Fields changed"), col.text("Readable"), col.text("Comment")],
        )
        out.info(f"{result['total']} version(s)")
        return 0


class SecretsRestoreProcessor(_SecretsProcessor):
    command = "restore"
    description = "Makes an old version of a secret the current one again, as a new version"
    required_permissions = [SECRETS_WRITE]
    parameters = [_NAME, CliCommandParameterDescriptor("version", "The version to restore", True, "number"), _JSON]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: CliSecretsApiOptions) -> int:
        name = _name_of(command, out, "secrets restore <name> --version <n>")
        if not name:
            return 1
        raw = (command.args or {}).get("version")
        version = raw if isinstance(raw, int) and not isinstance(raw, bool) else int(raw) if isinstance(raw, str) and raw.isdigit() else None
        if version is None or version < 1:
            return _fail(out, "give --version <n>: the version to restore")
        existing = await options.secrets.describe(name)
        if existing is None:
            return _fail(out, f"no secret {_printable(name)}")
        if existing.managed:
            return _fail(out, f"{_printable(name)} is managed by the server")
        caller = get_cli_caller()
        info = await options.secrets.restore(name, version, CliSecretSetOptions(by=getattr(caller, "user_name", None) or "anonymous"))
        await _audit(options, "secrets.restore", f"{name} v{version}")
        if _flag(command, "json"):
            out.text(_info_json(options, info))
        else:
            out.success(f"Restored {_printable(name)} from version {version} as version {info.version}.")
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
            SecretsListProcessor(options), self._status, SecretsSetProcessor(options), SecretsRmProcessor(options), SecretsRevealProcessor(options),
            SecretsVersionsProcessor(options), SecretsRestoreProcessor(options), SecretsMigrateProcessor(options), SecretsRekeyProcessor(options),
        ]

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return self._processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Without a sub-command: the status (the root has no permission of its own, so it is checked here)."""
        if not _holds(SECRETS_READ):
            return _fail(out, f"forbidden: missing permission {SECRETS_READ}")
        return await self._status.handle_output(command, out)
