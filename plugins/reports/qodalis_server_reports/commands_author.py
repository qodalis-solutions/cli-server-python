"""The authoring half of the ``reports`` commands (contract section 12): ``create`` as a prompt wizard, ``edit`` and the scriptable
``set``, ``params``, ``datasets``, ``blocks``, ``import``, ``duplicate``, ``rm`` and ``schedules add|rm|enable|disable|run``.
Every prompt has a flag of the same name; a flag given is never asked, and a value nobody can be asked for is a usage error."""

from __future__ import annotations

import asyncio
import copy
import json
import re
from typing import Any, Dict, List, Optional

from qodalis_server_abstractions import CliCommandParameterDescriptor as Param, CliOutput, CliProcessCommand, col

from .commands_common import (
    AGGREGATES, BUCKETS, CHANNELS, CHART_KINDS, CRON_PRESETS, OPERATORS, PARAMETER_TYPES, TIME_ZONES, JSON_FLAG, YES_FLAG,
    Cancelled, Group, ReportsProcessor, UsageError, arg, args_all, ask_confirm, ask_multi, ask_select, ask_text, confirm_destructive,
    csv, file_storage_of, flag, has, permission_options, positionals, run_args, split_groups, terminal_caller,
)
from .model import ReportError

Json = Dict[str, Any]
_DATE_TYPES = ("date", "datetime", "timestamp", "timestamptz", "time")
_NONE = "(none)"
_NEW = "+ New…"


def is_date_type(t: Optional[str]) -> bool:
    return bool(t) and any(w in str(t).lower() for w in _DATE_TYPES)


def is_number_type(t: Optional[str]) -> bool:
    return bool(t) and any(w in str(t).lower() for w in ("int", "num", "dec", "float", "double", "real", "money", "serial"))


# --- parameters -------------------------------------------------------------------------------------------------------

def _default_of(type_: str, text: Optional[str]) -> Any:
    if text is None or text == "":
        return None
    if type_ == "integer":
        return int(text)
    if type_ == "number":
        return float(text)
    if type_ == "boolean":
        return text.lower() in ("true", "1", "yes")
    if type_ == "multiEnum":
        return csv(text)
    return text


def parse_param_def(text: str, options: Dict[str, List[Json]]) -> Json:
    """``key:type[:default]``; ``options`` (key to its options, see :func:`parse_options`) feeds enum and multiEnum."""
    parts = text.split(":", 2)
    if len(parts) < 2 or not parts[0] or parts[1] not in PARAMETER_TYPES:
        raise UsageError(f'--param-def needs key:type[:default] with a type of {", ".join(PARAMETER_TYPES)}, got "{text}"')
    key, type_ = parts[0], parts[1]
    p: Json = {"key": key, "label": key, "type": type_}
    try:
        default = _default_of(type_, parts[2] if len(parts) > 2 else None)
    except ValueError:
        raise UsageError(f'--param-def "{text}": the default is not a {type_}') from None
    if default is not None:
        p["default"] = default
    if type_ in ("enum", "multiEnum"):
        values = options.get(key)
        if not values:
            raise UsageError(f'--param-def "{key}": an {type_} needs its options: --param-options "{key}=a,b,c"')
        p["options"] = values
    return p


def parse_options(text: Optional[str]) -> List[Json]:
    """``a,b,c`` or ``a=Label A,b=Label B``: comma separated values of an enum, each optionally ``value=Label``."""
    out: List[Json] = []
    for part in csv(text):
        value, eq, label = part.partition("=")
        value, label = value.strip(), label.strip()
        out.append({"value": value, "label": label or value} if eq and value else {"value": part, "label": part})
    return out


def param_options_flags(command: CliProcessCommand) -> Dict[str, List[Json]]:
    """The ``--param-options key=a,b=Label`` flags as key to options."""
    out: Dict[str, List[Json]] = {}
    for item in args_all(command, "param-options"):
        k, eq, v = item.partition("=")
        if not eq or not k.strip():
            raise UsageError(f'--param-options needs key=a,b,c (each value optionally value=Label), got "{item}"')
        out[k.strip()] = parse_options(v)
    return out


async def ask_parameter(out: CliOutput, command: CliProcessCommand, taken: List[str]) -> Json:
    """One parameter from the flags ``key``, ``type``, ``label``, ``default``, ``options``, ``required``, ``description``."""
    key = await ask_text(out, command, "key", "Parameter key (letters, digits, _)")
    if key in taken:
        raise UsageError(f'the parameter "{key}" exists already')
    type_ = await ask_select(out, command, "type", "Parameter type", PARAMETER_TYPES)
    p: Json = {"key": key, "label": await ask_text(out, command, "label", "Label", required=False, default=key) or key, "type": type_}
    description = arg(command, "description")
    if description:
        p["description"] = description
    default_text = await ask_text(out, command, "default", "Default value (empty: none)", required=False)
    if type_ in ("enum", "multiEnum"):
        values = parse_options(await ask_text(out, command, "options", "Options, comma separated (value or value=Label)"))
        if not values:
            raise UsageError("--options needs at least one value")
        p["options"] = values
    try:
        default = _default_of(type_, default_text)
    except ValueError:
        raise UsageError(f"--default is not a {type_}") from None
    if default is not None:
        p["default"] = default
    if flag(command, "required"):
        p["required"] = True
    return p


# --- datasets ---------------------------------------------------------------------------------------------------------

_COLUMN_SPEC = re.compile(r"^(\w+)\((.+?)\)(?:=(\w+))?$")
_CONDITION = re.compile(r"^(\S+)\s+(=|!=|<=|>=|<|>|in|notIn|contains|startsWith|endsWith|isNull|isNotNull|between|inRange)(?:\s+(.*))?$")


def parse_column_spec(spec: str) -> Json:
    """``column``, ``fn(column)`` (an aggregate or a bucket), each with an optional ``=alias``."""
    m = _COLUMN_SPEC.match(spec)
    if m:
        fn, column, alias = m.group(1), m.group(2), m.group(3)
        item: Json = {"column": column}
        if fn in AGGREGATES:
            item["aggregate"] = fn
        elif fn in BUCKETS:
            item["bucket"] = fn
        else:
            raise UsageError(f'--columns: "{fn}" is not an aggregate ({", ".join(AGGREGATES)}) or a bucket ({", ".join(BUCKETS)})')
        if alias:
            item["as"] = alias
        return item
    column, _, alias = spec.partition("=")
    item = {"column": column.strip()}
    if alias:
        item["as"] = alias.strip()
    return item


def _literal(text: str) -> Any:
    if text.startswith("@"):
        return {"param": text[1:]}
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    if re.fullmatch(r"-?\d+\.\d+", text):
        return float(text)
    return text


def parse_condition(text: str) -> Json:
    """``column op value``: ``@name`` is a report parameter, ``in`` and ``between`` take comma separated values."""
    m = _CONDITION.match(text.strip())
    if not m:
        raise UsageError(f'--where needs "column operator value" with an operator of {", ".join(OPERATORS)}, got "{text}"')
    column, op, rest = m.group(1), m.group(2), (m.group(3) or "").strip()
    cond: Json = {"column": column, "op": op}
    if op in ("isNull", "isNotNull"):
        return cond
    if rest == "":
        raise UsageError(f'--where "{text}" needs a value')
    if op in ("in", "notIn"):
        cond["value"] = _literal(rest) if rest.startswith("@") else [_literal(v) for v in csv(rest)]
    elif op == "between":
        parts = csv(rest)
        if len(parts) != 2:
            raise UsageError(f'--where "{text}": between needs low,high')
        cond["value"] = [_literal(parts[0]), _literal(parts[1])]
    else:
        cond["value"] = _literal(rest)
    return cond


async def _pick_provider_and_source(out: CliOutput, command: CliProcessCommand, service: Any, caller: Any) -> "tuple[str, Json]":
    providers = service.provider_list(caller)
    if not providers:
        raise UsageError("no data provider is registered")
    provider = arg(command, "provider")
    source_id = arg(command, "source")
    if provider is None and source_id is not None:
        owners = [s["provider"] for s in await service.list_sources(None, caller) if s["id"] == source_id]
        if len(set(owners)) == 1:
            provider = owners[0]
    if provider is None:
        provider = await ask_select(out, command, "provider", "Data provider", [{"value": p["id"], "label": p["title"] or p["id"]} for p in providers])
    elif provider not in [p["id"] for p in providers]:
        raise UsageError(f'--provider "{provider}" is not one of: {", ".join(p["id"] for p in providers)}')
    sources = await service.list_sources(provider, caller)
    if not sources:
        raise UsageError(f'the provider "{provider}" has no source you may use')
    chosen = await ask_select(out, command, "source", f"Source of {provider}", [{"value": s["id"], "label": f"{s['title']}" + (f" ({s.get('language') or s.get('dialect')})" if s.get("language") else "")} for s in sources])
    return provider, next(s for s in sources if s["id"] == chosen)


async def _ask_visual(out: CliOutput, command: CliProcessCommand, service: Any, caller: Any, provider: str, info: Json) -> Json:
    schema = await service.source_schema(provider, info["id"], caller)
    tables = schema.get("tables") or []
    table = await ask_select(out, command, "table", "Table", [t["name"] for t in tables], strict=bool(tables))
    columns_of = next((t["columns"] for t in tables if t["name"] == table), [])
    types = {c["name"]: c.get("type") for c in columns_of}
    specs = csv(arg(command, "columns"))
    columns: List[Json]
    if specs:
        columns = [parse_column_spec(s) for s in specs]
    elif out.interactive:
        names = await out.multi_select("Columns", [c["name"] for c in columns_of])
        if not names:
            raise Cancelled()
        columns = []
        for n in names:
            item: Json = {"column": n}
            agg = await out.select(f"Aggregate of {n}", [_NONE, *AGGREGATES], default=_NONE)
            if agg is None:
                raise Cancelled()
            if agg != _NONE:
                item["aggregate"] = agg
            elif is_date_type(types.get(n)):
                bucket = await out.select(f"Bucket of {n}", [_NONE, *BUCKETS], default=_NONE)
                if bucket is None:
                    raise Cancelled()
                if bucket != _NONE:
                    item["bucket"] = bucket
            columns.append(item)
    else:
        raise UsageError("missing --columns (column, fn(column) or fn(column)=alias, comma separated)")
    model: Json = {"from": {"table": table}, "columns": columns}
    wheres = [parse_condition(w) for w in args_all(command, "where")]
    if not wheres and out.interactive and not has(command, "where"):
        while await out.confirm("Add a condition?", default=False, flag=None):
            column = await out.select("Condition column", [c["name"] for c in columns_of])
            op = await out.select("Operator", OPERATORS, default="=")
            if column is None or op is None:
                raise Cancelled()
            line = f"{column} {op}"
            if op not in ("isNull", "isNotNull"):
                value = await out.input("Value (@name for a report parameter; commas for in and between)")
                if value is None:
                    raise Cancelled()
                line += f" {value}"
            wheres.append(parse_condition(line))
    if wheres:
        model["where"] = wheres
    order = [{"column": p.split(":")[0], **({"desc": True} if p.endswith(":desc") else {})} for p in csv(arg(command, "order"))]
    if not order and out.interactive and not has(command, "order"):
        names = [_NONE] + [c.get("as") or c["column"] for c in columns]
        picked = await out.select("Order by", names, default=_NONE)
        if picked is None:
            raise Cancelled()
        if picked != _NONE:
            desc = await out.confirm("Descending?", default=False, flag=None)
            order = [{"column": picked, **({"desc": True} if desc else {})}]
    if order:
        model["orderBy"] = order
    limit = arg(command, "limit")
    if limit is None and out.interactive and not has(command, "limit"):
        limit = await out.input("Row limit (empty: none)", default="")
    if limit:
        if not limit.isdigit() or int(limit) < 1:
            raise UsageError("--limit must be a whole number")
        model["limit"] = int(limit)
    return model


async def read_stored_file(service: Any, path: str, flag_name: str) -> str:
    """A file read through the server's file storage only (decision 30: its allowed paths apply; no raw local-path open). The
    messages are the .NET plugin's."""
    storage = file_storage_of(service) if service is not None else None
    if storage is None:
        raise UsageError(f"--{flag_name} needs the server's file storage and there is no file storage (mount the filesystem plugin)")
    try:
        exists = getattr(storage, "exists", None)
        if callable(exists) and not await exists(path):
            raise UsageError(f'--{flag_name}: the file "{path}" does not exist in the file storage')
        text = await storage.read_file(path)
    except UsageError:
        raise
    except Exception as e:  # noqa: BLE001 - the storage's refusal or a missing file
        raise UsageError(f'--{flag_name}: cannot read "{path}": {getattr(e, "strerror", None) or e}') from None
    return text.decode("utf-8", "replace") if isinstance(text, bytes) else text


async def _ask_query(out: CliOutput, command: CliProcessCommand, service: Any = None) -> str:
    q = arg(command, "query")
    path = arg(command, "query-file")
    if q is None and path:
        q = await read_stored_file(service, path, "query-file")
    if q is None and out.interactive:
        lines: List[str] = []
        while True:
            line = await out.input("Query (an empty line ends it)" if not lines else "…", default="")
            if line is None:
                raise Cancelled()
            if line == "" and lines:
                break
            if line == "":
                continue
            lines.append(line)
        q = "\n".join(lines)
    if not q or not q.strip():
        raise UsageError("missing --query (or --query-file)")
    return q.strip()


async def build_dataset(out: CliOutput, command: CliProcessCommand, service: Any, caller: Any, taken: List[str], existing: Optional[Json] = None) -> Json:
    """One dataset from the flags ``dataset``, ``provider``, ``source``, ``mode``, ``table``, ``columns``, ``where``, ``order``,
    ``limit``, ``query`` and ``query-file`` (prompted when missing and a prompt is possible)."""
    default_id = existing["id"] if existing else next(i for i in (["data"] + [f"data{n}" for n in range(2, 50)]) if i not in taken)
    ds_id = await ask_text(out, command, "dataset", "Dataset id", default=default_id)
    if ds_id in taken and not (existing and ds_id == existing["id"]):
        raise UsageError(f'the dataset "{ds_id}" exists already')
    provider, info = await _pick_provider_and_source(out, command, service, caller)
    caps = info.get("capabilities") or {}
    source: Json = {"provider": provider, "source": info["id"]}
    modes = [m for m, ok in (("visual", caps.get("builder")), ("query", caps.get("query"))) if ok]
    mode = None
    if arg(command, "query") or arg(command, "query-file"):
        mode = "query"
    elif arg(command, "table") or arg(command, "columns"):
        mode = "visual"
    elif modes:
        mode = await ask_select(out, command, "mode", "How do you want to read the data?", modes, default=modes[0] if len(modes) == 1 else None)
    if mode == "visual":
        if "visual" not in modes:
            raise UsageError(f'the source "{info["id"]}" has no visual builder')
        source["model"] = await _ask_visual(out, command, service, caller, provider, info)
    elif mode == "query":
        if "query" not in modes:
            raise UsageError(f'the source "{info["id"]}" does not take queries')
        source["query"] = await _ask_query(out, command, service)
    return {"id": ds_id, "source": source}


async def preview_dataset(service: Any, caller: Any, draft: Json, dataset: Json, params: Json, tz: str = "UTC") -> Json:
    """The first rows of one dataset: a preview run of the draft with only that dataset and no blocks."""
    d = {**draft, "datasets": [dataset], "blocks": []}
    run = await service.preview({"definition": d, "params": params, "timeZone": tz, "maxRows": 10}, caller)
    return run["datasets"][dataset["id"]]


def write_preview(out: CliOutput, ds_id: str, result: Json) -> None:
    if result.get("error"):
        out.warning(f"{ds_id}: {result['error']['message']}")
        return
    cols = result["columns"]
    out.info(f"{ds_id}: the first {len(result['rows'])} of {result['rowCount']} rows")
    out.table([[("" if v is None else v) for v in r] for r in result["rows"][:10]], [col.text(c.get("label") or c["key"]) for c in cols])


def suggest_blocks(ds_id: str, result: Optional[Json]) -> List[Json]:
    """A table per dataset; a line chart for a date column and a numeric one, else a bar chart for a text column and a numeric one;
    a stat per numeric column of a one-row dataset."""
    table = {"id": f"{ds_id}_table", "type": "table", "dataset": ds_id, "title": ds_id}
    if not result or result.get("error"):
        return [table]
    cols = result["columns"]
    numeric = [c for c in cols if c["type"] in ("number", "integer") and not c.get("hidden")]
    if result["rowCount"] == 1 and numeric:
        return [{"id": f"{ds_id}_{c['key']}"[:64], "type": "stat", "dataset": ds_id, "value": c["key"], "label": c.get("label") or c["key"], "width": 3} for c in numeric[:4]]
    blocks: List[Json] = [table]
    dates = [c for c in cols if c["type"] in ("date", "datetime")]
    texts = [c for c in cols if c["type"] == "string"]
    if numeric and dates:
        blocks.append({"id": f"{ds_id}_chart", "type": "chart", "dataset": ds_id, "title": numeric[0].get("label") or numeric[0]["key"],
                       "chart": {"kind": "line", "x": dates[0]["key"], "series": [{"column": numeric[0]["key"]}]}})
    elif numeric and texts:
        blocks.append({"id": f"{ds_id}_chart", "type": "chart", "dataset": ds_id, "title": numeric[0].get("label") or numeric[0]["key"],
                       "chart": {"kind": "bar", "x": texts[0]["key"], "series": [{"column": numeric[0]["key"]}]}})
    return blocks


async def refine_blocks(out: CliOutput, command: CliProcessCommand, blocks: List[Json]) -> List[Json]:
    """Per suggested block: keep, rename or drop it (``--blocks none`` drops them all)."""
    mode = arg(command, "blocks")
    if mode == "none":
        return []
    if not out.interactive or mode == "auto":
        return blocks
    kept: List[Json] = []
    for b in blocks:
        label = f"{b['type']} block {b['id']}" + (f" ({b['chart']['kind']})" if b["type"] == "chart" else "")
        choice = await out.select(f"Suggested: {label}", [{"value": "keep", "label": "Keep"}, {"value": "edit", "label": "Change its title"}, {"value": "drop", "label": "Drop it"}], default="keep")
        if choice is None:
            raise Cancelled()
        if choice == "drop":
            continue
        if choice == "edit":
            title = await out.input("Title", default=b.get("title") or "")
            if title is None:
                raise Cancelled()
            b = {**b, "title": title} if title else {k: v for k, v in b.items() if k != "title"}
        kept.append(b)
    return kept


# --- create -----------------------------------------------------------------------------------------------------------

class Create(ReportsProcessor):
    command = "create"
    description = "Creates a report: id, parameters, datasets (visual or query) and blocks, step by step or from flags"
    required_permissions = ["reports:write"]
    parameters = [
        Param("id", "Report id (lower case letters, digits, . _ -)", False, "string"),
        Param("title", "Title", False, "string"),
        Param("category", "Category (a name, or none)", False, "string"),
        Param("description", "Description", False, "string"),
        Param("icon", "Icon (an emoji)", False, "string"),
        Param("permission", "requiredPermission: a permission of the catalog, or none", False, "string"),
        Param("param-def", "A parameter: key:type[:default] (repeat), e.g. range:dateRange:last-30-days", False, "string"),
        Param("param-options", "Options of an enum parameter: key=a,b,c or key=a=Label A,b=Label B (repeat)", False, "string"),
        Param("dataset", "Dataset id", False, "string"),
        Param("provider", "Data provider", False, "string"),
        Param("source", "Source of the provider", False, "string"),
        Param("mode", "visual or query", False, "string"),
        Param("table", "Visual: the table", False, "string"),
        Param("columns", "Visual: column, fn(column) or fn(column)=alias, comma separated", False, "string"),
        Param("where", 'Visual: "column operator value|@param" (repeat)', False, "string"),
        Param("order", "Visual: column[:desc], comma separated", False, "string"),
        Param("limit", "Visual: row limit", False, "number"),
        Param("query", "Query text", False, "string"),
        Param("query-file", "Query from a file", False, "string"),
        Param("blocks", "auto (the suggested blocks) or none", False, "string"),
        Param("no-preview", "Do not show the first rows of each dataset", False, "boolean"),
        Param("param", "A report parameter for the preview: key=value (repeat)", False, "string"),
        YES_FLAG,
    ]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        service, caller = self.service, terminal_caller()
        service.require(caller, "reports:write")
        groups = split_groups(command, DATASET_FLAG_NAMES, BLOCK_FLAG_NAMES)
        if groups is not None:
            command = groups.globals  # the report's own flags; the datasets' and blocks' are in the groups
        d: Json = {"id": await ask_text(out, command, "id", "Report id")}
        d["title"] = await ask_text(out, command, "title", "Title")
        category = arg(command, "category")
        if category is None and out.interactive:
            known = await service.categories(caller)
            category = await out.select("Category", [_NONE, *known, _NEW], default=_NONE)
            if category == _NEW:
                category = await out.input("New category")
            elif category == _NONE:
                category = None
        if category and category != "none":
            d["category"] = category
        description = await ask_text(out, command, "description", "Description (empty: none)", required=False, default="" if out.interactive else None)
        if description:
            d["description"] = description
        if arg(command, "icon"):
            d["icon"] = arg(command, "icon")
        permission = arg(command, "permission")
        if permission is None and out.interactive:
            permission = await out.select("Required permission (on top of reports:read / reports:run)", [{"value": _NONE, "label": "(none)"}, *permission_options(service)], default=_NONE)
        if permission and permission not in ("none", _NONE):
            d["requiredPermission"] = permission
        d["parameters"] = await self._parameters(out, command)
        d["datasets"] = []
        d["blocks"] = []
        run_params, tz = run_args(command)
        blocks: List[Json] = []
        show_preview = not flag(command, "no-preview")
        dataset_commands = groups.datasets if groups and groups.datasets else [command]
        for n, dcmd in enumerate(dataset_commands):
            ds = await build_dataset(out, dcmd, service, caller, [x["id"] for x in d["datasets"]])
            result = None
            if show_preview or arg(command, "blocks") == "auto" or out.interactive:
                try:
                    result = await preview_dataset(service, caller, d, ds, run_params, tz)
                except ReportError as e:
                    out.warning(f"{ds['id']}: {e.message}")
                if show_preview and result is not None:
                    write_preview(out, ds["id"], result)
            d["datasets"].append(ds)
            blocks += suggest_blocks(ds["id"], result if show_preview or out.interactive else None)
            if groups is not None:
                continue  # every dataset came with the line: nothing to ask
            # terminal-only: no flag for "add another"
            if not out.interactive or not await out.confirm("Add another dataset?", default=False, flag=None):
                break
            for k in DATASET_FLAG_NAMES:
                (command.args or {}).pop(k, None)
        if groups is not None and groups.blocks:
            d["blocks"] = []
            for bcmd in groups.blocks:
                d["blocks"].append(await build_block(out, bcmd, service, caller, d))
        else:
            d["blocks"] = await refine_blocks(out, command, blocks)
        out.heading("Summary", level=2)
        out.key_value({"Id": d["id"], "Title": d["title"], "Parameters": ", ".join(p["key"] for p in d["parameters"]) or "none",
                       "Datasets": ", ".join(f"{x['id']} ({x['source']['provider']}/{x['source']['source']})" for x in d["datasets"]),
                       "Blocks": ", ".join(f"{b['id']}" for b in d["blocks"]) or "none"})
        if not await ask_confirm(out, command, "yes", "Save this report?"):
            out.warning("Not saved.")
            return 1
        saved = await service.create_report(d, caller)
        out.success(f"Created {saved['id']} (version {saved['version']}).")
        out.info(f"Run it: reports run {saved['id']}")
        return 0

    async def _parameters(self, out: CliOutput, command: CliProcessCommand) -> List[Json]:
        defs = args_all(command, "param-def")
        if defs:
            options = param_options_flags(command)
            return [parse_param_def(t, options) for t in defs]
        params: List[Json] = []
        while out.interactive and await out.confirm("Add a parameter?", default=False, flag=None):
            scratch = CliProcessCommand(command=command.command, raw_command=command.raw_command, args={}, chain_commands=[], positionals=[])
            params.append(await ask_parameter(out, scratch, [p["key"] for p in params]))
        return params


# --- edit and the scriptable edits ------------------------------------------------------------------------------------

async def modify(service: Any, caller: Any, report_id: str, change: Any) -> Json:
    """Loads a UI report, lets ``change(definition)`` (sync or async) edit a copy, and saves it with its version."""
    current = await service.get_report(report_id, caller)
    if current.get("origin") == "code":
        raise ReportError.of("code_report", f'"{report_id}" comes from code and cannot be changed here')
    d = copy.deepcopy(current)
    result = change(d)
    if asyncio.iscoroutine(result):
        await result
    return await service.update_report(report_id, d, caller)


def report_id_of(command: CliProcessCommand, usage: str) -> str:
    ids = positionals(command)
    if not ids:
        raise UsageError(f"name the report: {usage}")
    return ids[0]


async def apply_details(out: CliOutput, command: CliProcessCommand, service: Any, d: Json, *, prompt: bool) -> bool:
    changed = False
    for key, name in (("title", "title"), ("category", "category"), ("description", "description"), ("icon", "icon")):
        value = arg(command, name)
        if value is None and prompt and out.interactive:
            value = await out.input(name.capitalize() + " (empty: keep, none: clear)", default="")
            if value is None:
                raise Cancelled()
        if value:
            changed = True
            if value == "none" and key != "title":
                d.pop(key, None)
            else:
                d[key] = value
    value = arg(command, "permission")
    if value is None and prompt and out.interactive:
        value = await out.select("Required permission", [{"value": "keep", "label": "(keep)"}, {"value": "none", "label": "(none)"}, *permission_options(service)], default="keep")
        if value is None:
            raise Cancelled()
    if value and value != "keep":
        changed = True
        if value == "none":
            d.pop("requiredPermission", None)
        else:
            d["requiredPermission"] = value
    return changed


class Set(ReportsProcessor):
    command = "set"
    description = "Changes a report's details: reports set <id> --title … --category … (none clears)"
    required_permissions = ["reports:write"]
    parameters = [Param("title", "Title", False, "string"), Param("category", "Category", False, "string"), Param("description", "Description", False, "string"),
                  Param("icon", "Icon", False, "string"), Param("permission", "requiredPermission (none clears)", False, "string")]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        rid = report_id_of(command, "reports set <id> --title …")
        caller = terminal_caller()
        if not any(arg(command, n) for n in ("title", "category", "description", "icon", "permission")):
            raise UsageError("nothing to change: pass --title, --category, --description, --icon or --permission")

        async def change(d: Json) -> None:
            await apply_details(out, command, self.service, d, prompt=False)

        saved = await modify(self.service, caller, rid, change)
        out.success(f"Updated {rid} (version {saved['version']}).")
        return 0


class ParamsAdd(ReportsProcessor):
    command = "add"
    description = "Adds a parameter: reports params add <id> --key … --type …"
    required_permissions = ["reports:write"]
    parameters = [Param("key", "Parameter key", False, "string"), Param("type", "One of " + ", ".join(PARAMETER_TYPES), False, "string"),
                  Param("label", "Label", False, "string"), Param("default", "Default value", False, "string"), Param("options", "enum options, comma separated (value or value=Label)", False, "string"),
                  Param("required", "The parameter is required", False, "boolean"), Param("description", "Description", False, "string")]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        rid = report_id_of(command, "reports params add <id> --key … --type …")
        caller = terminal_caller()
        current = await self.service.get_report(rid, caller)
        p = await ask_parameter(out, command, [x["key"] for x in current["parameters"]])
        await modify(self.service, caller, rid, lambda d: d["parameters"].append(p))
        out.success(f"Added the parameter {p['key']} to {rid}.")
        return 0


class ParamsRm(ReportsProcessor):
    command = "rm"
    destructive = True
    description = "Removes a parameter: reports params rm <id> --key …"
    required_permissions = ["reports:write"]
    parameters = [Param("key", "Parameter key", False, "string")]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        rid = report_id_of(command, "reports params rm <id> --key …")
        caller = terminal_caller()
        current = await self.service.get_report(rid, caller)
        key = await ask_select(out, command, "key", "Parameter to remove", [p["key"] for p in current["parameters"]])
        await modify(self.service, caller, rid, lambda d: d.__setitem__("parameters", [p for p in d["parameters"] if p["key"] != key]))
        out.success(f"Removed the parameter {key} from {rid}.")
        return 0


class DatasetsAdd(ReportsProcessor):
    command = "add"
    description = "Adds a dataset: reports datasets add <id> (same flags as create)"
    required_permissions = ["reports:write"]
    parameters = Create.parameters[8:19]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        rid = report_id_of(command, "reports datasets add <id> …")
        caller = terminal_caller()
        current = await self.service.get_report(rid, caller)
        ds = await build_dataset(out, command, self.service, caller, [x["id"] for x in current["datasets"]])
        await modify(self.service, caller, rid, lambda d: d["datasets"].append(ds))
        out.success(f"Added the dataset {ds['id']} to {rid}.")
        return 0


class DatasetsEdit(ReportsProcessor):
    command = "edit"
    description = "Replaces a dataset's source: reports datasets edit <id> --dataset … (same flags as create)"
    required_permissions = ["reports:write"]
    parameters = DatasetsAdd.parameters

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        rid = report_id_of(command, "reports datasets edit <id> --dataset …")
        caller = terminal_caller()
        current = await self.service.get_report(rid, caller)
        which = await ask_select(out, command, "dataset", "Dataset to edit", [x["id"] for x in current["datasets"]])
        old = next(x for x in current["datasets"] if x["id"] == which)
        scratch = CliProcessCommand(command=command.command, raw_command=command.raw_command, args={k: v for k, v in (command.args or {}).items() if k != "dataset"}, chain_commands=[], positionals=[])
        (scratch.args or {})["dataset"] = which
        ds = await build_dataset(out, scratch, self.service, caller, [x["id"] for x in current["datasets"]], existing=old)
        ds = {**old, **ds}
        await modify(self.service, caller, rid, lambda d: d.__setitem__("datasets", [ds if x["id"] == which else x for x in d["datasets"]]))
        out.success(f"Updated the dataset {which} of {rid}.")
        return 0


class DatasetsRm(ReportsProcessor):
    command = "rm"
    destructive = True
    description = "Removes a dataset: reports datasets rm <id> --dataset …"
    required_permissions = ["reports:write"]
    parameters = [Param("dataset", "Dataset id", False, "string")]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        rid = report_id_of(command, "reports datasets rm <id> --dataset …")
        caller = terminal_caller()
        current = await self.service.get_report(rid, caller)
        which = await ask_select(out, command, "dataset", "Dataset to remove", [x["id"] for x in current["datasets"]])
        await modify(self.service, caller, rid, lambda d: d.__setitem__("datasets", [x for x in d["datasets"] if x["id"] != which]))
        out.success(f"Removed the dataset {which} from {rid}.")
        return 0


# --- blocks -----------------------------------------------------------------------------------------------------------

BLOCK_FLAGS = [
    Param("block", "Block id", False, "string"), Param("type", "stat, table, chart or text", False, "string"), Param("dataset", "The block's dataset", False, "string"),
    Param("title", "Title", False, "string"), Param("width", "Width on the 12-column grid", False, "number"), Param("value", "stat: the value column", False, "string"),
    Param("aggregate", "stat: sum, avg, count, min, max, first, last", False, "string"), Param("format", "stat: number, currency, percent, …", False, "string"),
    Param("label", "stat: label", False, "string"), Param("columns", "table: columns, comma separated", False, "string"), Param("sort", "table: column[:desc]", False, "string"),
    Param("kind", "chart: line, area, bar, donut, scatter or combo", False, "string"), Param("x", "chart: the x column", False, "string"),
    Param("series", "chart: column[:aggregate], comma separated", False, "string"), Param("split", "chart: split by this column", False, "string"),
    Param("bucket", "chart: bucket of a date x", False, "string"), Param("stacked", "chart: stacked", False, "boolean"), Param("markdown", "text: the markdown", False, "string"),
]
STAT_FORMATS = ["number", "currency", "percent", "date", "datetime", "duration", "bytes"]
STAT_AGGREGATES = ["sum", "avg", "count", "min", "max", "first", "last"]
# ``create`` takes block groups too (``--block <id> --type chart --dataset sales …``); its own ``--title`` is the report's
Create.parameters = [*Create.parameters, *[b for b in BLOCK_FLAGS if b.name not in ("dataset", "title", "columns", "limit")]]
DATASET_FLAG_NAMES = {"dataset", "provider", "source", "mode", "table", "columns", "where", "order", "limit", "query", "query-file"}
BLOCK_FLAG_NAMES = {b.name for b in BLOCK_FLAGS}


async def dataset_columns(service: Any, caller: Any, d: Json, ds_id: str) -> List[Json]:
    try:
        ds = next(x for x in d["datasets"] if x["id"] == ds_id)
        r = await preview_dataset(service, caller, {k: v for k, v in d.items() if k not in ("datasets", "blocks")}, ds, {})
        return r.get("columns") or []
    except Exception:  # noqa: BLE001 - the column lists are a convenience
        return []


def _unique_id(base: str, taken: List[str]) -> str:
    if base not in taken:
        return base
    n = 2
    while f"{base}{n}" in taken:
        n += 1
    return f"{base}{n}"


async def build_block(out: CliOutput, command: CliProcessCommand, service: Any, caller: Any, d: Json, existing: Optional[Json] = None) -> Json:
    """One block from the block flags; ``existing``: the flags given replace its fields, the rest stays."""
    block: Json = copy.deepcopy(existing) if existing else {}
    taken = [b["id"] for b in d["blocks"]]
    type_ = block.get("type") or await ask_select(out, command, "type", "Block type", ["stat", "table", "chart", "text"])
    block["type"] = type_
    if type_ != "text":
        block["dataset"] = (arg(command, "dataset") if existing else None) or block.get("dataset") or await ask_select(out, command, "dataset", "Dataset", [x["id"] for x in d["datasets"]])
        if block["dataset"] not in [x["id"] for x in d["datasets"]]:
            raise UsageError(f'--dataset "{block["dataset"]}" is not a dataset of the report')
    cols = await dataset_columns(service, caller, d, block["dataset"]) if type_ != "text" and out.interactive else []
    keys = [c["key"] for c in cols]
    pick = lambda n, m, default=None, required=True: ask_select(out, command, n, m, keys, default=default, strict=bool(keys), required=required)  # noqa: E731
    if type_ == "stat":
        if arg(command, "value") or not existing:
            block["value"] = await pick("value", "Value column")
        if arg(command, "aggregate") or not existing:
            agg = await ask_select(out, command, "aggregate", "Aggregate", STAT_AGGREGATES, default="first")
            block["aggregate"] = agg
        if arg(command, "format"):
            block["format"] = arg(command, "format")
        elif not existing and out.interactive:
            fmt = await out.select("Format", [_NONE, *STAT_FORMATS], default=_NONE)
            if fmt and fmt != _NONE:
                block["format"] = fmt
        if arg(command, "label"):
            block["label"] = arg(command, "label")
    elif type_ == "table":
        if arg(command, "columns"):
            block["columns"] = csv(arg(command, "columns"))
        elif not existing and out.interactive and keys:
            picked = await out.multi_select("Columns (none: all)", keys, default=[])
            if picked:
                block["columns"] = picked
        if arg(command, "sort"):
            column, _, direction = arg(command, "sort").partition(":")  # type: ignore[union-attr]
            block["sort"] = {"column": column, **({"desc": True} if direction == "desc" else {})}
    elif type_ == "chart":
        chart: Json = copy.deepcopy(block.get("chart") or {})
        if arg(command, "kind") or not existing:
            chart["kind"] = await ask_select(out, command, "kind", "Chart kind", CHART_KINDS)
        if arg(command, "x") or not existing:
            chart["x"] = await pick("x", "X column")
        if arg(command, "series") or not existing:
            specs = csv(arg(command, "series"))
            if not specs:
                if out.interactive and keys:
                    specs = await out.multi_select("Series columns", [c["key"] for c in cols if c["type"] in ("number", "integer")] or keys) or []
                else:
                    raise UsageError("missing --series (column[:aggregate], comma separated)")
            chart["series"] = [{"column": s.split(":")[0], **({"aggregate": s.split(":")[1]} if ":" in s else {})} for s in specs]
        if arg(command, "split"):
            chart["splitBy"] = arg(command, "split")
        if arg(command, "bucket"):
            if arg(command, "bucket") not in BUCKETS:
                raise UsageError(f'--bucket is one of: {", ".join(BUCKETS)}')
            chart["bucket"] = arg(command, "bucket")
        if flag(command, "stacked"):
            chart["stacked"] = True
        block["chart"] = chart
    elif type_ == "text":
        block["markdown"] = arg(command, "markdown") or block.get("markdown") or await ask_text(out, command, "markdown", "Markdown")
    if arg(command, "title"):
        block["title"] = arg(command, "title")
    if arg(command, "width"):
        w = arg(command, "width")
        if not w.isdigit() or not 1 <= int(w) <= 12:  # type: ignore[union-attr]
            raise UsageError("--width is from 1 to 12")
        block["width"] = int(w)  # type: ignore[arg-type]
    if not existing:
        block["id"] = arg(command, "block") or _unique_id(f"{type_}{'_' + block['dataset'] if 'dataset' in block else ''}"[:60], taken)
    return block


class BlocksAdd(ReportsProcessor):
    command = "add"
    description = "Adds a block: reports blocks add <id> --type stat|table|chart|text …"
    required_permissions = ["reports:write"]
    parameters = BLOCK_FLAGS

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        rid = report_id_of(command, "reports blocks add <id> --type … --dataset …")
        caller = terminal_caller()
        current = await self.service.get_report(rid, caller)
        block = await build_block(out, command, self.service, caller, current)
        await modify(self.service, caller, rid, lambda d: d["blocks"].append(block))
        out.success(f"Added the block {block['id']} to {rid}.")
        return 0


class BlocksEdit(ReportsProcessor):
    command = "edit"
    description = "Changes a block: reports blocks edit <id> --block … --title … (the flags given replace the fields)"
    required_permissions = ["reports:write"]
    parameters = BLOCK_FLAGS

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        rid = report_id_of(command, "reports blocks edit <id> --block …")
        caller = terminal_caller()
        current = await self.service.get_report(rid, caller)
        which = await ask_select(out, command, "block", "Block to edit", [b["id"] for b in current["blocks"]])
        old = next(b for b in current["blocks"] if b["id"] == which)
        new = await build_block(out, command, self.service, caller, current, existing=old)
        await modify(self.service, caller, rid, lambda d: d.__setitem__("blocks", [new if b["id"] == which else b for b in d["blocks"]]))
        out.success(f"Updated the block {which} of {rid}.")
        return 0


class BlocksRm(ReportsProcessor):
    command = "rm"
    destructive = True
    description = "Removes a block: reports blocks rm <id> --block …"
    required_permissions = ["reports:write"]
    parameters = [Param("block", "Block id", False, "string")]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        rid = report_id_of(command, "reports blocks rm <id> --block …")
        caller = terminal_caller()
        current = await self.service.get_report(rid, caller)
        which = await ask_select(out, command, "block", "Block to remove", [b["id"] for b in current["blocks"]])
        await modify(self.service, caller, rid, lambda d: d.__setitem__("blocks", [b for b in d["blocks"] if b["id"] != which]))
        out.success(f"Removed the block {which} from {rid}.")
        return 0


def move_block(d: Json, which: str, to: int) -> None:
    blocks = d["blocks"]
    i = next(n for n, b in enumerate(blocks) if b["id"] == which)
    blocks.insert(max(0, min(len(blocks) - 1, to - 1)), blocks.pop(i))


class BlocksMove(ReportsProcessor):
    command = "move"
    description = "Moves a block: reports blocks move <id> --block … --to <position> | --up | --down"
    required_permissions = ["reports:write"]
    parameters = [Param("block", "Block id", False, "string"), Param("to", "New position (1 is first)", False, "number"),
                  Param("up", "One place up", False, "boolean"), Param("down", "One place down", False, "boolean")]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        rid = report_id_of(command, "reports blocks move <id> --block … --to N")
        caller = terminal_caller()
        current = await self.service.get_report(rid, caller)
        ids = [b["id"] for b in current["blocks"]]
        which = await ask_select(out, command, "block", "Block to move", ids)
        here = ids.index(which) + 1
        if flag(command, "up"):
            to = here - 1
        elif flag(command, "down"):
            to = here + 1
        else:
            text = await ask_select(out, command, "to", "New position", [str(n) for n in range(1, len(ids) + 1)])
            to = int(text)  # type: ignore[arg-type]
        await modify(self.service, caller, rid, lambda d: move_block(d, which, to))
        out.success(f"Moved the block {which} to position {max(1, min(len(ids), to))}.")
        return 0


# --- edit (menu), import, duplicate, rm -------------------------------------------------------------------------------

class Edit(ReportsProcessor):
    command = "edit"
    description = "Edits a report through a menu: details, parameters, datasets, blocks, layout (scriptable: set, params, datasets, blocks)"
    required_permissions = ["reports:write"]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        rid = report_id_of(command, "reports edit <id>")
        caller = terminal_caller()
        service = self.service
        if not out.interactive:
            raise UsageError("reports edit is a menu and needs an interactive terminal; from a script use reports set|params|datasets|blocks")
        scratch = lambda: CliProcessCommand(command="reports", raw_command="reports edit", args={}, chain_commands=[], positionals=[rid])  # noqa: E731
        while True:
            current = await service.get_report(rid, caller)
            choice = await out.select(f"Edit {rid}", [
                {"value": "details", "label": "Details (title, category, description, permission)"}, {"value": "parameters", "label": "Parameters"},
                {"value": "datasets", "label": "Datasets"}, {"value": "blocks", "label": "Blocks"}, {"value": "layout", "label": "Layout (width, order)"},
                {"value": "done", "label": "Done"}], default="done")
            if choice in (None, "done"):
                return 0
            try:
                if choice == "details":
                    await modify(service, caller, rid, lambda d: apply_details(out, scratch(), service, d, prompt=True))
                elif choice == "parameters":
                    act = await out.select("Parameters", ["add", "remove"])
                    await (ParamsAdd(service) if act == "add" else ParamsRm(service)).run(scratch(), out)
                elif choice == "datasets":
                    act = await out.select("Datasets", ["add", "edit", "remove"])
                    await {"add": DatasetsAdd, "edit": DatasetsEdit, "remove": DatasetsRm}[act](service).run(scratch(), out)  # type: ignore[index]
                elif choice == "blocks":
                    act = await out.select("Blocks", ["add", "edit", "remove"])
                    await {"add": BlocksAdd, "edit": BlocksEdit, "remove": BlocksRm}[act](service).run(scratch(), out)  # type: ignore[index]
                elif choice == "layout" and current["blocks"]:
                    which = await out.select("Block", [b["id"] for b in current["blocks"]])
                    act = await out.select("Change", [{"value": "width", "label": "Width"}, {"value": "move", "label": "Position"}])
                    if act == "width":
                        w = await out.select("Width (of 12 columns)", ["3", "4", "6", "8", "12"], default="12")
                        await modify(service, caller, rid, lambda d: next(b for b in d["blocks"] if b["id"] == which).__setitem__("width", int(w)))  # type: ignore[arg-type]
                    elif act == "move":
                        pos = await out.select("Position", [str(n) for n in range(1, len(current["blocks"]) + 1)])
                        await modify(service, caller, rid, lambda d: move_block(d, which, int(pos)))  # type: ignore[arg-type]
                if choice == "details":
                    out.success("Details saved.")
            except Cancelled:
                out.warning("Cancelled.")
            except (ReportError, UsageError) as e:
                out.error(e.message if isinstance(e, ReportError) else str(e))


MAX_IMPORT_BYTES = 1_000_000
IMPORT_TIMEOUT = 15


def _resolve(host: str, port: int) -> List[str]:
    import socket

    return [str(info[4][0]) for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]


def _is_public(address: str) -> bool:
    import ipaddress

    ip = ipaddress.ip_address(address.split("%")[0])
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    return ip.is_global and not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified)


def _http_get(url: str, headers: Optional[dict] = None, label: str = "--url", address: Optional[str] = None) -> bytes:
    """GET ``url`` without following redirects, 15 s timeout, at most 1 MB (read in chunks and cut off at the limit)."""
    import urllib.error
    import urllib.request

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args: Any, **kwargs: Any) -> Any:  # noqa: D102
            return None

    handlers: List[Any] = [NoRedirect]
    if address:  # the connection goes to the address that was checked (the host name is only for the certificate and Host)
        import http.client

        class Pinned(http.client.HTTPSConnection):
            def connect(self) -> None:
                import socket
                import ssl

                sock = socket.create_connection((address, self.port or 443), self.timeout)
                ctx = ssl.create_default_context()
                self.sock = ctx.wrap_socket(sock, server_hostname=self.host)

        class PinnedHandler(urllib.request.HTTPSHandler):
            def https_open(self, req: Any) -> Any:
                return self.do_open(Pinned, req)

        handlers.append(PinnedHandler)
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(urllib.request.Request(url, headers={"Accept": "application/json", **(headers or {})}), timeout=IMPORT_TIMEOUT) as r:  # noqa: S310
            chunks: List[bytes] = []
            size = 0
            while size <= MAX_IMPORT_BYTES:
                chunk = r.read(min(65536, MAX_IMPORT_BYTES + 1 - size))
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
    except urllib.error.HTTPError as e:
        if 300 <= e.code < 400:
            raise UsageError(f"{label} redirects elsewhere; redirects are refused: give the final address") from None
        raise UsageError(f"{label} answered {e.code}") from None
    except (urllib.error.URLError, OSError) as e:
        raise UsageError(f"{label} could not be read: {getattr(e, 'reason', None) or e}") from None
    return b"".join(chunks)


def fetch_url(url: str, headers: Optional[dict] = None, label: str = "--url") -> str:
    """The text at an https URL: https only, never localhost or a loopback, private or link-local address (the host is resolved and
    every address checked; a literal IP too), no redirects, 15 s, at most 1 MB."""
    import ipaddress
    import urllib.parse

    parts = urllib.parse.urlsplit(url)
    host = (parts.hostname or "").rstrip(".").lower()
    if parts.scheme != "https" or not host:
        raise UsageError(f"{label} must be an https address")
    if host == "localhost" or host.endswith(".localhost"):
        raise UsageError(f"{label} must not point to localhost or a private address")
    try:
        ipaddress.ip_address(host)
        addresses = [host]
    except ValueError:
        try:
            addresses = _resolve(host, parts.port or 443)
        except OSError as e:
            raise UsageError(f"{label}: cannot resolve {host}: {e}") from None
    if not addresses or not all(_is_public(a) for a in addresses):
        raise UsageError(f"{label} must not point to localhost or a private address")
    data = _http_get(url, headers, label, addresses[0])
    if len(data) > MAX_IMPORT_BYTES:
        raise UsageError("the definition is larger than 1 MB")
    return data.decode("utf-8")


class Import(ReportsProcessor):
    command = "import"
    destructive = True
    description = "Imports a definition: reports import --json '<definition>' | --url <https url> | --file <path> [--overwrite]"
    required_permissions = ["reports:write"]
    parameters = [Param("json", "The definition as JSON", False, "string"), Param("url", "An https address of a definition", False, "string"),
                  Param("file", "A file with the definition, read through the server's file storage", False, "string"),
                  Param("overwrite", "Replace a report with the same id", False, "boolean")]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        text = arg(command, "json")
        url = arg(command, "url")
        file = arg(command, "file")
        if text is None and url:
            text = await asyncio.to_thread(fetch_url, url)
        if text is None and file:
            text = await read_stored_file(self.service, file, "file")
        if text is None:
            if not out.interactive:
                raise UsageError("--json (a definition), --url (an https URL) or --file is required")
            text = await ask_text(out, command, "json", "The definition as JSON")
        try:
            definition = json.loads(text or "")
        except ValueError:
            raise UsageError("the definition is not valid JSON") from None
        saved = await self.service.import_report({"definition": definition, "overwrite": flag(command, "overwrite")}, terminal_caller())
        out.success(f"Imported {saved['id']} (version {saved['version']}).")
        return 0


class Duplicate(ReportsProcessor):
    command = "duplicate"
    description = "Copies a report as a new one: reports duplicate <id> [--id new-id] [--title …]"
    required_permissions = ["reports:write"]
    parameters = [Param("id", "Id of the copy", False, "string"), Param("title", "Title of the copy", False, "string")]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        rid = report_id_of(command, "reports duplicate <id>")
        saved = await self.service.duplicate_report(rid, {k: arg(command, k) for k in ("id", "title") if arg(command, k)}, terminal_caller())
        out.success(f"Created {saved['id']} from {rid}.")
        return 0


class Rm(ReportsProcessor):
    command = "rm"
    destructive = True
    description = "Deletes a report (and its runs and schedules): reports rm <id> [--yes]"
    required_permissions = ["reports:write"]
    parameters = [YES_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        rid = report_id_of(command, "reports rm <id>")
        caller = terminal_caller()
        await self.service.get_report(rid, caller)
        if not await confirm_destructive(out, command, f"Delete the report {rid} with its runs and schedules?"):
            out.warning("Not deleted.")
            return 1
        await self.service.delete_report(rid, caller)
        out.success(f"Deleted {rid}.")
        return 0


# --- schedules --------------------------------------------------------------------------------------------------------

async def find_schedule(service: Any, caller: Any, command: CliProcessCommand) -> "tuple[str, str]":
    ids = positionals(command)
    if len(ids) >= 2:
        return ids[0], ids[1]
    if len(ids) == 1:
        found = [s for s in await service.store.list_schedules() if s["id"] == ids[0]]
        if found:
            return found[0]["reportId"], found[0]["id"]
        raise ReportError.of("not_found", f'the schedule "{ids[0]}" does not exist')
    raise UsageError("name the schedule: <schedule-id> or <report-id> <schedule-id>")


class SchedulesAdd(ReportsProcessor):
    command = "add"
    description = "Schedules a report: reports schedules add <id> --name … --cron … --formats … [--delivery email --to a@b.c]"
    required_permissions = ["reports:schedule"]
    parameters = [Param("name", "Name of the schedule", False, "string"), Param("cron", "Five-field cron, or daily, weekly, monthly", False, "string"),
                  Param("tz", "IANA time zone", False, "string"), Param("param", "A report parameter: key=value (repeat)", False, "string"),
                  Param("formats", "Formats, comma separated", False, "string"), Param("delivery", "none, hook, email, sms, push or chat", False, "string"),
                  Param("to", "Recipients: addresses or user:<id>, comma separated", False, "string"), Param("attach", "Attach the files instead of links", False, "boolean")]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        rid = report_id_of(command, "reports schedules add <id> …")
        caller = terminal_caller()
        service = self.service
        await service.get_report(rid, caller)
        name = await ask_text(out, command, "name", "Name of the schedule")
        presets = {"daily": CRON_PRESETS[0]["value"], "weekly": CRON_PRESETS[1]["value"], "monthly": CRON_PRESETS[2]["value"]}
        cron = arg(command, "cron")
        if cron is None:
            if out.interactive:
                cron = await out.select("When", [*CRON_PRESETS, {"label": "Custom cron…", "value": "custom"}], default=CRON_PRESETS[0]["value"])
                if cron == "custom":
                    cron = await out.input("Cron (minute hour day month weekday)")
                if cron is None:
                    raise Cancelled()
            else:
                raise UsageError("missing --cron (five fields, or daily, weekly, monthly)")
        cron = presets.get(cron, cron)
        tz = arg(command, "tz")
        if tz is None:
            tz = await ask_select(out, command, "tz", "Time zone", TIME_ZONES, default="UTC", strict=False)
        params, _ = run_args(command)
        formats = await ask_multi(out, command, "formats", "Formats", [e.format for e in service.exporters_list()], default=["html"] if not out.interactive else None)
        delivery_kind = await ask_select(out, command, "delivery", "Delivery", ["none", "hook", *CHANNELS], default="none" if not out.interactive else None)
        delivery: Optional[Json] = None
        if delivery_kind == "hook":
            delivery = {"kind": "hook"}
        elif delivery_kind in CHANNELS:
            to = csv(await ask_text(out, command, "to", "Recipients (addresses or user:<id>, comma separated)"))
            attach = await ask_confirm(out, command, "attach", "Attach the files (else send links)?", default=False)
            delivery = {"kind": "messaging", "channel": delivery_kind, "to": to, "attach": attach}
        s = await service.create_schedule(rid, {"name": name, "cron": cron, "timeZone": tz, "params": params, "formats": formats, "delivery": delivery}, caller)
        out.success(f"Scheduled {s['name']} ({s['cron']} {s['timeZone']}), id {s['id']}.")
        return 0


class _ScheduleAction(ReportsProcessor):
    required_permissions = ["reports:schedule"]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        caller = terminal_caller()
        rid, sid = await find_schedule(self.service, caller, command)
        return await self.act(rid, sid, caller, command, out)

    async def act(self, rid: str, sid: str, caller: Any, command: CliProcessCommand, out: CliOutput) -> Optional[int]:  # pragma: no cover
        raise NotImplementedError


class SchedulesRm(_ScheduleAction):
    command = "rm"
    destructive = True
    description = "Deletes a schedule: reports schedules rm <schedule-id> [--yes]"
    parameters = [YES_FLAG]

    async def act(self, rid: str, sid: str, caller: Any, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        if not await confirm_destructive(out, command, f"Delete the schedule {sid}?"):
            out.warning("Not deleted.")
            return 1
        await self.service.delete_schedule(rid, sid, caller)
        out.success(f"Deleted the schedule {sid}.")
        return 0


class SchedulesEnable(_ScheduleAction):
    command = "enable"
    description = "Enables a schedule: reports schedules enable <schedule-id>"
    enabled = True

    async def act(self, rid: str, sid: str, caller: Any, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        await self.service.update_schedule(rid, sid, {"enabled": self.enabled}, caller)
        out.success(f"{'Enabled' if self.enabled else 'Disabled'} the schedule {sid}.")
        return 0


class SchedulesDisable(SchedulesEnable):
    command = "disable"
    description = "Disables a schedule: reports schedules disable <schedule-id>"
    enabled = False


class SchedulesRun(_ScheduleAction):
    command = "run"
    destructive = True
    description = "Runs a schedule now: the report, its files and the delivery: reports schedules run <schedule-id> or reports schedule run <report-id> <schedule-id>"

    async def act(self, rid: str, sid: str, caller: Any, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        run = await self.service.run_schedule_now(rid, sid, caller)
        if "queued" in run or "job" in run:
            out.success(f"Queued: runs in the worker (run {run['runId']}).")
            return 0
        out.success(f"Ran {run['reportTitle']}: {run['status']} (run {run['id']}).")
        return 0
