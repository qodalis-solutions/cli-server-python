"""``secrets``: list, status, set, rm, reveal, versions, restore, rotate, generate, activity, folders, rules, access, envs, import, export, restore-file, migrate and rekey.  Each sub-command needs the permission of its API route; only ``reveal``
prints a value.  ``set`` asks for the value without echo when the terminal can; otherwise ``--value`` (the history keeps it) or ``--file``."""

from __future__ import annotations

import base64
import json
import math
import os
import re
import time
from typing import Any, Callable, Optional

from qodalis_server_abstractions import (
    QD_SECRET_MAX_LARGE_BYTES,
    QD_SECRET_ACTIONS,
    QD_SECRET_ON_EXPIRY,
    QD_SECRET_STATUSES,
    QD_SECRET_TYPES,
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliOutput,
    CliProcessCommand,
    CliPromptUnavailableError,
    QdSecretError,
    QdSecretFilter,
    QdSecretMountError,
    QdSecretPut,
    QdSecretSetOptions,
    ICliCommandProcessor,
    SecretFieldsError,
    col,
    get_positionals,
    is_valid_secret_environment,
    is_valid_secret_name,
    secret_key,
    split_secret_key,
)
from qodalis_server_abstractions.config import has_qd_permission
from qodalis_server_abstractions.js_compat import utf16_length

from ..services.cli_command_executor_service import get_qd_caller
from .secret_access import SecretPerson
from .secret_expiry import iso_of_ms
from .secret_generate import SECRET_GENERATE_KINDS, generate_secret
from .secrets_controller import (
    SECRETS_ADMIN,
    SECRETS_READ,
    SECRETS_REVEAL,
    SECRETS_WRITE,
    QdSecretsApiOptions,
    _list_item,
    audit_transfer_items,
    secret_audit_activity,
    secret_audit_entry,
)
from .secret_transfer import SECRET_EXPORT_MIN_PASSPHRASE, SecretExportFileError, open_export_file, seal_export_file
from .secrets_transfer import TransferPlan, TransferRequestError, apply_transfer, build_import, build_restore, count_rows, items_of_export

_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _fail(out: CliOutput, message: str) -> int:
    out.error(f"Error: {message}")
    return 1


def _text(command: CliProcessCommand, name: str) -> Optional[str]:
    value = (command.args or {}).get(name)
    return value if isinstance(value, str) and value else None


def _number_text(command: CliProcessCommand, name: str) -> Optional[str]:
    """An argument that is a text or a number, as text."""
    value = (command.args or {}).get(name)
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return str(int(value)) if float(value).is_integer() else str(value)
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
    caller = get_qd_caller()
    return caller is None or has_qd_permission(caller.permissions, permission)


async def _audit(options: QdSecretsApiOptions, event: str, details: str) -> None:
    if options.audit is None:
        return
    caller = get_qd_caller()
    try:
        await options.audit(secret_audit_entry(event, getattr(caller, "user_name", None) or "anonymous", details))
    except Exception:  # noqa: BLE001 - a failing audit store never fails the change
        pass


async def _audit_now(options: QdSecretsApiOptions, event: str, details: str) -> bool:
    """Writes the entry and waits; false when the audit store refused it (the caller then returns nothing)."""
    if options.audit is None:
        return True
    caller = get_qd_caller()
    try:
        await options.audit(secret_audit_entry(event, getattr(caller, "user_name", None) or "anonymous", details))
        return True
    except Exception:  # noqa: BLE001
        return False


async def _audit_items(event: str, options: QdSecretsApiOptions, items: list[dict[str, Any]]) -> None:
    """One entry per secret an import or a restore wrote (``name created``); a failing store never fails the change."""
    async def write(e: str, d: str) -> None:
        await _audit(options, e, d)

    await audit_transfer_items(write, event, items)


def _vault_error(out: CliOutput, err: BaseException) -> int:
    """The error of the vault as one line."""
    return _fail(out, str(err))


def _name_of(command: CliProcessCommand, out: CliOutput, usage: str, allow_env: bool = True) -> Optional[str]:
    positionals = get_positionals(command)
    name = _text(command, "name") or (positionals[0] if positionals else None)
    if not name:
        _fail(out, f"usage: {usage}")
        return None
    if not is_valid_secret_name(name):
        _fail(out, f"{_printable(name)} is not a valid secret name")
        return None
    env = _env_arg(command)
    if env is not None and not allow_env:
        _fail(out, "rules belong to the secret, not to one of its environments")
        return None
    return secret_key(name, env)


def _env_arg(command: CliProcessCommand) -> Optional[str]:
    """``--env <name>``: none without it; a name that is no environment name is an error of the vault (one line)."""
    raw = (command.args or {}).get("env")
    if raw is None or raw == "" or raw is False:
        return None
    if not isinstance(raw, str) or not is_valid_secret_environment(raw):
        raise QdSecretError("invalid", "env is an environment name: lower case letters, digits and - (1 to 32 characters)")
    return raw


def _person_of(options: QdSecretsApiOptions) -> SecretPerson:
    """The caller of the command as the rules of the vault judge them."""
    if options.caller_person is not None:
        return options.caller_person()
    caller = get_qd_caller()
    return SecretPerson(
        admin=True, user_id=getattr(caller, "user_id", None), user_name=getattr(caller, "user_name", None),
        groups=list(getattr(caller, "groups", None) or []) or None, token_id=getattr(caller, "token_id", None),
    )


def _view(options: QdSecretsApiOptions) -> Any:
    """The vault as the person of this command sees it."""
    return options.secrets.for_caller(_person_of(options))


def _flag(command: CliProcessCommand, name: str) -> bool:
    value = (command.args or {}).get(name)
    return value is True or value == "true"


_NAME = CliCommandParameterDescriptor("name", "The secret name (a path such as prod/db/password)", True, "string")
_ENV = CliCommandParameterDescriptor("env", "The value of this environment (dev, staging, prod, ...) instead of the base value", False, "string")
_JSON = CliCommandParameterDescriptor("json", "Print the answer as JSON (what the API answers)", False, "boolean")


def _fields_text(names: list[str]) -> str:
    """What a list or version row says about a secret's fields."""
    return ", ".join(names)


def _generate_options(command: CliProcessCommand, kind: str) -> dict[str, Any]:
    """The options of a generated value from the arguments of a command (a flag given as ``false`` turns a class off)."""
    args = command.args or {}

    def num(name: str) -> Any:
        raw = args.get(name)
        if raw is None:
            return None
        if isinstance(raw, bool):
            return float("nan")
        if isinstance(raw, (int, float)):
            return raw
        if isinstance(raw, str) and raw.strip():
            try:
                return float(raw)
            except ValueError:
                return float("nan")
        return float("nan")

    def boolean(name: str) -> Any:
        raw = args.get(name)
        if raw is None:
            return None
        return True if raw is True or raw == "true" else False if raw is False or raw == "false" else raw

    out: dict[str, Any] = {"kind": kind}
    for key in ("length", "words"):
        if num(key) is not None:
            value = num(key)
            out[key] = value if value == value else "NaN"
    for key in ("upper", "lower", "digits", "symbols"):
        if boolean(key) is not None:
            out[key] = boolean(key)
    if boolean("exclude-ambiguous") is not None:
        out["excludeAmbiguous"] = boolean("exclude-ambiguous")
    return out


def _info_json(options: QdSecretsApiOptions, info: Any) -> str:
    """A secret as the JSON of ``--json``: the metadata the API lists, never a value."""
    return json.dumps(_list_item(info, options.used_by(info.name)), ensure_ascii=False, separators=(",", ":"))


def _read_input_file(options: QdSecretsApiOptions, name: str) -> bytes:
    """A file the commands read a value from: a name inside ``<data_dir>/secrets-input``, never a path elsewhere on the server."""
    directory = options.input_dir
    if not directory:
        raise QdSecretError("invalid", "reading a file is not available on this server")
    outside = "the file is a name inside the secrets-input folder of the data folder (no absolute path, no ..)"
    if not name or os.path.isabs(name) or ".." in re.split(r"[\\/]", name) or "\0" in name:
        raise QdSecretError("invalid", outside)
    base = os.path.realpath(directory) if os.path.exists(directory) else None
    file = os.path.join(base, name) if base else None
    if not base or not file or not os.path.exists(file):
        raise QdSecretError("invalid", f"no file {_printable(name)} in the secrets-input folder")
    real = os.path.realpath(file)
    if real != base and not real.startswith(base + os.sep):
        raise QdSecretError("invalid", outside)
    if not os.path.isfile(real) or os.path.getsize(real) > QD_SECRET_MAX_LARGE_BYTES * 2:
        raise QdSecretError("invalid", f"{_printable(name)} is not a file of a size a secret can hold")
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
VaultOptions = Callable[[], Optional[QdSecretsApiOptions]]


class _SecretsProcessor(CliCommandProcessor):
    def __init__(self, vault: VaultOptions) -> None:
        self._vault = vault

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        options = self._vault()
        if options is None:
            return _fail(out, "the secrets vault is not started yet")
        # A caller who is not signed in is refused what the routes refuse them (the admin permissions, unless the host allows anonymous administration)
        if get_qd_caller() is None and options.anonymous_can is not None:
            for permission in self.required_permissions or []:
                if not options.anonymous_can(permission):
                    return _fail(out, f"forbidden: missing permission {permission}")
        try:
            return await self.run(command, out, options)
        except SecretFieldsError as err:
            return _fail(out, "; ".join(f"{_printable(k)}: {v}" for k, v in err.fields.items()))
        except (QdSecretError, CliPromptUnavailableError, QdSecretMountError) as err:
            return _vault_error(out, err)

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdSecretsApiOptions) -> int:  # pragma: no cover - abstract
        raise NotImplementedError


class SecretsListProcessor(_SecretsProcessor):
    command = "list"
    read_only = True
    description = "Lists the secrets: names, types, owners and state, never values"
    required_permissions = [SECRETS_READ]
    parameters = [
        _ENV,
        CliCommandParameterDescriptor("folder", "Only the secrets in this folder and below (`$settings` and `$connections`: the managed ones)", False, "string"),
        CliCommandParameterDescriptor("type", f"Only secrets of this type ({', '.join(QD_SECRET_TYPES)})", False, "string"),
        CliCommandParameterDescriptor("owner", "Only the secrets of this plugin (`none`: the shared ones)", False, "string"),
        CliCommandParameterDescriptor("status", f"Only secrets in this state ({', '.join(QD_SECRET_STATUSES)})", False, "string"),
        CliCommandParameterDescriptor("never-used", "Only secrets nothing used in the last 90 days", False, "boolean"),
        CliCommandParameterDescriptor("q", "Only names or descriptions containing this text", False, "string"),
        CliCommandParameterDescriptor("page", "Page, from 1", False, "number", None, 1),
        CliCommandParameterDescriptor("size", "Rows per page (1 to 100)", False, "number", None, 20),
        _JSON,
    ]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdSecretsApiOptions) -> int:
        owner = _text(command, "owner")
        type_ = _text(command, "type")
        if type_ is not None and type_ not in QD_SECRET_TYPES:
            return _fail(out, f"type is one of {', '.join(QD_SECRET_TYPES)}")
        status = _text(command, "status")
        if status is not None and status not in QD_SECRET_STATUSES:
            return _fail(out, f"status is one of {', '.join(QD_SECRET_STATUSES)}")
        raw_folder = (command.args or {}).get("folder")
        env = _env_arg(command)
        flt = QdSecretFilter(page=_int_arg(command, "page", 1, 1_000_000), size=_int_arg(command, "size", 20, 100), q=_text(command, "q"))
        if owner is not None:
            flt.owner = None if owner == "none" else owner
        if type_ is not None:
            flt.type = type_
        if env:
            flt.environment = env
        if isinstance(raw_folder, str):
            flt.folder = raw_folder.strip("/")
        if status is not None:
            flt.status = status
        if _flag(command, "never-used"):
            flt.never_used = True
        result = await _view(options).list(flt)
        if _flag(command, "json"):
            out.text(json.dumps({"items": [_list_item(i, options.used_by(i.name)) for i in result["items"]], "total": result["total"]}, ensure_ascii=False, separators=(",", ":")))
            return 0
        if not result["items"]:
            out.info("No secrets.")
            return 0
        out.table(
            [
                [
                    _printable(s.name), s.type, s.owner or "(shared)", "yes" if s.managed else "", s.version, s.rotated_at, "" if s.status == "ok" else s.status,
                    "" if s.readable else f"unreadable (needs {s.kid})", _printable(s.description or ""),
                ]
                for s in result["items"]
            ],
            [col.code("Name"), col.text("Type"), col.text("Owner"), col.text("Managed"), col.number("Version"), col.text("Rotated"), col.text("Expiry"), col.text("State"), col.text("Description")],
        )
        out.info(f"{result['total']} secret(s)")
        return 0


class SecretsStatusProcessor(_SecretsProcessor):
    command = "status"
    read_only = True
    description = "The vault: where the master key comes from, unreadable secrets, plain-text settings"
    required_permissions = [SECRETS_READ]
    parameters = [_JSON]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdSecretsApiOptions) -> int:
        # What the route tells: the unreadable secrets this person may see
        s = _view(options).status()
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
            out.warning("The master key is kept in secrets.key next to the data it protects: set QD_SECRETS_KEY to keep it elsewhere.")
        if not s.writable:
            out.warning("The vault is read-only: set QD_SECRETS_KEY.")
        if s.unreadable:
            out.warning(f"{s.unreadable} secret(s) cannot be read with this server's keys (QD_SECRETS_KEY_PREVIOUS may hold the key they need).")
        return 0


class SecretsSetProcessor(_SecretsProcessor):
    command = "set"
    description = "Creates or changes a secret; the value is asked for without echo or read from a file, never taken from an argument"
    required_permissions = [SECRETS_WRITE]
    parameters = [
        _ENV,
        _NAME,
        CliCommandParameterDescriptor("type", f"The type of a new secret: {', '.join(QD_SECRET_TYPES)} (default text)", False, "string"),
        CliCommandParameterDescriptor("field", "A field of a login, keyvalue or certificate secret: its name (asked without echo) or name=@file (a file of the secrets-input folder); several with commas", False, "string"),
        CliCommandParameterDescriptor("file", "Read the value (text), the document (json) or the content (file) from this file of the secrets-input folder of the data folder", False, "string"),
        CliCommandParameterDescriptor("description", "What the secret is for", False, "string"),
        CliCommandParameterDescriptor("comment", "Why the value changes (kept with the version)", False, "string"),
        CliCommandParameterDescriptor("expires", "When the secret expires (2027-01-31 or 2027-01-31T12:00:00Z); none removes the date", False, "string"),
        CliCommandParameterDescriptor("rotate-every-days", "It should be rotated at least this often (1 to 3650); none removes it", False, "string"),
        CliCommandParameterDescriptor("on-expiry", f"What an expired secret does: {' (still resolves) or '.join(QD_SECRET_ON_EXPIRY)} (unresolved)", False, "string"),
        CliCommandParameterDescriptor("value", "Text secrets only. WARNING: the terminal history keeps it. Leave it out to be asked without echo or give --file", False, "string"),
        _JSON,
    ]

    async def _content(self, command: CliProcessCommand, out: CliOutput, options: QdSecretsApiOptions, name: str, type_: str) -> Optional[dict[str, Any]]:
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

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdSecretsApiOptions) -> int:
        name = _name_of(command, out, "secrets set <name> [--type <type>] [--field <name>[,<name>]] [--file <name>] [--description <text>]")
        if not name:
            return 1
        existing = await _view(options).describe(name)
        if existing is not None and existing.managed:
            return _fail(out, f"{_printable(name)} is managed by the server: change the setting or connection it belongs to")
        asked_type = _text(command, "type")
        if asked_type is not None and asked_type not in QD_SECRET_TYPES:
            return _fail(out, f"type is one of {', '.join(QD_SECRET_TYPES)}")
        type_ = asked_type or (existing.type if existing is not None else "text")
        expires = _text(command, "expires")
        every = _number_text(command, "rotate-every-days")
        on_expiry = _text(command, "on-expiry")
        if on_expiry is not None and on_expiry not in QD_SECRET_ON_EXPIRY:
            return _fail(out, f"on-expiry is one of {', '.join(QD_SECRET_ON_EXPIRY)}")
        if every is not None and every != "none" and not re.fullmatch(r"\d+", every):
            return _fail(out, "rotate-every-days is a whole number of days (1 to 3650) or none")
        dates: dict[str, Any] = {}
        if expires is not None:
            dates["expires_at"] = None if expires == "none" else expires
        if every is not None:
            dates["rotate_every_days"] = None if every == "none" else int(every)
        if on_expiry is not None:
            dates["on_expiry"] = on_expiry
        args = command.args or {}
        has_content = args.get("file") is not None or args.get("field") is not None or args.get("value") is not None or existing is None
        content = await self._content(command, out, options, name, type_) if has_content or not dates else {}
        if content is None:
            return 1
        caller = get_qd_caller()
        put = QdSecretPut(
            value=content.get("value"), fields=content.get("fields"), type=type_ if asked_type is not None or existing is None else None,
            description=_text(command, "description"), comment=_text(command, "comment"), by=getattr(caller, "user_name", None) or "anonymous", **dates,
        )
        info = await _view(options).put(name, put)
        await _audit(options, "secrets.set" if existing else "secrets.create", name)
        if _flag(command, "json"):
            out.text(_info_json(options, info))
        else:
            out.success(f"{'Replaced' if existing else 'Created'} {_printable(name)}.")
        return 0


class SecretsRmProcessor(_SecretsProcessor):
    command = "rm"
    destructive = True
    description = "Deletes a secret (refused while a setting or connection uses it, unless --force)"
    required_permissions = [SECRETS_WRITE]
    parameters = [_ENV, _NAME, CliCommandParameterDescriptor("force", "Delete although it is used", False, "boolean")]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdSecretsApiOptions) -> int:
        name = _name_of(command, out, "secrets rm <name> [--force]")
        if not name:
            return 1
        existing = await _view(options).describe(name)
        if existing is None:
            return _fail(out, f"no secret {_printable(name)}")
        if existing.managed:
            return _fail(out, f"{_printable(name)} is managed by the server: it is removed with the setting or connection it belongs to")
        uses = options.used_by(name)
        if uses and (command.args or {}).get("force") is not True:
            return _fail(out, f"{_printable(name)} is used by {len(uses)} setting(s) or connection(s): add --force to delete it anyway")
        await _view(options).delete(name)
        await _audit(options, "secrets.delete", f"{name} (forced, used by {len(uses)})" if uses else name)
        out.success(f"Deleted {_printable(name)}.")
        return 0


class SecretsRevealProcessor(_SecretsProcessor):
    command = "reveal"
    description = "Shows the value of a secret, or of one field (needs a reason; audited)"
    required_permissions = [SECRETS_REVEAL]
    parameters = [
        _ENV,
        _NAME,
        CliCommandParameterDescriptor("reason", "Why the value is needed (3 to 200 characters)", True, "string"),
        CliCommandParameterDescriptor("field", "One field of a typed secret (a json secret takes a dot path)", False, "string"),
        _JSON,
    ]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdSecretsApiOptions) -> int:
        name = _name_of(command, out, "secrets reveal <name> --reason <text> [--field <name>]")
        if not name:
            return 1
        reason = (_text(command, "reason") or "").strip()
        if len(reason) < 3 or len(reason) > 200:
            return _fail(out, "give --reason <text>: 3 to 200 characters")
        field = _text(command, "field")
        info = await _view(options).describe(name)
        if info is None:
            return _fail(out, f"no secret {_printable(name)}")
        if not _view(options).can(name, "reveal"):
            return _fail(out, f"you may not reveal {_printable(split_secret_key(name)['name'])}")
        limit = options.reveal_limit
        if limit is not None:
            caller = get_qd_caller()
            if limit.reserve(getattr(caller, "user_name", None) or "anonymous") is None:
                return _fail(out, "too many reveals: wait a moment")
        value = await _view(options).get(name, field, True)
        if value is None:
            return _fail(out, f"{_printable(name)} has no field {_printable(field)}" if info.readable else f"{_printable(name)} cannot be read with this server's keys (it needs {info.kid})")
        # The value leaves only when the reveal is on record
        if not await _audit_now(options, "secrets.reveal", f"{name}{f'#{field}' if field else ''}: {reason}"):
            return _fail(out, "the reveal could not be audited, so the value is not returned")
        if _flag(command, "json"):
            out.text(json.dumps({"value": value}, ensure_ascii=False, separators=(",", ":")))
        else:
            out.text(value)
        return 0


class SecretsVersionsProcessor(_SecretsProcessor):
    command = "versions"
    read_only = True
    description = "Lists the versions of a secret: who changed it, when and which fields, never values"
    required_permissions = [SECRETS_READ]
    parameters = [
        _ENV,
        _NAME,
        CliCommandParameterDescriptor("page", "Page, from 1", False, "number", None, 1),
        CliCommandParameterDescriptor("size", "Rows per page (1 to 100)", False, "number", None, 20),
        _JSON,
    ]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdSecretsApiOptions) -> int:
        name = _name_of(command, out, "secrets versions <name>")
        if not name:
            return 1
        result = await _view(options).versions(name, _int_arg(command, "page", 1, 1_000_000), _int_arg(command, "size", 20, 100))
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
    destructive = True
    description = "Makes an old version of a secret the current one again, as a new version"
    required_permissions = [SECRETS_WRITE]
    parameters = [_ENV, _NAME, CliCommandParameterDescriptor("version", "The version to restore", True, "number"), _JSON]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdSecretsApiOptions) -> int:
        name = _name_of(command, out, "secrets restore <name> --version <n>")
        if not name:
            return 1
        raw = (command.args or {}).get("version")
        version = raw if isinstance(raw, int) and not isinstance(raw, bool) else int(raw) if isinstance(raw, str) and raw.isdigit() else None
        if version is None or version < 1:
            return _fail(out, "give --version <n>: the version to restore")
        existing = await _view(options).describe(name)
        if existing is None:
            return _fail(out, f"no secret {_printable(name)}")
        if existing.managed:
            return _fail(out, f"{_printable(name)} is managed by the server")
        caller = get_qd_caller()
        info = await _view(options).restore(name, version, QdSecretSetOptions(by=getattr(caller, "user_name", None) or "anonymous"))
        await _audit(options, "secrets.restore", f"{name} v{version}")
        if _flag(command, "json"):
            out.text(_info_json(options, info))
        else:
            out.success(f"Restored {_printable(name)} from version {version} as version {info.version}.")
        return 0


class SecretsGenerateProcessor(_SecretsProcessor):
    command = "generate"
    description = "Makes a random value (password, token, hex, base64, uuid or passphrase) and prints it; nothing is stored"
    required_permissions = [SECRETS_WRITE]
    parameters = [
        CliCommandParameterDescriptor("kind", f"The kind: {', '.join(SECRET_GENERATE_KINDS)}", True, "string"),
        CliCommandParameterDescriptor("length", "Characters of a password, bytes of a token, hex or base64 value", False, "number"),
        CliCommandParameterDescriptor("words", "Words of a passphrase (2 to 32, default 5)", False, "number"),
        CliCommandParameterDescriptor("upper", "Upper-case letters in a password (default true)", False, "boolean"),
        CliCommandParameterDescriptor("lower", "Lower-case letters in a password (default true)", False, "boolean"),
        CliCommandParameterDescriptor("digits", "Digits in a password (default true)", False, "boolean"),
        CliCommandParameterDescriptor("symbols", "Symbols in a password (default true)", False, "boolean"),
        CliCommandParameterDescriptor("exclude-ambiguous", "Leave out 0 O 1 l I", False, "boolean"),
        _JSON,
    ]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdSecretsApiOptions) -> int:
        positionals = get_positionals(command)
        kind = _text(command, "kind") or (positionals[0] if positionals else None)
        if not kind:
            return _fail(out, f"usage: secrets generate <kind> ({', '.join(SECRET_GENERATE_KINDS)})")
        result = generate_secret(_generate_options(command, kind))
        if _flag(command, "json"):
            out.text(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        else:
            out.text(result["value"])
            out.info(f"{result['entropyBits']} bits of entropy")
        return 0


class SecretsRotateProcessor(_SecretsProcessor):
    command = "rotate"
    description = "Gives a secret a new value as a new version: generated here, read from a file or asked without echo (the value is not printed; the service itself is not changed)"
    required_permissions = [SECRETS_WRITE]
    parameters = [
        _ENV,
        _NAME,
        CliCommandParameterDescriptor("generate", f"Generate the new value: {', '.join(SECRET_GENERATE_KINDS)}", False, "string"),
        CliCommandParameterDescriptor("length", "Characters of a generated password, bytes of a token, hex or base64 value", False, "number"),
        CliCommandParameterDescriptor("words", "Words of a generated passphrase", False, "number"),
        CliCommandParameterDescriptor("field", "The field of a login (default password) or keyvalue secret to change", False, "string"),
        CliCommandParameterDescriptor("file", "Read the new value from this file of the secrets-input folder of the data folder", False, "string"),
        CliCommandParameterDescriptor("comment", "Why (kept with the version)", False, "string"),
        _JSON,
    ]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdSecretsApiOptions) -> int:
        name = _name_of(command, out, "secrets rotate <name> [--generate <kind>] [--field <name>] [--file <name>] [--comment <text>]")
        if not name:
            return 1
        existing = await _view(options).describe(name)
        if existing is None:
            return _fail(out, f"no secret {_printable(name)}")
        if existing.managed:
            return _fail(out, f"{_printable(name)} is managed by the server")
        kind = _text(command, "generate")
        file = _text(command, "file")
        value: Optional[str] = None
        if kind is None:
            if file is not None:
                value = _read_input_file(options, file).decode("utf-8", "replace")
            elif out.interactive:
                value = (await out.password(f"New value of {_printable(name)}")) or None
            if not value:
                return _fail(out, "give the new value: --generate <kind>, --file <name> (a file of the secrets-input folder) or answer the prompt")
        caller = get_qd_caller()
        rotation: dict[str, Any] = {"generate": _generate_options(command, kind)} if kind is not None else {"value": value}
        if _text(command, "field"):
            rotation["field"] = _text(command, "field")
        if _text(command, "comment"):
            rotation["comment"] = _text(command, "comment")
        rotation["by"] = getattr(caller, "user_name", None) or "anonymous"
        info = await _view(options).rotate(name, rotation)
        await _audit(options, "secrets.rotate", name)
        if _flag(command, "json"):
            out.text(_info_json(options, info))
        else:
            out.success(f"Rotated {_printable(name)} to version {info.version}. The password or key of the service itself is not changed.")
        return 0


class SecretsActivityProcessor(_SecretsProcessor):
    command = "activity"
    read_only = True
    description = "Shows who changed or revealed a secret (the audit) and which consumers used it, never values"
    required_permissions = [SECRETS_READ]
    parameters = [
        _ENV,
        _NAME,
        CliCommandParameterDescriptor("kind", "Only audit entries or only usage (audit, usage)", False, "string"),
        CliCommandParameterDescriptor("page", "Page, from 1", False, "number", None, 1),
        CliCommandParameterDescriptor("size", "Rows per page (1 to 100)", False, "number", None, 20),
        _JSON,
    ]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdSecretsApiOptions) -> int:
        name = _name_of(command, out, "secrets activity <name> [--kind audit|usage]")
        if not name:
            return 1
        kind = _text(command, "kind")
        if kind is not None and kind not in ("audit", "usage"):
            return _fail(out, "kind is audit or usage")
        if await _view(options).describe(name) is None:
            return _fail(out, f"no secret {_printable(name)}")
        items: list[dict[str, Any]] = []
        if kind != "audit":
            for u in options.secrets.usage_of(split_secret_key(name)["name"]):
                items.append({"kind": "usage", "at": u["lastUsedAt"], "consumer": u["consumer"], "firstUsedAt": u["firstUsedAt"], "lastUsedAt": u["lastUsedAt"], "count": u["count"]})
        if kind != "usage":
            items.extend(await secret_audit_activity(options, name, _person_of(options)))
        items.sort(key=lambda i: i["at"], reverse=True)
        size = _int_arg(command, "size", 20, 100)
        page = _int_arg(command, "page", 1, 1_000_000)
        part = items[(page - 1) * size:page * size]
        if _flag(command, "json"):
            out.text(json.dumps({"items": part, "total": len(items)}, ensure_ascii=False, separators=(",", ":")))
            return 0
        if not part:
            out.info("No activity.")
            return 0
        out.table(
            [
                [_printable(i["at"]), i["kind"], _printable(i["consumer"]) if i["kind"] == "usage" else _printable(i["event"]),
                 f"{i['count']} use(s)" if i["kind"] == "usage" else _printable(i.get("actor") or ""), _printable(i.get("details") or "") if i["kind"] == "audit" else ""]
                for i in part
            ],
            [col.text("When"), col.text("Kind"), col.text("Who or what"), col.text("Detail"), col.text("Details")],
        )
        out.info(f"{len(items)} entr{'y' if len(items) == 1 else 'ies'}")
        return 0


def _parse_rules(command: CliProcessCommand, out: CliOutput) -> Optional[list[dict[str, Any]]]:
    """``--rule user:ann=read,write`` (repeatable, or several separated by ``;``): who and which actions.  ``None`` without ``--rule``; an entry that is
    not ``kind:id=action[,action]`` is an error of the vault (one line)."""
    raw = (command.args or {}).get("rule")
    items = raw if isinstance(raw, list) else [raw] if isinstance(raw, str) else []
    entries = [e.strip() for v in items for e in str(v).split(";") if e.strip()]
    if not entries:
        return None
    rules: list[dict[str, Any]] = []
    for entry in entries:
        eq = entry.rfind("=")
        colon = entry.find(":")
        if eq < 0 or colon < 1 or colon > eq:
            raise QdSecretError("invalid", f"a rule is kind:id=action[,action] (for example user:ann=read,write), not {_printable(entry)}")
        rules.append({"subject": {"kind": entry[:colon], "id": entry[colon + 1:eq]}, "actions": [a.strip() for a in entry[eq + 1:].split(",") if a.strip()]})
    return rules


_RULE_PARAMS = [
    CliCommandParameterDescriptor("rule", f"A rule kind:id=action[,action] (kind: user, group, token, plugin, flow; actions: {', '.join(QD_SECRET_ACTIONS)}); several separated by ; (or repeated); replaces the rules", False, "string"),
    CliCommandParameterDescriptor("clear", "Remove all rules", False, "boolean"),
    CliCommandParameterDescriptor("inherit", "The rules of the folders above still count (default)", False, "boolean"),
    CliCommandParameterDescriptor("no-inherit", "Only these rules count: the rules above are cut off", False, "boolean"),
]


def _changes_rules(command: CliProcessCommand, rules: Optional[list[dict[str, Any]]]) -> bool:
    return rules is not None or _flag(command, "clear") or _flag(command, "no-inherit") or (command.args or {}).get("inherit") is True


def _inherit_arg(command: CliProcessCommand) -> Optional[bool]:
    return False if _flag(command, "no-inherit") else True if (command.args or {}).get("inherit") is True else None


def _rules_text(out: CliOutput, inherit: bool, rules: list[dict[str, Any]]) -> None:
    if not rules:
        out.info("No rules apply: the permissions decide." if inherit else "No rules apply, and the rules above are cut off.")
    else:
        out.table(
            [[f"{r['subject']['kind']}:{_printable(r['subject']['id'])}", ", ".join(r["actions"]), f"{r['origin']['kind']} {_printable(r['origin']['path'])}"] for r in rules],
            [col.code("Who"), col.text("Actions"), col.text("From")],
        )
    if not inherit:
        out.info("The rules of the folders above do not apply here.")


def _path_arg(command: CliProcessCommand) -> str:
    positionals = get_positionals(command)
    return (_text(command, "path") or (positionals[0] if positionals else "")).strip("/")


class SecretsFoldersProcessor(_SecretsProcessor):
    command = "folders"
    read_only = True
    description = "Lists the folders: how many secrets each holds (only what you may read)"
    required_permissions = [SECRETS_READ]
    parameters = [_JSON]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdSecretsApiOptions) -> int:
        managed = options.secrets.managed_counts()
        items = [*_view(options).folders(), {"path": "$settings", "count": managed["settings"], "builtin": "settings"}, {"path": "$connections", "count": managed["connections"], "builtin": "connections"}]
        if _flag(command, "json"):
            out.text(json.dumps(items, ensure_ascii=False, separators=(",", ":")))
            return 0
        out.table([[_printable(f["path"]), f["count"], _printable(f.get("description") or "")] for f in items], [col.code("Folder"), col.number("Secrets"), col.text("Description")])
        return 0


def _folder_detail(options: QdSecretsApiOptions, path: str) -> Optional[dict[str, Any]]:
    """What a folder is, as the API shows it."""
    record = next((f for f in options.secrets.folder_records() if f["path"] == path), None)
    listed = next((f for f in _view(options).folders() if f["path"] == path), None)
    if record is None and listed is None:
        return None
    if record is not None and listed is None and not options.secrets.permit_folder(path, _person_of(options), "read").allowed:
        return None
    detail: dict[str, Any] = {"path": path}
    if record is not None and record.get("description"):
        detail["description"] = record["description"]
    detail.update({"rules": record.get("rules", []) if record is not None else [], "inherit": not (record is not None and record.get("inherit") is False), "count": listed["count"] if listed is not None else 0})
    if record is not None:
        detail["explicit"] = True
    return detail


class SecretsFolderProcessor(_SecretsProcessor):
    command = "folder"
    read_only = True
    description = "Shows a folder: its description, rules and how many secrets it holds"
    required_permissions = [SECRETS_READ]
    #: True for ``folder-set``, which changes the folder.
    writes = False
    parameters = [
        CliCommandParameterDescriptor("path", "The folder (a path such as prod/db)", True, "string"),
        CliCommandParameterDescriptor("description", "What the folder is for (none removes it)", False, "string"),
        *_RULE_PARAMS,
        _JSON,
    ]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdSecretsApiOptions) -> int:
        path = _path_arg(command)
        if not path:
            return _fail(out, "usage: secrets folder <path> [--description <text>] [--rule kind:id=actions] [--clear] [--no-inherit]")
        rules = _parse_rules(command, out)
        description = _text(command, "description")
        person = _person_of(options)
        changes_rules = _changes_rules(command, rules)
        if not self.writes and (description is not None or changes_rules):
            return _fail(out, "to change a folder use folder-set")
        if not self.writes:
            detail = _folder_detail(options, path)
            if detail is None:
                return _fail(out, f"no folder {_printable(path)}")
            if _flag(command, "json"):
                out.text(json.dumps(detail, ensure_ascii=False, separators=(",", ":")))
            else:
                suffix = f": {_printable(detail['description'])}" if detail.get("description") else ""
                out.info(f"{_printable(path)}{suffix} ({detail['count']} secret(s))")
                _rules_text(out, detail["inherit"], [{**r, "origin": {"kind": "folder", "path": path}} for r in detail["rules"]])
            return 0
        refusal = _view(options).folder_change_refusal(path, changes_rules)
        if refusal is not None:
            return _fail(out, f"no folder {_printable(path)}" if refusal["status"] == 404 else refusal["message"].replace(path, _printable(path)))
        put: dict[str, Any] = {}
        if description is not None:
            put["description"] = None if description == "none" else description
        if rules is not None:
            put["rules"] = rules
        elif _flag(command, "clear"):
            put["rules"] = []
        inherit = _inherit_arg(command)
        if inherit is not None:
            put["inherit"] = inherit
        await options.secrets.put_folder(path, put)
        await _audit(options, "secrets.folder.put", f"{path} (rules)" if changes_rules else path)
        if _flag(command, "json"):
            out.text(json.dumps(_folder_detail(options, path), ensure_ascii=False, separators=(",", ":")))
        else:
            out.success(f"Saved the folder {_printable(path)}.")
        return 0


class SecretsFolderSetProcessor(SecretsFolderProcessor):
    command = "folder-set"
    # Its base is read-only: this one changes something
    read_only = None
    description = "Makes or changes a folder: a description and the rules of everything below it (rules need secrets:admin or the admin right)"
    required_permissions = [SECRETS_WRITE]
    writes = True


class SecretsFolderRmProcessor(_SecretsProcessor):
    command = "folder-rm"
    destructive = True
    description = "Deletes an empty folder (no secret and no folder below it)"
    required_permissions = [SECRETS_WRITE]
    parameters = [CliCommandParameterDescriptor("path", "The folder", True, "string")]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdSecretsApiOptions) -> int:
        path = _path_arg(command)
        if not path:
            return _fail(out, "usage: secrets folder-rm <path>")
        person = _person_of(options)
        if not any(f["path"] == path for f in options.secrets.folder_records()) or not options.secrets.permit_folder(path, person, "read").allowed:
            return _fail(out, f"no folder {_printable(path)}")
        if not options.secrets.permit_folder(path, person, "admin").allowed:
            return _fail(out, f"you may not delete the folder {_printable(path)}")
        await options.secrets.delete_folder(path)
        await _audit(options, "secrets.folder.delete", path)
        out.success(f"Deleted the folder {_printable(path)}.")
        return 0


class SecretsFolderRenameProcessor(_SecretsProcessor):
    command = "folder-rename"
    description = "Renames a folder: its secrets move with it and the settings and connections that refer to them are rewritten"
    required_permissions = [SECRETS_ADMIN]
    parameters = [CliCommandParameterDescriptor("path", "The folder", True, "string"), CliCommandParameterDescriptor("to", "The new path", True, "string"), _JSON]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdSecretsApiOptions) -> int:
        path = _path_arg(command)
        to = (_text(command, "to") or "").strip("/")
        if not path or not to:
            return _fail(out, "usage: secrets folder-rename <path> --to <new path>")
        result = await options.secrets.rename_folder(path, to)
        await _audit(options, "secrets.folder.rename", f"{path} -> {to} ({result['renamed']} renamed)")
        if _flag(command, "json"):
            out.text(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
        else:
            out.success(f"Renamed {_printable(path)} to {_printable(to)}: {result['renamed']} secret(s) moved, {result['references']['updated']} reference(s) rewritten.")
            for u in result["unrewritten"]:
                out.info(f"{u['kind']} {_printable(u['name'])} still mentions an old name: change it by hand.")
        return 0


class SecretsRulesProcessor(_SecretsProcessor):
    command = "rules"
    read_only = True
    description = "Shows who may use, read, reveal, change and administer a secret"
    required_permissions = [SECRETS_READ]
    #: True for ``rules-set``, which changes the rules.
    writes = False
    parameters = [_NAME, *_RULE_PARAMS, _JSON]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdSecretsApiOptions) -> int:
        name = _name_of(command, out, "secrets rules <name> [--rule kind:id=actions] [--clear] [--no-inherit]", False)
        if not name:
            return 1
        rules = _parse_rules(command, out)
        changes = _changes_rules(command, rules)
        if not self.writes and changes:
            return _fail(out, "to change the rules use rules-set")
        if self.writes and not changes:
            return _fail(out, "give --rule kind:id=actions, --clear or --no-inherit")
        existing = await _view(options).describe(name)
        if existing is None:
            return _fail(out, f"no secret {_printable(name)}")
        if changes:
            if existing.managed:
                return _fail(out, f"{_printable(name)} is managed by the server and takes no rules")
            if not options.secrets.explicitly_granted(name, _person_of(options), "admin", False):
                return _fail(out, "changing the rules of a secret needs secrets:admin or the admin right on it")
            await options.secrets.set_rules(name, rules or [], _inherit_arg(command))
            await _audit(options, "secrets.rules", f"{name}: {len(rules or [])} rule(s){', not inherited' if _flag(command, 'no-inherit') else ''}")
        # What the route tells: only the folders this person may read
        access = _view(options).readable_access(name, options.secrets.explain_access(name))
        if _flag(command, "json"):
            out.text(json.dumps(access, ensure_ascii=False, separators=(",", ":")))
        else:
            _rules_text(out, access["inherit"], access["rules"])
        return 0


class SecretsRulesSetProcessor(SecretsRulesProcessor):
    command = "rules-set"
    # Its base is read-only: this one changes something
    read_only = None
    description = "Sets who may use, read, reveal, change and administer a secret (needs secrets:admin or the admin right on it)"
    required_permissions = [SECRETS_WRITE]
    writes = True


class SecretsAccessProcessor(_SecretsProcessor):
    command = "access"
    read_only = True
    description = "Who can do what with a secret: the rules that apply, or --check <kind:id> --action <action> for one subject"
    required_permissions = [SECRETS_READ]
    parameters = [
        _ENV,
        _NAME,
        CliCommandParameterDescriptor("check", "Ask for one subject: user:ann, group:dev, token:<id>, plugin:<id>, flow:<id>", False, "string"),
        CliCommandParameterDescriptor("action", f"The action asked about: {', '.join(QD_SECRET_ACTIONS)} (default read)", False, "string"),
        _JSON,
    ]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdSecretsApiOptions) -> int:
        name = _name_of(command, out, "secrets access <name> [--check <kind:id>] [--action <action>]")
        if not name:
            return 1
        check = _text(command, "check")
        if check is not None:
            action = _text(command, "action") or "read"
            if action not in QD_SECRET_ACTIONS:
                return _fail(out, f"action is one of {', '.join(QD_SECRET_ACTIONS)}")
            # The route's decision: not found for a secret that is hidden or not there (an administrator may check a name that is not there yet)
            checked = _view(options).check_access(name, check, action)
            if checked is None:
                return _fail(out, f"no secret {_printable(name)}")
            answer = {"name": name, "action": action, **checked}
            if _flag(command, "json"):
                out.text(json.dumps(answer, ensure_ascii=False, separators=(",", ":")))
            else:
                out.info(f"{check} {'may' if answer['allowed'] else 'may not'} {action} {_printable(name)} ({answer['reason']})")
            return 0
        access = await _view(options).explain_access(name)
        if access is None:
            return _fail(out, f"no secret {_printable(name)}")
        if _flag(command, "json"):
            out.text(json.dumps(access, ensure_ascii=False, separators=(",", ":")))
        else:
            _rules_text(out, access["inherit"], access["rules"])
        return 0


class SecretsEnvsProcessor(_SecretsProcessor):
    command = "envs"
    read_only = True
    description = "The environment this server runs in and the environments a secret can have a value for"
    required_permissions = [SECRETS_READ]
    parameters = [_JSON]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdSecretsApiOptions) -> int:
        answer = {"environment": options.secrets.environment or None, "environments": options.secrets.known_environments()}
        if _flag(command, "json"):
            out.text(json.dumps(answer, ensure_ascii=False, separators=(",", ":")))
        else:
            out.info(f"This server runs in {answer['environment']}." if answer["environment"] else "This server has no environment: it reads the base values.")
            out.info(f"Environments: {', '.join(answer['environments']) or '(none)'}")
        return 0


def _rows_table(out: CliOutput, rows: list[dict[str, Any]]) -> None:
    out.table(
        [[_printable(f"{r['name']} (was {r['originalName']})" if r.get("originalName") else r["name"]), r.get("environment") or "", r["action"], r["type"], _fields_text(r["fields"]), _printable(r.get("reason") or "")] for r in rows],
        [col.code("Name"), col.text("Env"), col.text("Action"), col.text("Type"), col.text("Fields"), col.text("Reason")],
    )
    c = count_rows(rows)
    out.info(f"{c['create']} to create, {c['update']} to change, {c['same']} unchanged, {c['invalid']} invalid")


def _names_arg(command: CliProcessCommand) -> Optional[list[str]]:
    raw = _text(command, "names")
    return [n for n in (n.strip() for n in raw.split(",")) if n] if raw else None


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _transfer_error(out: CliOutput, err: TransferRequestError) -> int:
    return _fail(out, "; ".join(f"{k}: {v}" for k, v in err.fields.items()))


async def _passphrase_of(command: CliProcessCommand, out: CliOutput, options: QdSecretsApiOptions) -> Optional[str]:
    """The passphrase of an export or a restore: from a file of the secrets-input folder or a prompt, never an argument."""
    file = _text(command, "passphrase-file")
    if file is not None:
        return re.sub(r"\r?\n$", "", _read_input_file(options, file).decode("utf-8", "replace"))
    if not out.interactive:
        _fail(out, "this terminal cannot ask for the passphrase: pass --passphrase-file <name> (a file of the secrets-input folder); a passphrase is never taken from an argument")
        return None
    value = await out.password("Passphrase")
    if not value:
        _fail(out, "no passphrase given")
        return None
    return value


def _slot_of(out: CliOutput, limits: Optional[dict[str, Any]], which: str, what: str) -> bool:
    """Takes a slot of a limit the router shares; false (after an error line) when there is none."""
    limit = (limits or {}).get(which)
    if limit is None:
        return True
    caller = get_qd_caller()
    key = getattr(caller, "user_name", None) or "anonymous"
    if limit.reserve(key) is not None:
        return True
    _fail(out, f"too many {what}: try again in {max(1, math.ceil(limit.retry_after_ms(key) / 60_000))} minute(s)")
    return False


class SecretsImportProcessor(_SecretsProcessor):
    command = "import"
    destructive = True
    description = "Imports a .env or JSON file of the secrets-input folder: a preview of what would be created or changed, and with --apply the writing"
    required_permissions = [SECRETS_WRITE]
    parameters = [
        CliCommandParameterDescriptor("file", "The file, a name inside the secrets-input folder of the data folder", True, "string"),
        CliCommandParameterDescriptor("format", "env or json (default: json for a .json file, else env)", False, "string"),
        CliCommandParameterDescriptor("folder", "Put the secrets in this folder", False, "string"),
        _ENV,
        CliCommandParameterDescriptor("type", "text (one secret per entry, default) or keyvalue (the whole file is one secret, named by --name)", False, "string"),
        CliCommandParameterDescriptor("name", "The name of the secret for --type keyvalue", False, "string"),
        CliCommandParameterDescriptor("keep-names", "Keep the keys as they are (default: lower case, _ becomes -)", False, "boolean"),
        CliCommandParameterDescriptor("names", "Only these rows (names, comma separated); default every row that is new or changed", False, "string"),
        CliCommandParameterDescriptor("comment", "Why (kept with the versions)", False, "string"),
        CliCommandParameterDescriptor("apply", "Write the rows; without it only the preview is shown", False, "boolean"),
        _JSON,
    ]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdSecretsApiOptions) -> int:
        file = _text(command, "file")
        if not file:
            return _fail(out, "usage: secrets import --file <name> [--format env|json] [--folder <path>] [--env <name>] [--apply]")
        env = _env_arg(command)
        try:
            content = _read_input_file(options, file).decode("utf-8", "replace")
            fmt = _text(command, "format") or ("json" if file.lower().endswith(".json") else "env")
            caller = get_qd_caller()
            by = getattr(caller, "user_name", None) or "anonymous"
            body: dict[str, Any] = {"format": fmt, "content": content}
            for key in ("folder", "type", "name"):
                if _text(command, key):
                    body[key] = _text(command, key)
            if env:
                body["env"] = env
            body["keepNames"] = _flag(command, "keep-names")
            plan = await build_import(_view(options), body, by, _text(command, "comment"))
            if not _flag(command, "apply"):
                if _flag(command, "json"):
                    out.text(_json_text({"items": plan.rows, "counts": count_rows(plan.rows)}))
                else:
                    _rows_table(out, plan.rows)
                return 0
            result = await apply_transfer(_view(options), plan, _names_arg(command))
            await _audit(options, "secrets.import", f"{result['created']} created, {result['updated']} updated, {result['same']} unchanged")
            await _audit_items("secrets.import.item", options, [{**i, "what": "created" if i["action"] == "create" else "updated"} for i in result["items"] if i["action"] in ("create", "update")])
            if _flag(command, "json"):
                out.text(_json_text(result))
            else:
                out.success(f"Imported: {result['created']} created, {result['updated']} changed, {result['same']} unchanged.")
            return 0
        except TransferRequestError as err:
            return _transfer_error(out, err)


class SecretsExportProcessor(_SecretsProcessor):
    command = "export"
    description = "Exports secrets as a file encrypted with a passphrase (written to the secrets-input folder); there is no plain export"
    required_permissions = [SECRETS_ADMIN]
    parameters = [
        CliCommandParameterDescriptor("passphrase-file", "A file of the secrets-input folder that holds the passphrase (at least 12 characters); without it you are asked", False, "string"),
        CliCommandParameterDescriptor("paths", "Only these secrets and folders (comma separated); default all", False, "string"),
        CliCommandParameterDescriptor("history", "Include the older versions", False, "boolean"),
        _JSON,
    ]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdSecretsApiOptions) -> int:
        directory = options.input_dir
        if not directory:
            return _fail(out, "exporting to a file is not available on this server")
        passphrase = await _passphrase_of(command, out, options)
        if passphrase is None:
            return 1
        if utf16_length(passphrase) < SECRET_EXPORT_MIN_PASSPHRASE:
            return _fail(out, f"the passphrase needs at least {SECRET_EXPORT_MIN_PASSPHRASE} characters")
        raw = _text(command, "paths")
        paths = [p for p in (p.strip() for p in raw.split(",")) if p] if raw else None
        if paths and any(not is_valid_secret_name(re.sub(r"^/+|/+$", "", p)) for p in paths):
            return _fail(out, "paths are secret names or folders")
        if not _slot_of(out, options.transfer_limits, "exports", "exports"):
            return 1
        history = _flag(command, "history")
        found = _view(options).export_items(paths if paths else None, history)
        items, skipped = found["items"], found["skipped"]
        if not items:
            return _fail(out, "there is nothing to export")
        plain = _json_text({"format": 1, "exportedAt": iso_of_ms(time.time() * 1000), "items": items})
        file = await seal_export_file(plain, passphrase)
        details = f"{len(items)} secret(s){f', {skipped} unreadable left out' if skipped else ''}{f', paths {chr(32).join(paths)}' if paths else ''}{', with history' if history else ''}"
        if not await _audit_now(options, "secrets.export", details):
            return _fail(out, "the export could not be audited, so the file is not written")
        audited = [True]

        async def _write(event: str, details_: str) -> None:
            audited[0] = (await _audit_now(options, event, details_)) and audited[0]

        await audit_transfer_items(_write, "secrets.export.item", [{"name": str(i["name"]), **({"environment": i["environment"]} if i.get("environment") else {}), "what": "exported"} for i in items])
        if not audited[0]:
            return _fail(out, "the export could not be audited, so the file is not written")
        os.makedirs(directory, mode=0o700, exist_ok=True)
        day = time.strftime("%Y-%m-%d", time.gmtime())
        name = f"secrets-{day}.qd"
        i = 2
        while os.path.exists(os.path.join(directory, name)):
            name = f"secrets-{day}-{i}.qd"
            i += 1
        fd = os.open(os.path.join(directory, name), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(file)
        if _flag(command, "json"):
            out.text(_json_text({"count": len(items), "skipped": skipped, "file": name}))
        else:
            out.success(f"Exported {len(items)} secret(s) to {name} in the secrets-input folder. Keep the passphrase: without it the file cannot be opened.")
        return 0


class SecretsRestoreFileProcessor(_SecretsProcessor):
    command = "restore-file"
    destructive = True
    description = "Restores secrets from an export file of the secrets-input folder: a preview (what would be created or overwritten), and with --apply the writing, all or nothing"
    required_permissions = [SECRETS_ADMIN]
    parameters = [
        CliCommandParameterDescriptor("file", "The export file, a name inside the secrets-input folder", True, "string"),
        CliCommandParameterDescriptor("passphrase-file", "A file of the secrets-input folder that holds the passphrase; without it you are asked", False, "string"),
        CliCommandParameterDescriptor("names", "Only these secrets (names, comma separated; their environments come along); default all", False, "string"),
        CliCommandParameterDescriptor("comment", "Why (kept with the versions)", False, "string"),
        CliCommandParameterDescriptor("apply", "Write the rows; without it only the preview is shown", False, "boolean"),
        _JSON,
    ]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdSecretsApiOptions) -> int:
        file = _text(command, "file")
        if not file:
            return _fail(out, "usage: secrets restore-file --file <name> [--passphrase-file <name>] [--apply]")
        try:
            content = _read_input_file(options, file).decode("utf-8", "replace")
            passphrase = await _passphrase_of(command, out, options)
            if passphrase is None:
                return 1
            if not _slot_of(out, options.transfer_limits, "openings", "tries at opening a file"):
                return 1
            try:
                plain = await open_export_file(content, passphrase)
            except SecretExportFileError as err:
                return _fail(out, str(err))
            caller = get_qd_caller()
            plan: TransferPlan = await build_restore(_view(options), items_of_export(plain)["items"], getattr(caller, "user_name", None) or "anonymous", _text(command, "comment"))
            if not _flag(command, "apply"):
                counts = count_rows(plan.rows)
                if _flag(command, "json"):
                    out.text(_json_text({"items": plan.rows, "counts": counts, "overwrites": counts["update"], "total": len(plan.rows), "historyRestored": False}))
                else:
                    _rows_table(out, plan.rows)
                    if counts["update"]:
                        out.info(f"{counts['update']} existing secret(s) would be overwritten.")
                return 0
            result = await apply_transfer(_view(options), plan, _names_arg(command))
            await _audit(options, "secrets.restore.file", f"{result['created']} created, {result['updated']} overwritten, {result['same']} unchanged")
            await _audit_items("secrets.restore.file.item", options, [{**i, "what": "created" if i["action"] == "create" else "overwritten"} for i in result["items"] if i["action"] in ("create", "update")])
            if _flag(command, "json"):
                out.text(_json_text({**result, "historyRestored": False}))
            else:
                out.success(f"Restored: {result['created']} created, {result['updated']} overwritten, {result['same']} unchanged. The older versions in the file are not restored.")
            return 0
        except TransferRequestError as err:
            return _transfer_error(out, err)


class SecretsMigrateProcessor(_SecretsProcessor):
    command = "migrate"
    destructive = True
    description = "Moves the secret settings that hold plain text into the vault (safe to repeat)"
    required_permissions = [SECRETS_ADMIN]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdSecretsApiOptions) -> int:
        result = await options.migrate()
        await _audit(options, "secrets.migrate", f"{result['moved']} moved, {result['failed']} failed")
        if result["failed"]:
            out.warning(f"{result['moved']} setting(s) moved, {result['failed']} failed (see the server log).")
        else:
            out.success(f"{result['moved']} setting(s) moved into the vault.")
        return 1 if result["failed"] else 0


class SecretsRekeyProcessor(_SecretsProcessor):
    command = "rekey"
    destructive = True
    description = "Wraps the data keys of the secrets under the current master key (values are not re-encrypted)"
    required_permissions = [SECRETS_ADMIN]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdSecretsApiOptions) -> int:
        result = await options.secrets.rekey()
        await _audit(options, "secrets.rekey", f"{result['rewrapped']} re-wrapped, {result['unreadable']} unreadable")
        unreadable = f", {result['unreadable']} unreadable (their key is not known)" if result["unreadable"] else ""
        out.success(f"{result['rewrapped']} secret(s) re-wrapped{unreadable}.")
        return 0


# Mounts of external backends (spec 1b.8)


def _mounts_of(options: QdSecretsApiOptions, out: CliOutput) -> Any:
    if options.mounts is not None:
        return options.mounts
    _fail(out, "this server has no mounts")
    return None


class SecretsMountsProcessor(_SecretsProcessor):
    command = "mounts"
    read_only = True
    description = "Lists the mounts: folders of the vault that hold the secrets of an external backend, with their state"
    required_permissions = [SECRETS_READ]
    parameters = [_JSON]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdSecretsApiOptions) -> int:
        mounts = _mounts_of(options, out)
        if mounts is None:
            return 1
        # What the route tells: the mounts under folders this person may read, without their addresses and credentials
        shown = [mine for info in mounts.list()["items"] if (mine := await _view(options).mount_seen(info)) is not None]
        result = {"items": shown, "total": len(shown)}
        if _flag(command, "json"):
            out.text(_json_text(result))
            return 0
        out.table(
            [
                [_printable(m["id"]), _printable(m["path"]), _printable(m["backend"]), m["state"], m["count"], "read-only" if m["readOnly"] or not m["writable"] else "read-write",
                 _printable(m.get("lastRefreshAt") or ""), _printable(m.get("lastError") or "")]
                for m in result["items"]
            ],
            [col.code("Mount"), col.code("Path"), col.text("Backend"), col.text("State"), col.number("Secrets"), col.text("Access"), col.text("Last read"), col.text("Last error")],
        )
        return 0


class SecretsMountBackendsProcessor(_SecretsProcessor):
    command = "mount-backends"
    read_only = True
    description = "Lists the kinds of external vault this server can mount, with what each takes"
    required_permissions = [SECRETS_READ]
    parameters = [_JSON]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdSecretsApiOptions) -> int:
        mounts = _mounts_of(options, out)
        if mounts is None:
            return 1
        items = [
            {"id": b["id"], "title": b["title"], "capabilities": b["capabilities"],
             "fields": [{"key": f.key, "type": f.type, "required": f.validation is not None and f.validation.required is True} for f in b["settings"]]}
            for b in mounts.backends()
        ]
        if _flag(command, "json"):
            out.text(_json_text(items))
            return 0
        if not items:
            out.info("No backend is installed: add a plugin such as secrets-hashicorp, secrets-aws or secrets-azure.")
        else:
            out.table(
                [
                    [_printable(b["id"]), _printable(b["title"]), "yes" if b["capabilities"]["write"] else "no", "yes" if b["capabilities"]["versions"] else "no",
                     _printable(", ".join(f"{f['key']}{'*' if f['required'] else ''}" for f in b["fields"]))]
                    for b in items
                ],
                [col.code("Backend"), col.text("Title"), col.text("Write"), col.text("Versions"), col.text("Settings")],
            )
        return 0


_MOUNT_PARAMS = [
    CliCommandParameterDescriptor("backend", "The kind of vault (see mount-backends)", True, "string"),
    CliCommandParameterDescriptor("id", "The name of the mount (default: the path with - for /)", False, "string"),
    CliCommandParameterDescriptor("setting", "A setting of the backend as key=value (several with commas): addresses, regions, names; never a credential", False, "string"),
    CliCommandParameterDescriptor("secret", "A credential of the backend: its key (asked without echo), key=@file (a file of the secrets-input folder) or key=secret://name (a shared secret)", False, "string"),
    CliCommandParameterDescriptor("refresh-seconds", "How often the secrets are read again (30 to 86400, default 300)", False, "string"),
    CliCommandParameterDescriptor("max-stale-seconds", "How long the last values are served when the backend cannot be reached (default 86400)", False, "string"),
    CliCommandParameterDescriptor("read-only", "Never write to the backend", False, "boolean"),
    CliCommandParameterDescriptor("description", "What the mount is for", False, "string"),
    _JSON,
]


async def _mount_settings(command: CliProcessCommand, out: CliOutput, options: QdSecretsApiOptions) -> Optional[dict[str, Any]]:
    """The settings of a mount from ``--setting`` and ``--secret`` (a credential is asked for without echo or read from a file, never taken from an argument)."""

    def listed(name: str) -> list[str]:
        raw = (command.args or {}).get(name)
        items = raw if isinstance(raw, list) else [raw] if isinstance(raw, str) else []
        return [v for v in (p.strip() for item in items for p in str(item).split(",")) if v]

    settings: dict[str, Any] = {}
    for entry in listed("setting"):
        at = entry.find("=")
        if at <= 0:
            _fail(out, f"--setting is key=value (got {_printable(entry)})")
            return None
        value = entry[at + 1:]
        settings[entry[:at]] = True if value == "true" else False if value == "false" else int(value) if re.fullmatch(r"-?\d+", value) else value
    for entry in listed("secret"):
        at = entry.find("=")
        key = entry if at < 0 else entry[:at]
        source = None if at < 0 else entry[at + 1:]
        if source is not None and source.startswith("@"):
            settings[key] = re.sub(r"\r?\n\Z", "", _read_input_file(options, source[1:]).decode("utf-8"))
        elif source is not None and source.startswith("secret://"):
            settings[key] = {"secretRef": source[len("secret://"):]}
        elif source is None:
            if not out.interactive:
                _fail(out, f"this terminal cannot ask for {_printable(key)}: pass --secret {_printable(key)}=@<file> (a file of the secrets-input folder)")
                return None
            value = await out.password(f"{_printable(key)}")
            if not value:
                _fail(out, f"no value given for {_printable(key)}")
                return None
            settings[key] = value
        else:
            _fail(out, "--secret is a key (asked without echo), key=@file or key=secret://name: a credential is never taken from an argument")
            return None
    return settings


def _whole_arg(command: CliProcessCommand, name: str) -> Optional[int]:
    raw = (command.args or {}).get(name)
    if raw is None or raw is False:
        return None
    n = raw if isinstance(raw, int) and not isinstance(raw, bool) else int(raw) if isinstance(raw, str) and re.fullmatch(r"\d+", raw) else None
    return n if n is not None else -1


def _mount_fields_error(out: CliOutput, err: QdSecretMountError) -> int:
    return _fail(out, "; ".join(f"{_printable(k)} {v}" for k, v in err.fields.items()))


class SecretsMountAddProcessor(_SecretsProcessor):
    command = "mount-add"
    description = "Mounts an external vault at a folder of the vault: its secrets appear there (read at start and on its interval, kept in memory only)"
    required_permissions = [SECRETS_ADMIN]
    parameters = [CliCommandParameterDescriptor("path", "The folder to mount at (vault/prod)", True, "string"), *_MOUNT_PARAMS]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdSecretsApiOptions) -> int:
        mounts = _mounts_of(options, out)
        if mounts is None:
            return 1
        positionals = get_positionals(command)
        mount_path = re.sub(r"^/+|/+\Z", "", _text(command, "path") or (positionals[0] if positionals else ""))
        backend = _text(command, "backend")
        if not mount_path or not backend:
            return _fail(out, "usage: secrets mount-add <path> --backend <id> [--setting key=value] [--secret key] [--read-only]")
        try:
            settings = await _mount_settings(command, out, options)
            if settings is None:
                return 1
            refresh, stale = _whole_arg(command, "refresh-seconds"), _whole_arg(command, "max-stale-seconds")
            given: dict[str, Any] = {"path": mount_path, "backend": backend, "settings": settings}
            if _text(command, "id"):
                given["id"] = _text(command, "id")
            if _text(command, "description"):
                given["description"] = _text(command, "description")
            if refresh is not None:
                given["refreshSeconds"] = refresh
            if stale is not None:
                given["maxStaleSeconds"] = stale
            if _flag(command, "read-only"):
                given["readOnly"] = True
            info = await mounts.create(given)
            await _audit(options, "secrets.mount.create", f"{info['id']} ({info['path']})")
            if _flag(command, "json"):
                out.text(_json_text(info))
            else:
                error = f" ({_printable(info['lastError'])})" if info.get("lastError") else ""
                out.success(f"Mounted {_printable(info['backend'])} at {_printable(info['path'])} as {_printable(info['id'])}: {info['state']}, {info['count']} secret(s){error}.")
            return 0
        except QdSecretMountError as err:
            if err.fields:
                return _mount_fields_error(out, err)
            raise


class SecretsMountTestProcessor(_SecretsProcessor):
    command = "mount-test"
    description = "Tries a saved mount (its id), or a backend with settings before saving it (--backend); a message never holds a credential"
    required_permissions = [SECRETS_ADMIN]
    parameters = [
        CliCommandParameterDescriptor("mount", "The id of a saved mount", False, "string"),
        *[CliCommandParameterDescriptor("backend", "Without a saved mount: the kind of vault to try", False, "string") if p.name == "backend" else p for p in _MOUNT_PARAMS],
    ]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdSecretsApiOptions) -> int:
        mounts = _mounts_of(options, out)
        if mounts is None:
            return 1
        positionals = get_positionals(command)
        id_ = _text(command, "mount") or (positionals[0] if positionals else None)
        backend = _text(command, "backend")
        if not id_ and not backend:
            return _fail(out, "usage: secrets mount-test <id>  or  secrets mount-test --backend <id> [--setting key=value] [--secret key]")
        limit = options.mount_tests
        caller = get_qd_caller()
        actor = getattr(caller, "user_name", None) or "anonymous"
        if limit is not None and limit.reserve(actor) is None:
            return _fail(out, "too many tests: try again in a minute")
        try:
            settings = None if id_ else await _mount_settings(command, out, options)
            if not id_ and settings is None:
                return 1
            result = await mounts.test(id_ or {"backend": backend, "settings": settings})
            await _audit(options, "secrets.mount.test", id_ or f"(unsaved {backend})")
            if _flag(command, "json"):
                out.text(_json_text(result))
            elif result["ok"]:
                version = f", {_printable(result['serverVersion'])}" if result.get("serverVersion") else ""
                count = f", {result['secrets']} secret(s)" if result.get("secrets") is not None else ""
                out.success(f"OK{version}{count} ({result['latencyMs']} ms).")
            else:
                out.error(f"Failed: {_printable(result.get('message') or 'no answer')}")
            return 0 if result["ok"] else 1
        except QdSecretMountError as err:
            if err.fields:
                return _mount_fields_error(out, err)
            raise


class SecretsMountRefreshProcessor(_SecretsProcessor):
    command = "mount-refresh"
    description = "Reads a mount's backend now instead of at the next interval"
    required_permissions = [SECRETS_ADMIN]
    parameters = [CliCommandParameterDescriptor("mount", "The id of the mount", True, "string"), _JSON]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdSecretsApiOptions) -> int:
        mounts = _mounts_of(options, out)
        if mounts is None:
            return 1
        positionals = get_positionals(command)
        id_ = _text(command, "mount") or (positionals[0] if positionals else None)
        if not id_:
            return _fail(out, "usage: secrets mount-refresh <id>")
        info = await mounts.refresh(id_)
        await _audit(options, "secrets.mount.refresh", id_)
        if _flag(command, "json"):
            out.text(_json_text(info))
        elif info["state"] == "ok":
            out.success(f"Read {info['count']} secret(s) from {_printable(info['backend'])}.")
        else:
            out.error(f"{_printable(info['id'])} is {info['state']}: {_printable(info.get('lastError') or 'the backend did not answer')}")
        return 0 if info["state"] == "ok" else 1


class SecretsMountRmProcessor(_SecretsProcessor):
    command = "mount-rm"
    destructive = True
    description = "Removes a mount: its secrets leave the vault (the backend is not touched); its credentials are deleted"
    required_permissions = [SECRETS_ADMIN]
    parameters = [CliCommandParameterDescriptor("mount", "The id of the mount", True, "string")]

    async def run(self, command: CliProcessCommand, out: CliOutput, options: QdSecretsApiOptions) -> int:
        mounts = _mounts_of(options, out)
        if mounts is None:
            return 1
        positionals = get_positionals(command)
        id_ = _text(command, "mount") or (positionals[0] if positionals else None)
        if not id_:
            return _fail(out, "usage: secrets mount-rm <id>")
        was = mounts.get(id_)
        if not await mounts.delete(id_):
            return _fail(out, f"there is no mount {_printable(id_)}")
        await _audit(options, "secrets.mount.delete", f"{id_} ({was['path'] if was else '?'})")
        out.success(f"Removed the mount {_printable(id_)}.")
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
            SecretsVersionsProcessor(options), SecretsRestoreProcessor(options), SecretsRotateProcessor(options), SecretsGenerateProcessor(options),
            SecretsActivityProcessor(options),
            SecretsFoldersProcessor(options), SecretsFolderProcessor(options), SecretsFolderSetProcessor(options), SecretsFolderRmProcessor(options), SecretsFolderRenameProcessor(options),
            SecretsRulesProcessor(options), SecretsRulesSetProcessor(options), SecretsAccessProcessor(options), SecretsEnvsProcessor(options),
            SecretsMountsProcessor(options), SecretsMountBackendsProcessor(options), SecretsMountAddProcessor(options), SecretsMountTestProcessor(options),
            SecretsMountRefreshProcessor(options), SecretsMountRmProcessor(options),
            SecretsImportProcessor(options), SecretsExportProcessor(options), SecretsRestoreFileProcessor(options), SecretsMigrateProcessor(options), SecretsRekeyProcessor(options),
        ]

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return self._processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Without a sub-command: the status (the root has no permission of its own, so it is checked here)."""
        if not _holds(SECRETS_READ):
            return _fail(out, f"forbidden: missing permission {SECRETS_READ}")
        return await self._status.handle_output(command, out)
