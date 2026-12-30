"""The MCP tools for jobs defined at runtime: ``jobs_definitions_list``, ``_get``, ``_schema``, ``_check_yaml`` (``jobs:read``), ``_save`` and ``_delete``
(``jobs:edit``) and ``_test`` (``jobs:manage``).  Imported lazily (needs ``qodalis_server``)."""

from __future__ import annotations

import json
from typing import Any, Awaitable, Callable, Dict

from qodalis_server.mcp import McpCallContext, McpTool, McpToolResult, object_schema
from qodalis_server_abstractions import diff_block

from .controller import caller_from_auth
from .errors import JobDefinitionError
from .service import JOBS_PERMISSIONS as P
from .service import JobDefinitionsService

Handler = Callable[[Dict[str, Any], McpCallContext], Awaitable[McpToolResult]]
READ_ONLY = {"readOnlyHint": True}


def _json(value: Any, text: str | None = None) -> McpToolResult:
    structured = value if isinstance(value, dict) else {"items": value}
    return McpToolResult(text=text if text is not None else json.dumps(value, indent=2, ensure_ascii=False), structured=structured)


def _guarded(fn: Handler) -> Handler:
    async def call(args: Dict[str, Any], context: McpCallContext) -> McpToolResult:
        try:
            return await fn(args, context)
        except JobDefinitionError as err:
            body = err.to_body()
            return McpToolResult(text=json.dumps(body), structured=body, is_error=True)
        except Exception as err:  # noqa: BLE001 - the tool's error
            return McpToolResult.error(str(err))

    return call


class JobDefinitionsMcpToolProvider:
    name = "jobs-definitions"

    def __init__(self, service: JobDefinitionsService) -> None:
        self.service = service

    def get_tools(self, context: McpCallContext | None = None) -> list[McpTool]:
        s = self.service

        def caller(ctx: McpCallContext) -> Any:
            return caller_from_auth(ctx.auth)

        name = {"type": "string", "description": "The job name (or id def:<name>)"}

        async def list_(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _json(await s.list(caller(ctx), {k: args[k] for k in ("q", "page", "size") if args.get(k) is not None}))

        async def get(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            view = await s.get(caller(ctx), str(args.get("name") or ""))
            if args.get("yaml") is True:
                view = {**view, "yaml": (await s.to_yaml(caller(ctx), {"ids": [view["name"]]}))["yaml"]}
            return _json(view)

        async def schema(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _json(s.schema(caller(ctx)))

        async def check_yaml(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _json(await s.yaml_check(caller(ctx), {"yaml": args.get("yaml")}))

        async def read_definition(c: Any, args: Dict[str, Any]) -> Any:
            """The reading of the arguments the call and the preview share: the definition, or the one job of the YAML."""
            definition = args.get("definition")
            if definition is None and isinstance(args.get("yaml"), str):
                read = await s.yaml_check(c, {"yaml": args["yaml"]})
                if read["errors"]:
                    raise JobDefinitionError(400, "invalid_yaml", "the YAML has errors", None, {"errors": read["errors"]})
                if len(read["jobs"]) != 1:
                    raise JobDefinitionError.invalid_field("yaml", "yaml must hold exactly one job")
                definition = read["jobs"][0]["definition"]
            return definition

        async def save_preview(args: Dict[str, Any], ctx: McpCallContext) -> Dict[str, Any]:
            try:
                c = caller(ctx)
                definition = await read_definition(c, args)
                checked = await s.check_save(c, definition, args["expectedRevision"] if isinstance(args.get("expectedRevision"), int) and not isinstance(args.get("expectedRevision"), bool) else None)
                name = checked["definition"]["name"]
                before = (await s.to_yaml(c, {"ids": [name]}))["yaml"] if checked["current"] else ""
                after = (await s.to_yaml(c, {"definition": checked["definition"]}))["yaml"]
                if checked["warnings"]:
                    check = {"type": "callout", "tone": "warning", "title": "The job is valid, with warnings",
                             "value": "\n".join(f"{w.get('field')}: {w['message']} ({w['code']})" for w in checked["warnings"])}
                else:
                    check = {"type": "callout", "tone": "success", "value": f"The job {name} is valid"}
                return {"blocks": [check, diff_block(before, after, "yaml")]}
            except Exception as err:  # noqa: BLE001 - the dry run's answer
                body = err.to_body() if isinstance(err, JobDefinitionError) else {}
                errors = body.get("errors") or body.get("issues")
                detail = ""
                if errors:
                    detail = "\n" + "\n".join(
                        f"{str(e['line']) + ':' + str(e.get('column', 1)) + ' ' if e.get('line') is not None else (e['field'] + ': ' if e.get('field') else '')}{e.get('message') or e.get('code') or ''}"
                        for e in errors
                    )
                return {"blocks": [{"type": "callout", "tone": "danger", "value": f"{err}{detail}"}]}

        async def save(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            c = caller(ctx)
            definition = await read_definition(c, args)
            wanted = definition.get("name") if isinstance(definition, dict) else None
            exists = False
            if isinstance(wanted, str):
                try:
                    await s.get(c, wanted)
                    exists = True
                except JobDefinitionError:
                    exists = False
            if not exists:
                return _json(await s.create(c, {"definition": definition}))
            expected = args["expectedRevision"] if isinstance(args.get("expectedRevision"), int) else (await s.get(c, str(wanted)))["revision"]
            return _json(await s.update(c, str(wanted), {"definition": definition, "expectedRevision": expected}))

        async def delete(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            await s.remove(caller(ctx), str(args.get("name") or ""))
            return _json({"ok": True, "name": args.get("name")}, "deleted")

        async def test(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _json(await s.test(caller(ctx), str(args.get("name") or ""), {"params": args.get("params")}))

        return [
            McpTool("jobs_definitions_list", "Lists the jobs defined at runtime (name, title, kind, origin, enabled, revision), filtered by text",
                    object_schema({"q": {"type": "string", "description": "Text in the name, title or description"}, "page": {"type": "integer", "default": 1},
                                   "size": {"type": "integer", "description": "Rows per page (1-100)", "default": 20}}), _guarded(list_), [P["read"]], dict(READ_ONLY)),
            McpTool("jobs_definitions_get", "One job defined at runtime with its definition and revision (yaml: true adds its YAML)",
                    object_schema({"name": name, "yaml": {"type": "boolean", "description": "Also answer the YAML text"}}, ["name"]), _guarded(get), [P["read"]], dict(READ_ONLY)),
            McpTool("jobs_definitions_schema", "The JSON Schema of a job written as YAML, and the kinds a job may run on this server (command, http, flow and the flows step types) "
                    "with the settings of each. Read it before writing a job", object_schema({}), _guarded(schema), [P["read"]], dict(READ_ONLY)),
            McpTool("jobs_definitions_check_yaml", "Reads YAML (or JSON) text as jobs and answers the jobs it gives and the problems with line and column; nothing is saved",
                    object_schema({"yaml": {"type": "string", "description": "The job document(s)"}}, ["yaml"]), _guarded(check_yaml), [P["read"]], dict(READ_ONLY)),
            McpTool("jobs_definitions_save", "Creates a job, or replaces it when it exists (every save is a version): give `definition` (an object) or `yaml` (one job). "
                    "Check the YAML first with jobs_definitions_check_yaml",
                    object_schema({"definition": {"type": "object", "description": "The definition as JSON (camelCase keys)"},
                                   "yaml": {"type": "string", "description": "The definition as YAML, instead of definition"},
                                   "expectedRevision": {"type": "integer", "description": "The revision you read, to replace a job"}}), _guarded(save), [P["edit"]],
                    preview=save_preview),
            McpTool("jobs_definitions_delete", "Deletes a job defined at runtime (its run history stays)", object_schema({"name": name}, ["name"]), _guarded(delete), [P["edit"]],
                    {"destructiveHint": True}),
            McpTool("jobs_definitions_test", "Runs a job now, outside its schedule and its history, as itself, and answers the finished run with its log (at most the job's timeout)",
                    object_schema({"name": name, "params": {"type": "object", "description": "The values of the job's parameters (defaults fill the rest)"}}, ["name"]),
                    _guarded(test), [P["manage"]]),
        ]
