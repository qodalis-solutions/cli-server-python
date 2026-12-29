"""Import and restore: the preview rows and the chosen ones written (spec 1b.7).  The answers hold no value.  Port of the Node ``secrets-transfer.ts``.

A row is a plain dict in the order ``name``, ``environment`` (when there is one), ``action``, ``reason`` (an invalid one), ``type``, ``fields`` (the names of the
fields, never a value); ``action`` is ``create``, ``update``, ``same`` or ``invalid``."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Optional

from qodalis_cli_server_abstractions import (
    CliSecretError,
    CliSecretPut,
    SecretFieldsError,
    SecretForbiddenError,
    SecretNotFoundError,
    is_valid_secret_environment,
    secret_key,
)
from qodalis_cli_server_abstractions.js_compat import utf16_length

from .secret_transfer import SECRET_TRANSFER_MAX_CHARS, entries_of_json, import_name, import_name_problem, parse_env

TRANSFER_ACTIONS = ("create", "update", "same", "invalid")


@dataclass
class TransferPlan:
    #: The rows of the preview.
    rows: list[dict[str, Any]] = field(default_factory=list)
    #: What is written for a row that is ``create`` or ``update``, by the row's index: ``(key, put)``.
    writes: dict[int, tuple[str, CliSecretPut]] = field(default_factory=dict)


@dataclass
class CheckedImport:
    """An import body, checked."""

    format: str
    content: str
    type: str = "text"
    keep_names: bool = False
    folder: Optional[str] = None
    env: Optional[str] = None
    name: Optional[str] = None


class TransferRequestError(SecretFieldsError):
    """A refusal of the request itself (not of a row): becomes a 400 with ``fields``."""


def count_rows(rows: list[dict[str, Any]]) -> dict[str, int]:
    counts = {"create": 0, "update": 0, "same": 0, "invalid": 0}
    for r in rows:
        counts[r["action"]] += 1
    return counts


def _reason_of(err: BaseException) -> str:
    """The reason a write was refused, as a row says it: the vault's message, or one line for "not allowed or not there"."""
    if isinstance(err, (SecretNotFoundError, SecretForbiddenError)):
        return "you may not write here"
    if isinstance(err, SecretFieldsError):
        return "; ".join(f"{k}: {v}" for k, v in err.fields.items())
    if isinstance(err, CliSecretError):
        return str(err)
    raise err


async def _judge(view: Any, key: str, put: CliSecretPut) -> dict[str, Any]:
    try:
        p = await view.preview_put(key, put)
        return {"action": p["action"], "type": p["type"], "fields": p["fields"]}
    except CliSecretError as err:
        return {"action": "invalid", "reason": _reason_of(err), "type": put.type or "text", "fields": list((put.fields or {}).keys())}


def check_import_body(body: dict[str, Any]) -> CheckedImport:
    """The import body, checked; raises :class:`TransferRequestError` naming the field."""
    problems: dict[str, str] = {}
    fmt = body.get("format")
    if fmt != "env" and fmt != "json":
        problems["format"] = "must be env or json"
    content = body.get("content")
    if not isinstance(content, str):
        problems["content"] = "must be the text of the file"
    elif utf16_length(content) > SECRET_TRANSFER_MAX_CHARS:
        problems["content"] = "is too large"
    if "folder" in body and not isinstance(body["folder"], str):
        problems["folder"] = "must be a path"
    if "env" in body and body["env"] != "" and (not isinstance(body["env"], str) or not is_valid_secret_environment(body["env"])):
        problems["env"] = "must be an environment name"
    if "type" in body and body["type"] != "text" and body["type"] != "keyvalue":
        problems["type"] = "must be text or keyvalue"
    if "name" in body and not isinstance(body["name"], str):
        problems["name"] = "must be text"
    if problems:
        raise TransferRequestError(problems)
    folder, env, name = body.get("folder"), body.get("env"), body.get("name")
    return CheckedImport(
        format=fmt, content=content, type=body.get("type") or "text", keep_names=body.get("keepNames") is True,
        folder=folder if isinstance(folder, str) and folder else None, env=env if isinstance(env, str) and env else None,
        name=name if isinstance(name, str) and name else None,
    )


def _row(name: str, action: str, reason: str, type_: str) -> dict[str, Any]:
    return {"name": name, "action": action, "reason": reason, "type": type_, "fields": []}


async def build_import(view: Any, raw: dict[str, Any], by: str, comment: Optional[str] = None) -> TransferPlan:
    """The rows an import file makes (and what writing each would put): one per entry, or one for the whole file with ``type: keyvalue``."""
    body = check_import_body(raw)
    parsed = parse_env(body.content) if body.format == "env" else entries_of_json(body.content)
    plan = TransferPlan()
    rows, writes = plan.rows, plan.writes

    def put_of(**more: Any) -> CliSecretPut:
        return CliSecretPut(by=by, **({"comment": comment} if comment else {}), **more)

    def add(row: dict[str, Any], write: Optional[tuple[str, CliSecretPut]] = None) -> None:
        if write is not None and row["action"] != "invalid":
            writes[len(rows)] = write
        rows.append(row)

    def error_name(line: int) -> str:
        return f"(line {line})" if line > 0 else "(file)"

    if body.type == "keyvalue":
        for e in parsed.errors:
            add(_row(error_name(e.line), "invalid", e.reason, "keyvalue"))
        name = import_name(body.name, body.folder, True) if body.name else None
        if not name:
            add(_row("(file)", "invalid", "a keyvalue import needs name: the name of the secret", "keyvalue"))
        elif not parsed.entries:
            add(_row(name, "invalid", "the file has no entries", "keyvalue"))
        else:
            key = secret_key(name, body.env)
            put = put_of(type="keyvalue", fields={e.key: e.value for e in parsed.entries})
            j = await _judge(view, key, put)
            add({"name": name, **({"environment": body.env} if body.env else {}), **j}, (key, put))
        return plan

    # Entries and the lines that are not entries (rows too, named by their line), in the order of the file
    lines = sorted([(e.line, e, None) for e in parsed.entries] + [(e.line, None, e) for e in parsed.errors], key=lambda t: t[0])
    seen: set[str] = set()
    for _, entry, error in lines:
        if error is not None:
            add(_row(error_name(error.line), "invalid", error.reason, "text"))
            continue
        name = import_name(entry.key, body.folder, body.keep_names)
        problem = import_name_problem(name) or ("the same name as another row" if name in seen else None)
        if problem:
            add(_row(name, "invalid", problem, "text"))
            continue
        seen.add(name)
        key = secret_key(name, body.env)
        put = put_of(type="text", value=entry.value)
        j = await _judge(view, key, put)
        add({"name": name, **({"originalName": entry.key} if name.rsplit("/", 1)[-1] != entry.key else {}), **({"environment": body.env} if body.env else {}), **j, "fields": []}, (key, put))
    return plan


async def build_restore(view: Any, items: list[dict[str, Any]], by: str, comment: Optional[str] = None) -> TransferPlan:
    """The rows of a restore file: what each record would do on this server."""
    plan = TransferPlan()
    # Bases are written before the values of their environments
    ordered = sorted(items, key=lambda i: 1 if i.get("environment") else 0)
    creating: set[str] = set()
    for item in ordered:
        environment = item.get("environment") or None
        key = secret_key(str(item["name"]), item.get("environment"))
        type_ = item.get("type")
        type_ = "text" if type_ is None else type_
        # A file is a document anyone can edit: what is not text where text belongs is a row that cannot be written, never a crash
        odd = ("description must be text" if item.get("description") is not None and not isinstance(item.get("description"), str) else None) or (
            "owner must be text" if item.get("owner") is not None and not isinstance(item.get("owner"), str) else None)
        if odd:
            plan.rows.append({"name": str(item["name"]), **({"environment": environment} if environment else {}), "action": "invalid", "reason": odd, "type": "text", "fields": []})
            continue
        raw_fields = item.get("fields")
        fields = raw_fields if isinstance(raw_fields, dict) else {}
        more: dict[str, Any] = {}
        if not environment:
            more["description"] = "" if item.get("description") is None else item["description"]
            more["owner"] = item.get("owner")
        if item.get("expiresAt"):
            more["expires_at"] = item["expiresAt"]
        if item.get("rotateEveryDays"):
            more["rotate_every_days"] = item["rotateEveryDays"]
        if item.get("onExpiry"):
            more["on_expiry"] = item["onExpiry"]
        put = CliSecretPut(by=by, **({"comment": comment} if comment else {}), type=type_, **({"value": fields.get("value")} if type_ == "text" else {"fields": fields}), **more)
        if environment and item["name"] in creating:
            # The base comes with the file: its value for the environment is judged by its content alone
            j = {"action": "create", "type": type_, "fields": [] if type_ == "text" else list(fields.keys())}
        else:
            j = await _judge(view, key, put)
        if not environment and j["action"] == "create":
            creating.add(item["name"])
        row = {"name": str(item["name"]), **({"environment": environment} if environment else {}), **j, "fields": [] if type_ == "text" else j["fields"]}
        if j["action"] != "invalid":
            plan.writes[len(plan.rows)] = (key, put)
        plan.rows.append(row)
    return plan


async def apply_transfer(view: Any, plan: TransferPlan, names: Optional[list[str]]) -> dict[str, Any]:
    """Writes the chosen rows (by name: a name takes its environments with it; none: every row) all together.  A chosen row that is invalid stops
    everything: nothing is written.  Raises :class:`TransferRequestError` for a name no row has.
    ``{"created", "updated", "same", "total", "items": [{"name", "environment"?, "action"}]}``."""
    if names is not None:
        known = {r["name"] for r in plan.rows}
        unknown = [n for n in names if n not in known]
        if unknown:
            raise TransferRequestError({"names": f"no row named {', '.join(json.dumps(n, ensure_ascii=False) for n in unknown)}"})
    chosen = [(index, row) for index, row in enumerate(plan.rows) if names is None or row["name"] in names]
    invalid = [row for _, row in chosen if row["action"] == "invalid"]
    if invalid:
        raise TransferRequestError({"names": "; ".join(f"{row['name']}: {row.get('reason') or 'invalid'}" for row in invalid)})
    to_write = [plan.writes[index] for index, row in chosen if row["action"] in ("create", "update")]
    await view.put_many(to_write)
    result: dict[str, Any] = {"created": 0, "updated": 0, "same": 0, "total": len(chosen), "items": []}
    for _, row in chosen:
        if row["action"] == "create":
            result["created"] += 1
        elif row["action"] == "update":
            result["updated"] += 1
        else:
            result["same"] += 1
        result["items"].append({"name": row["name"], **({"originalName": row["originalName"]} if row.get("originalName") else {}), **({"environment": row["environment"]} if row.get("environment") else {}), "action": row["action"]})
    return result


def items_of_export(plain: str) -> dict[str, Any]:
    """The records of an export file's plain text, checked: ``{"items": [...], "exportedAt"?}``.  Raises :class:`TransferRequestError` when it is not what
    an export holds."""
    try:
        doc = json.loads(plain)
    except ValueError:
        raise TransferRequestError({"file": "does not hold secrets"}) from None
    fmt = doc.get("format") if isinstance(doc, dict) else None
    if not isinstance(doc, dict) or isinstance(fmt, bool) or fmt != 1 or not isinstance(doc.get("items"), list):
        raise TransferRequestError({"file": "does not hold secrets"})
    items = [i for i in doc["items"] if isinstance(i, dict) and isinstance(i.get("name"), str)]
    return {"items": items, **({"exportedAt": doc["exportedAt"]} if isinstance(doc.get("exportedAt"), str) else {})}
