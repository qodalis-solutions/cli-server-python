"""MCP tools of the flows plugin (``flows_*``), registered on the server's MCP tool registry when the plugin is mounted.  Imported lazily
(needs ``qodalis_server``).  The permissions are the API's: the reads need ``flows:read``, ``flows_save_draft`` ``flows:edit``,
``flows_publish`` and ``flows_set_enabled`` ``flows:publish``, ``flows_run``, ``flows_run_retry`` and ``flows_run_cancel`` ``flows:run``.
There is no delete tool."""

from __future__ import annotations

import json
from typing import Any, Awaitable, Callable, Dict

from qodalis_server.mcp import McpCallContext, McpTool, McpToolResult, object_schema
from qodalis_server_abstractions import diff_block

from .controller import caller_from_auth
from .errors import FlowsError
from .service import FlowsPermissions as P
from .service import FlowsService

#: The longest ``flows_run`` waits for the run to finish (an MCP call should not hang).
MCP_MAX_WAIT_MS = 60_000
READ_ONLY = {"readOnlyHint": True}
FINISHED = ("completed", "failed", "cancelled", "timed_out")
Handler = Callable[[Dict[str, Any], McpCallContext], Awaitable[McpToolResult]]


def _json(value: Any, text: str | None = None) -> McpToolResult:
    structured = value if isinstance(value, dict) else {"items": value}
    return McpToolResult(text=text if text is not None else json.dumps(value, indent=2, ensure_ascii=False), structured=structured)


def _guarded(fn: Handler) -> Handler:
    async def call(args: Dict[str, Any], context: McpCallContext) -> McpToolResult:
        try:
            return await fn(args, context)
        except FlowsError as e:
            body = e.to_body()
            return McpToolResult(text=json.dumps(body), structured=body, is_error=True)
        except Exception as e:  # noqa: BLE001 - the tool's error
            return McpToolResult.error(str(e))

    return call


def _callout(tone: str, value: str, title: str | None = None) -> Dict[str, Any]:
    return {"type": "callout", "tone": tone, **({"title": title} if title else {}), "value": value}


def _issue_line(i: Dict[str, Any]) -> str:
    return f"{i['nodeId'] + ': ' if i.get('nodeId') else ''}{i['field'] + ': ' if i.get('field') else ''}{i.get('message')} ({i.get('code')})"


def _check_callout(issues: list[Dict[str, Any]], subject: str) -> Dict[str, Any]:
    """The check of a definition as one callout: its errors, else its warnings, else that it is valid."""
    errors = [i for i in issues if i.get("severity") == "error"]
    warnings = [i for i in issues if i.get("severity") != "error"]
    if errors:
        return _callout("danger", "\n".join(_issue_line(i) for i in errors), f"{subject} has {len(errors)} problem(s)")
    if warnings:
        return _callout("warning", "\n".join(_issue_line(i) for i in warnings), f"{subject} is valid, with warnings")
    return _callout("success", f"{subject} is valid")


def _failure(err: Exception) -> Dict[str, Any]:
    """The message of a failed service call as an error callout."""
    if isinstance(err, FlowsError):
        body = err.to_body()
        errors = body.get("errors") or body.get("issues")
        detail = "\n" + "\n".join(f"{e.get('line', '?')}:{e.get('column', '?')} {e.get('message') or e.get('code') or ''}" for e in errors) if errors else ""
        return {"blocks": [_callout("danger", f"{err}{detail}")]}
    return {"blocks": [_callout("danger", str(err))]}


Preview = Callable[[Dict[str, Any], McpCallContext], Awaitable[Dict[str, Any]]]


def _previewed(fn: Callable[[Dict[str, Any], McpCallContext], Awaitable[list[Dict[str, Any]]]]) -> Preview:
    """A preview that never raises: a failed check is an error callout."""
    async def preview(args: Dict[str, Any], context: McpCallContext) -> Dict[str, Any]:
        try:
            return {"blocks": await fn(args, context)}
        except Exception as e:  # noqa: BLE001 - the dry run's answer
            return _failure(e)

    return preview


def _paging(args: Dict[str, Any]) -> Dict[str, Any]:
    return {k: args[k] for k in ("page", "size") if args.get(k) is not None}


class FlowsMcpToolProvider:
    """``flows_list``, ``flows_get``, ``flows_steps``, ``flows_validate``, ``flows_save_draft``, ``flows_publish``, ``flows_set_enabled``,
    ``flows_run``, ``flows_runs``, ``flows_stats``, ``flows_run_get``, ``flows_run_explain``, ``flows_run_retry``, ``flows_run_cancel``."""

    name = "flows"

    def __init__(self, service: FlowsService, actions: Any = None, tasks: Any = None) -> None:
        self.service = service
        self.actions = actions
        self.tasks = tasks

    def get_tools(self, context: McpCallContext | None = None) -> list[McpTool]:
        s = self.service

        def caller(ctx: McpCallContext) -> Any:
            return caller_from_auth(ctx.auth)

        name = {"type": "string", "description": "The flow name (or id)"}
        paging = {"page": {"type": "integer", "description": "Page, from 1", "default": 1}, "size": {"type": "integer", "description": "Rows per page (1-100)", "default": 20}}

        async def list_(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            query = {k: v for k, v in {"q": args.get("q"), "enabled": args.get("enabled")}.items() if v is not None}
            return _json(await s.list(caller(ctx), {**query, **_paging(args)}))

        async def get(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _json(await s.get(caller(ctx), str(args.get("name") or "")))

        async def steps(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _json(s.step_catalog(caller(ctx)))

        async def sources(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            listed = s.list_sources(caller(ctx))
            return _json({"sources": listed}, "\n".join(f"{o['id']} ({o['kind']}, {o['mode']}): {o['flows']} flow(s){' - ERROR ' + o['error'] if o.get('error') else ''}" for o in listed))

        async def schema(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            from .flow_yaml import flow_yaml_schema

            if not caller(ctx).can(P.read):
                raise FlowsError.forbidden(P.read)
            return _json(flow_yaml_schema(s.registry))

        async def check_yaml(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _json(await s.yaml_check(caller(ctx), {"yaml": args.get("yaml")}))

        async def import_(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _json(await s.import_yaml(caller(ctx), {"yaml": args.get("yaml"), "overwrite": args.get("overwrite")}))

        async def export(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            result = await s.to_yaml(caller(ctx), {"ids": [str(args.get("name") or "")]})
            return _json({"yaml": result["yaml"]}, result["yaml"])

        async def validate(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            body = {"definition": args["definition"]} if args.get("definition") is not None else {}
            return _json(await s.validate(caller(ctx), str(args.get("name") or ""), body))

        async def exists(c: Any, flow_name: str) -> Any:
            try:
                return await s.get(c, flow_name)
            except FlowsError as err:
                if err.code == "not_found":
                    return None
                raise

        async def read_draft(c: Any, args: Dict[str, Any]) -> Dict[str, Any]:
            """The reading of the arguments the call and the preview share: the definition (from YAML or given), its title and description."""
            flow_name = str(args.get("name") or "")
            fields = {k: args[k] for k in ("title", "description", "definition") if k in args}
            if args.get("yaml") is not None:
                if "definition" in args:
                    raise FlowsError.invalid_field("yaml", "give either yaml or definition")
                title_default = args["title"] if isinstance(args.get("title"), str) else None
                read = await s.yaml_check(c, {"yaml": args["yaml"], "defaults": {"name": flow_name, "title": title_default}})
                if read["errors"]:
                    raise FlowsError.invalid_yaml(read["errors"])
                if len(read["flows"]) != 1:
                    raise FlowsError.invalid_field("yaml", "the YAML must hold exactly one flow")
                flow = read["flows"][0]
                if flow["name"] != flow_name:
                    raise FlowsError.invalid_field("yaml", f"the YAML names the flow {flow['name']}, not {flow_name}")
                fields["definition"] = flow["definition"]
                if fields.get("title") is None:
                    fields["title"] = flow["title"]
                if fields.get("description") is None and flow.get("description") is not None:
                    fields["description"] = flow["description"]
            elif "definition" not in args:
                raise FlowsError.invalid_field("definition", "give a definition or yaml")
            return {"name": flow_name, **fields}

        async def yaml_of(c: Any, flow: Dict[str, Any]) -> str:
            """A flow as the YAML the diffs compare: the same rendering on both sides, so only real changes show."""
            return (await s.to_yaml(c, {"name": flow["name"], "title": flow.get("title"), "description": flow.get("description"), "enabled": flow.get("enabled"),
                                        "definition": flow["definition"]}))["yaml"]

        async def save_draft(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            c = caller(ctx)
            fields = await read_draft(c, args)
            flow_name = fields.pop("name")
            if await exists(c, flow_name) is None:
                return _json(await s.create(c, {"name": flow_name, **fields}))
            if "expectedRevision" in args:
                fields["expectedRevision"] = args["expectedRevision"]
            return _json(await s.save_draft(c, flow_name, fields))

        async def save_draft_preview(args: Dict[str, Any], ctx: McpCallContext) -> list[Dict[str, Any]]:
            c = caller(ctx)
            fields = await read_draft(c, args)
            flow_name = fields["name"]
            current = await exists(c, flow_name)
            # The checks of the save, the ones the call runs (permission, name, texts, secrets, code flow, revision)
            if current is not None:
                checked = await s.check_save_draft(c, flow_name, {**{k: v for k, v in fields.items() if k != "name"}, "expectedRevision": args.get("expectedRevision")})
                if checked["expectedRevision"] != current["draftRevision"]:
                    raise FlowsError.conflict(current["draftRevision"])
            else:
                await s.check_create(c, fields)
            title = fields.get("title") or (current["title"] if current else None) or flow_name
            description = fields.get("description") if fields.get("description") is not None else (current.get("description") if current else None)
            # The YAML of the new draft is read back, so its check is the one the YAML check gives (and renders like the current draft)
            written = await yaml_of(c, {"name": flow_name, "title": title, "description": description, "enabled": current["enabled"] if current else None, "definition": fields["definition"]})
            check = await s.yaml_check(c, {"yaml": written})
            if check["errors"]:
                raise FlowsError.invalid_yaml(check["errors"])
            issues = check["flows"][0]["issues"] if check["flows"] else []
            before = await yaml_of(c, current_for_yaml(current)) if current else ""
            return [_check_callout(issues, "The draft"), diff_block(before, written, "yaml")]

        def current_for_yaml(current: Dict[str, Any]) -> Dict[str, Any]:
            return {"name": current["name"], "title": current["title"], "description": current.get("description"), "enabled": current["enabled"], "definition": current["definition"]}

        async def publish(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _json(await s.publish(caller(ctx), str(args.get("name") or ""), {"note": args["note"]} if args.get("note") is not None else {}))

        async def publish_preview(args: Dict[str, Any], ctx: McpCallContext) -> list[Dict[str, Any]]:
            c = caller(ctx)
            # The checks of the publication, the ones the call runs (permissions, valid draft that changed, listed permissions, subflow runners, guards)
            flow = (await s.check_publish(c, str(args.get("name") or ""), {"note": args["note"]} if args.get("note") is not None else {}))["flow"]
            checked = await s.validate(c, flow["name"])
            published = await s.published_definition(flow)

            async def render(definition: Any) -> str:
                return await yaml_of(c, {"name": flow["name"], "title": flow["title"], "description": flow.get("description"), "enabled": flow["enabled"], "definition": definition})

            return [_check_callout(checked["issues"], "The draft"), diff_block(await render(published) if published else "", await render(flow["draft"]), "yaml")]

        async def set_enabled(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _json(await s.set_enabled(caller(ctx), str(args.get("name") or ""), args.get("enabled") is True))

        async def run(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            c = caller(ctx)
            body: Dict[str, Any] = {"input": args.get("input")}
            if args.get("draft") is True:
                body["version"] = "draft"
            started = await s.start_run(str(args.get("name") or ""), body, c)
            if args.get("wait") is not True:
                return _json(started, f"Run {started['runId']} is queued")
            finished = await s.wait_for_run(c, started["runId"], timeout_ms=MCP_MAX_WAIT_MS)
            listed = await s.steps(c, started["runId"], {"size": 100})
            done = finished["status"] in FINISHED
            summary = {k: v for k, v in finished.items() if k not in ("definition", "state")}
            return _json({**summary, "finished": done, "steps": [{"nodeId": x["nodeId"], "type": x["type"], "status": x["status"], "error": x.get("error")} for x in listed["items"]]},
                         f"Run {finished['id']}: {finished['status']}{'' if done else ' (still running)'}")

        async def runs(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            query = {k: v for k, v in {"flow": args.get("flow"), "status": args.get("status"), "waitingFor": args.get("waitingFor"), "waitingOver": args.get("waitingOver"),
                                       "debug": args.get("debug")}.items() if v is not None}
            return _json(await s.runs(caller(ctx), {**query, **_paging(args)}))

        async def stats(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _json(await s.stats(caller(ctx), {"range": args.get("range")}))

        async def explain(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _json(await s.explain_run(caller(ctx), str(args.get("id") or "")))

        async def run_get(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            c = caller(ctx)
            run_id = str(args.get("id") or "")
            run_ = await s.run(c, run_id)
            listed = await s.steps(c, run_id, {"size": 100})
            return _json({**run_, "steps": listed["items"], "stepsTotal": listed["total"]})

        async def retry(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _json(await s.retry(caller(ctx), str(args.get("id") or "")))

        async def cancel(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _json(await s.cancel(caller(ctx), str(args.get("id") or "")))

        run_id = {"id": {"type": "string", "description": "The run id"}}
        tools = [
            McpTool("flows_list", "Lists the flows (name, title, enabled, published version, trigger, last run), filtered by text or enabled state",
                    object_schema({"q": {"type": "string", "description": "Text in the name or title"}, "enabled": {"type": "boolean"}, **paging}), _guarded(list_), [P.read], READ_ONLY),
            McpTool("flows_get", "One flow with its draft definition (nodes and edges), draft revision and the problems of the draft",
                    object_schema({"name": name}, ["name"]), _guarded(get), [P.read], READ_ONLY),
            McpTool("flows_steps", "The step catalog: every step type with its config schema (JSON Schema), ports, group, availability and the permissions it needs. Read it before writing a flow",
                    object_schema({}), _guarded(steps), [P.read], READ_ONLY),
            McpTool("flows_sources", "The flow definition sources (code, files, directory, package, other plugins): id, title, kind, mode (code or seed), number of flows, when loaded and the error of a failed load",
                    object_schema({}), _guarded(sources), [P.admin], READ_ONLY),
            McpTool("flows_schema", "The JSON Schema (draft 2020-12) of a flow written as YAML, built from the step types available now: the keys of a document, the settings of every step type, the wiring (next, then, else, cases, default, on_error). Read it before writing YAML",
                    object_schema({}), _guarded(schema), [P.read], READ_ONLY),
            McpTool("flows_check_yaml", "Checks a flow written as YAML (or JSON) and returns { flows, errors }: every error has line, column, code and message. Nothing is saved. Write the YAML, check it here until errors is empty, then save it with flows_save_draft or flows_import",
                    object_schema({"yaml": {"type": "string", "description": "The flow as YAML"}}, ["yaml"]), _guarded(check_yaml), [P.read], READ_ONLY),
            McpTool("flows_import", "Creates flows from YAML text (the usual way to create a flow): imports them as drafts, all or none (a problem anywhere imports nothing and returns invalid_yaml with the errors). A flow with enabled: true is published and enabled. overwrite replaces the draft of an existing flow of the same name",
                    object_schema({"yaml": {"type": "string", "description": "The flows as YAML, documents separated by ---"}, "overwrite": {"type": "boolean", "description": "Replace the draft of a flow of the same name", "default": False}}, ["yaml"]),
                    _guarded(import_), [P.edit], classify=lambda args, context: "destructive" if args.get("overwrite") is True else "change"),
            McpTool("flows_export", "A flow as YAML text, the form to read, change and save back with flows_save_draft or flows_import",
                    object_schema({"name": name}, ["name"]), _guarded(export), [P.read], READ_ONLY),
            McpTool("flows_validate", "Checks the draft of a flow, or a definition object given in `definition` (nothing is saved); returns { valid, issues } with code, field and message per problem",
                    object_schema({"name": name, "definition": {"type": "object", "description": "A definition to check instead of the saved draft"}}, ["name"]), _guarded(validate), [P.read], READ_ONLY),
            McpTool("flows_save_draft", "Creates a flow, or saves the draft of an existing one, from a definition object ({schema:1, nodes, edges}). Write the flow, validate it with flows_validate, save the draft, publish it with flows_publish, then run it with flows_run. For an existing flow pass expectedRevision (the draftRevision from flows_get)",
                    object_schema({"name": {"type": "string", "description": "Lowercase letters, digits and dashes"}, "title": {"type": "string"}, "description": {"type": "string"},
                                   "definition": {"type": "object", "description": "The flow definition: schema, nodes (id, type, config), edges (id, from, to, port)"},
                                   "yaml": {"type": "string", "description": "The flow as YAML instead of definition (check it first with flows_check_yaml); its name and title are used when name and title are left out"},
                                   "expectedRevision": {"type": "integer", "description": "The draftRevision you loaded; required to change an existing flow"}}, ["name"]),
                    _guarded(save_draft), [P.edit], preview=_previewed(save_draft_preview)),
            McpTool("flows_publish", "Publishes the draft as a new version (it must be valid; the publisher must hold every permission the definition lists); a published flow can be run and enabled",
                    object_schema({"name": name, "note": {"type": "string", "description": "A note kept with the version"}}, ["name"]), _guarded(publish), [P.publish],
                    preview=_previewed(publish_preview)),
            McpTool("flows_set_enabled", "Enables or disables a published flow: while enabled its event and schedule triggers start runs",
                    object_schema({"name": name, "enabled": {"type": "boolean"}}, ["name", "enabled"]), _guarded(set_enabled), [P.publish]),
            McpTool("flows_run", "Runs a flow by hand with an optional input object (the published version, or the draft with draft: true). With wait: true it waits up to 60 seconds and returns the run and its steps statuses; otherwise it returns the run id, to read with flows_run_get",
                    object_schema({"name": name, "input": {"type": "object", "description": "The input of the manual trigger"},
                                   "draft": {"type": "boolean", "description": "Run the draft instead of the published version", "default": False},
                                   "wait": {"type": "boolean", "description": "Wait for the run to finish (at most 60 s)", "default": False}}, ["name"]), _guarded(run), [P.run]),
            McpTool("flows_runs", "Lists runs, newest first, filtered by flow name or status (queued, running, waiting, completed, failed, cancelled, timed_out)",
                    object_schema({"flow": {"type": "string", "description": "A flow name"}, "status": {"type": "string", "description": "One status or a comma separated list"},
                                   "waitingFor": {"type": "string", "description": "Only runs that wait for these kinds (task, event, timer, retry, subflow, debugger, queue, worker; comma separated)"},
                                   "waitingOver": {"type": "string", "description": "Only runs waiting for longer than this duration (30m, 1h, 2d)"},
                                   "debug": {"type": "boolean", "description": "Only debug runs (true) or only ordinary ones (false)"}, **paging}), _guarded(runs), [P.read], READ_ONLY),
            McpTool("flows_stats", "The health of the flows over a range (1h, 24h or 7d): flows and enabled ones, runs now, runs in the range by status, durations, runs per bucket, the busiest flows and the failing ones",
                    object_schema({"range": {"type": "string", "description": "The range: 1h, 24h (default) or 7d"}}), _guarded(stats), [P.read], READ_ONLY),
            McpTool("flows_run_get", "One run (status, input, output, error, state) with its first 100 steps (status, attempt, port, error per step)",
                    object_schema(run_id, ["id"]), _guarded(run_get), [P.read], READ_ONLY),
            McpTool("flows_run_explain", "Why a run failed or where it is stuck: its status, what it waits for (waitingFor: a task, an event, a timer, a retry, a child run, the debugger, a full queue or a missing worker), the failing step with its error and rendered input, and for a debug run the trace of every step (evaluations, variables, decision, events)",
                    object_schema(run_id, ["id"]), _guarded(explain), [P.read], READ_ONLY),
            McpTool("flows_run_retry", "Retries a failed or timed out run from the step that failed", object_schema(run_id, ["id"]), _guarded(retry), [P.run]),
            McpTool("flows_run_cancel", "Cancels a run that has not finished; a running step gets the abort signal", object_schema(run_id, ["id"]), _guarded(cancel), [P.run]),
        ]
        if self.actions is not None:
            tools += self._action_tools(caller, paging)
        if self.tasks is not None:
            tools += self._task_tools(caller, paging)
        return tools

    def _task_tools(self, caller: Callable[[McpCallContext], Any], paging: Dict[str, Any]) -> list[McpTool]:
        k = self.tasks

        async def list_(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            query = {key: args[key] for key in ("status", "flow", "scope", "page", "size") if args.get(key) is not None}
            return _json(await k.list(caller(ctx), query))

        async def get(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _json(await k.get(caller(ctx), str(args.get("id") or "")))

        async def complete(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _json(await k.complete(caller(ctx), str(args.get("id") or ""), {"outcome": args.get("outcome"), "values": args.get("values"), "comment": args.get("comment")}))

        task_id = {"id": {"type": "string", "description": "The task id"}}
        return [
            McpTool("flows_tasks", "Your open tasks in flows (those for you and those you claimed); status filters, scope all (flows:admin) lists every task",
                    object_schema({"status": {"type": "string", "description": "open (default), completed, cancelled, expired; a comma separated list"}, "flow": {"type": "string", "description": "A flow name"},
                                   "scope": {"type": "string", "description": '"all" for every task (flows:admin)'}, **paging}), _guarded(list_), ["flows:tasks"], READ_ONLY),
            McpTool("flows_task_get", "One task: description, form (parameters), outcomes, actors and state", object_schema(task_id, ["id"]), _guarded(get), ["flows:tasks"], READ_ONLY),
            McpTool("flows_task_complete", "Completes a task you may act on with one of its outcomes; the flow continues by that outcome. values are checked against its form",
                    object_schema({**task_id, "outcome": {"type": "string", "description": "One of the outcomes of the task"}, "values": {"type": "object", "description": "The form values"}, "comment": {"type": "string"}},
                                  ["id", "outcome"]), _guarded(complete), ["flows:tasks"]),
        ]

    def _action_tools(self, caller: Callable[[McpCallContext], Any], paging: Dict[str, Any]) -> list[McpTool]:
        from .actions.parse import parse_action_text

        a = self.actions
        action_name = {"type": "string", "description": "The action name (or id)"}

        async def list_(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            query = {k: v for k, v in {"q": args.get("q"), **_paging(args)}.items() if v is not None}
            return _json(await a.list(caller(ctx), query))

        async def get(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _json(await a.get(caller(ctx), str(args.get("name") or "")))

        def read_action(args: Dict[str, Any]) -> Any:
            return parse_action_text(args["yaml"]) if isinstance(args.get("yaml"), str) else args.get("definition")

        async def save_preview(args: Dict[str, Any], ctx: McpCallContext) -> list[Dict[str, Any]]:
            c = caller(ctx)
            # The checks of the save, the ones the call runs (permission, definition, permissions to hold, runner of a flow action, code action)
            checked = await a.check_save(c, {"definition": read_action(args)})
            issues = (await a.validate(c, {"definition": read_action(args)}))["issues"]

            def render(value: Any) -> str:
                return json.dumps(value, indent=2, ensure_ascii=False)

            return [_check_callout(issues, "The action"), diff_block(render(checked["current"]["definition"]) if checked["current"] else "", render(checked["definition"]), "json")]

        async def save(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            c = caller(ctx)
            definition = read_action(args)
            name = str(definition.get("name") or "") if isinstance(definition, dict) else ""
            current = None
            try:
                current = await a.get(c, name)
            except FlowsError as err:
                if err.code != "not_found":
                    raise
            if current:
                return _json(await a.update(c, name, {"definition": definition, "expectedRevision": current["revision"]}))
            return _json(await a.create(c, {"definition": definition}))

        async def delete(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            await a.remove(caller(ctx), str(args.get("name") or ""), args.get("force") is True)
            return _json({"deleted": str(args.get("name") or "")})

        async def test(args: Dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            return _json(await a.test(caller(ctx), str(args.get("name") or ""), {"input": args.get("input")}))

        return [
            McpTool("flows_actions_list", "Lists the custom actions (step types custom.<name> defined without code): name, title, group, origin (ui or code) and revision",
                    object_schema({"q": {"type": "string", "description": "Text in the name or title"}, **paging}), _guarded(list_), [P.read], READ_ONLY),
            McpTool("flows_action_get", "One custom action with its definition (inputs, run, output)", object_schema({"name": action_name}, ["name"]), _guarded(get), [P.read], READ_ONLY),
            McpTool("flows_action_save", "A custom action is a reusable step, not a flow (to create a flow use flows_import). Creates a custom action, or replaces it when it exists (the name cannot change). The definition is an object { name, title, inputs, permissions, run, output } (permissions: what the action may do, default none; the saver must hold each) or YAML/JSON text in `yaml`; nothing is saved when it has problems",
                    object_schema({"definition": {"type": "object", "description": "The action definition"}, "yaml": {"type": "string", "description": "The action as YAML or JSON text (instead of definition)"}}), _guarded(save), [P.edit],
                    preview=_previewed(save_preview)),
            McpTool("flows_action_delete", "Deletes a custom action; 409 in_use (with the flows) unless force is true, then flows that use it fail their step",
                    object_schema({"name": action_name, "force": {"type": "boolean", "default": False}}, ["name"]), _guarded(delete), [P.edit], {"destructiveHint": True}),
            McpTool("flows_action_test", "Runs a custom action once as the caller with the given input (not stored); needs flows:run and the permissions of the action kind (http:request for http, flows:run for flow)",
                    object_schema({"name": action_name, "input": {"type": "object", "description": "The values of the inputs"}}, ["name"]), _guarded(test), [P.run]),
        ]
