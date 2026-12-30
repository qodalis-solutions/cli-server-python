"""The ``flows`` terminal command: ``list``, ``show``, ``validate``, ``publish``, ``enable``, ``disable``, ``duplicate``, ``delete``, ``run``,
``steps``, ``stats`` and ``runs [list|show|cancel|retry|prune]``.  Each subcommand declares the permission it needs (the executor checks it, the
service again); lists take ``--skip`` / ``--take``."""

from __future__ import annotations

import json
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Optional

from qodalis_server_abstractions import (
    CliCommandExample,
    CliCommandParameterDescriptor as Param,
    CliCommandProcessor,
    CliOutput,
    QdPaging,
    CliProcessCommand,
    col,
    get_positionals,
)

from .controller import caller_from_auth
from .errors import FlowsError
from .model import parse_duration
from .service import FlowsCaller, FlowsPermissions as P, FlowsService

RUN_TONES = {"queued": "info", "running": "info", "waiting": "warning", "completed": "success", "failed": "error", "timed_out": "error", "cancelled": "muted", "skipped": "muted"}
JSON_FLAG = Param("json", "Print the result as JSON", False, "boolean")
YES_FLAG = Param("yes", "Confirm the action", False, "boolean")


def terminal_caller() -> FlowsCaller:
    """The signed-in user running the command, or (a server without sign-in) the system."""
    try:
        from qodalis_server.services.cli_command_executor_service import command_auth

        ctx = command_auth.get()
    except ImportError:  # pragma: no cover - without the server package
        ctx = None
    return caller_from_auth(ctx)


def _fail(out: CliOutput, error: Any) -> int:
    out.error(f"Error: {error}")
    return 1


def arg(command: CliProcessCommand, name: str) -> Optional[str]:
    v = (command.args or {}).get(name)
    if isinstance(v, list):
        v = v[-1] if v else None
    if v is None or isinstance(v, bool) or v == "":
        return None
    return str(v)


def flag(command: CliProcessCommand, name: str) -> bool:
    v = (command.args or {}).get(name)
    if isinstance(v, list):
        v = v[-1] if v else None
    return v is True or v == "true"


def _state(command: CliProcessCommand, name: str) -> Optional[str]:
    """``--enabled true|false`` as the text the service reads (the parser may hand a flag as a boolean)."""
    v = (command.args or {}).get(name)
    if isinstance(v, bool):
        return "true" if v else "false"
    return arg(command, name)


def _page_query(page: Any) -> dict[str, int]:
    size = min(max(page.take, 1), 100)
    return {"page": page.skip // size + 1, "size": size}


def list_arg(command: CliProcessCommand, name: str) -> list[str]:
    """A repeatable option: ``--break a --break b``, or ``--break a,b``."""
    v = (command.args or {}).get(name)
    items = v if isinstance(v, list) else [v] if isinstance(v, str) else []
    return [x.strip() for item in items for x in str(item).split(",") if x.strip()]


def parse_mocks(specs: list[str]) -> dict[str, Any]:
    """``--mock <step>=<port>[:<json>]``: the step is not executed, it ends by that port with that output."""
    out: dict[str, Any] = {}
    for spec in specs:
        eq = spec.find("=")
        if eq <= 0:
            raise FlowsError.invalid_request(f"--mock {spec}: use <step>=<port>[:<json>]")
        rest = spec[eq + 1:]
        colon = rest.find(":")
        port = rest if colon < 0 else rest[:colon]
        mock: dict[str, Any] = {"port": port or "out"}
        if colon >= 0:
            try:
                mock["output"] = json.loads(rest[colon + 1:])
            except ValueError:
                raise FlowsError.invalid_request(f"--mock {spec}: the output after the colon must be JSON") from None
        out[spec[:eq]] = mock
    return out


def waiting_text(w: dict[str, Any]) -> str:
    """What a run waits for, in words (23.1)."""
    names = {"task": "a person (task)", "event": "an event", "timer": "a timer", "retry": "its next attempt", "subflow": "a child run", "debugger": "the debugger", "queue": "a free slot", "worker": "a worker"}
    return (f"waiting for {names.get(w['kind'], w['kind'])}{' at ' + w['nodeId'] if w.get('nodeId') else ''} since {w['since']}"
            f"{', until ' + w['until'] if w.get('until') else ''}{' (' + w['detail'] + ')' if w.get('detail') else ''}")


def _json(out: CliOutput, value: Any) -> None:
    out.text(json.dumps(value, indent=2, ensure_ascii=False))


def _print_run(out: CliOutput, run: dict[str, Any]) -> int:
    text = f"Run {run['id']}: {run['status']}"
    status = run["status"]
    if status == "completed":
        out.success(text)
    elif status == "cancelled":
        out.warning(text)
    elif status in ("failed", "timed_out"):
        out.error(text)
    else:
        out.info(text)
    if run.get("output") is not None:
        out.text(f"Output: {json.dumps(run['output'], ensure_ascii=False, separators=(',', ':'))}")
    error = run.get("error")
    if error:
        where = f" at {error['nodeId']}" if error.get("nodeId") else ""
        out.error(f"Error {error['code']}{where}: {error['message']}")
    return 0 if status == "completed" else 1


class _Processor(CliCommandProcessor):
    value_required = False

    def __init__(self, service: FlowsService) -> None:
        self.service = service

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        try:
            return await self.run(command, out) or 0
        except Exception as exc:  # noqa: BLE001 - shown to the user
            return _fail(out, exc.message if isinstance(exc, FlowsError) else exc)

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:  # pragma: no cover - abstract
        raise NotImplementedError

    @staticmethod
    def name_of(command: CliProcessCommand, usage: str) -> str:
        positional = get_positionals(command)
        if not positional:
            raise FlowsError(400, "invalid_input", f"name the flow: {usage}")
        return positional[0]


class _List(_Processor):
    command = "list"
    description = "Lists the flows: name, state, trigger and last run"
    required_permissions = [P.read]
    parameters = [Param("q", "Text in the name or title", False, "string"), Param("enabled", "Only enabled (true) or disabled (false) flows", False, "string"), JSON_FLAG, *QdPaging.parameters(20)]
    examples = [CliCommandExample("flows list --enabled true", "The enabled flows")]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        page = QdPaging.from_command(command, 20)
        query: dict[str, Any] = {k: v for k, v in {"q": arg(command, "q"), "enabled": _state(command, "enabled")}.items() if v is not None}
        result = await self.service.list(terminal_caller(), {**query, **_page_query(page)})
        if flag(command, "json"):
            _json(out, result)
            return 0
        if not result["items"]:
            out.info("No flows.")
            return 0
        rows = [[f["name"], f["title"], "enabled" if f["enabled"] else "disabled",
                 "" if f["publishedVersion"] is None else f"v{f['publishedVersion']}{'*' if f.get('hasDraftChanges') else ''}",
                 f["trigger"]["type"], (f.get("lastRun") or {}).get("status", ""), (f.get("lastRun") or {}).get("startedAt") or ""] for f in result["items"]]
        out.table(rows, [col.code("Name"), col.text("Title"), col.status("State", {"enabled": "success", "disabled": "muted"}), col.text("Version"), col.text("Trigger"),
                         col.status("Last run", RUN_TONES), col.datetime("Last started")],
                  page=page, total=result["total"], row_command=[f"flows show {f['name']}" for f in result["items"]])
        return 0


class _Show(_Processor):
    command = "show"
    read_only = True
    description = "One flow: state, trigger, steps and the problems of its draft"
    required_permissions = [P.read]
    parameters = [Param("yaml", "Print the flow as YAML", False, "boolean"), JSON_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        if flag(command, "yaml"):
            result = await self.service.to_yaml(terminal_caller(), {"ids": [self.name_of(command, "flows show <name> --yaml")]})
            if flag(command, "json"):
                _json(out, {"yaml": result["yaml"]})
            else:
                out.text(result["yaml"].rstrip("\n") if result["yaml"].endswith("\n") else result["yaml"])
            return 0
        flow = await self.service.get(terminal_caller(), self.name_of(command, "flows show <name>"))
        if flag(command, "json"):
            _json(out, flow)
            return 0
        out.heading(f"{flow['name']}: {flow['title']}", icon="file")
        published = "not yet" if flow["publishedVersion"] is None else f"v{flow['publishedVersion']}{' (the draft has changes)' if flow.get('hasDraftChanges') else ''}"
        out.key_value([{"key": "State", "value": "enabled" if flow["enabled"] else "disabled"}, {"key": "Published", "value": published},
                       {"key": "Trigger", "value": flow["trigger"]["type"]}, {"key": "Origin", "value": flow["origin"]},
                       {"key": "Draft revision", "value": str(flow["draftRevision"])}, {"key": "Description", "value": flow.get("description") or ""}])
        definition = flow["definition"]
        out.table([[n["id"], n["type"], ", ".join(f"{e['port']}→{e['to']}" for e in definition["edges"] if e["from"] == n["id"])] for n in definition["nodes"]],
                  [col.code("Step"), col.text("Type"), col.text("Next")])
        for issue in flow.get("issues") or []:
            (out.error if issue["severity"] == "error" else out.warning)(f"{issue['field']}: {issue['message']}")
        return 0


class _Validate(_Processor):
    command = "validate"
    description = "Checks the draft of a flow and lists the problems"
    required_permissions = [P.read]
    parameters = [JSON_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        result = await self.service.validate(terminal_caller(), self.name_of(command, "flows validate <name>"))
        if flag(command, "json"):
            _json(out, result)
        elif result["valid"] and not result["issues"]:
            out.success("The draft is valid.")
        else:
            out.table([[i["severity"], i["code"], i["field"], i["message"]] for i in result["issues"]],
                      [col.status("Severity", {"error": "error", "warning": "warning"}), col.code("Code"), col.text("Field"), col.text("Message")])
            if result["valid"]:
                out.success("The draft is valid (warnings only).")
        return 0 if result["valid"] else 1


class _Publish(_Processor):
    command = "publish"
    description = "Publishes the draft of a flow as a new version"
    required_permissions = [P.publish]
    parameters = [Param("note", "A note kept with the version", False, "string"), JSON_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        name = self.name_of(command, "flows publish <name>")
        result = await self.service.publish(terminal_caller(), name, {"note": arg(command, "note")} if arg(command, "note") else {})
        if flag(command, "json"):
            _json(out, result)
        else:
            out.success(f"{name} is published as version {result['version']}.")
        return 0


class _Enable(_Processor):
    required_permissions = [P.publish]
    parameters = [JSON_FLAG]

    def __init__(self, service: FlowsService, command: str) -> None:
        super().__init__(service)
        self._command = command

    @property
    def command(self) -> str:  # type: ignore[override]
        return self._command

    @property
    def description(self) -> str:  # type: ignore[override]
        return ("Enables a published flow: its event and schedule triggers act" if self._command == "enable"
                else "Disables a flow: its triggers stop acting (runs in progress finish)")

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        name = self.name_of(command, f"flows {self._command} <name>")
        flow = await self.service.set_enabled(terminal_caller(), name, self._command == "enable")
        if flag(command, "json"):
            _json(out, flow)
        else:
            out.success(f"{name} is {self._command}d.")
        return 0


class _Duplicate(_Processor):
    command = "duplicate"
    description = "Copies a flow (its draft) under a new name"
    required_permissions = [P.edit]
    parameters = [Param("as", "The new name", True, "string"), JSON_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        flow = await self.service.duplicate(terminal_caller(), self.name_of(command, "flows duplicate <name> --as <new-name>"), {"name": arg(command, "as")})
        if flag(command, "json"):
            _json(out, flow)
        else:
            out.success(f"{flow['name']} created from the draft.")
        return 0


class _Delete(_Processor):
    command = "delete"
    destructive = True
    description = "Deletes a flow and its runs (needs --yes; --force also when runs are active)"
    required_permissions = [P.edit]
    parameters = [YES_FLAG, Param("force", "Delete even when runs are active (they are cancelled)", False, "boolean")]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        name = self.name_of(command, "flows delete <name> --yes [--force]")
        if not flag(command, "yes"):
            return _fail(out, f"this deletes {name} and its runs: add --yes to confirm")
        await self.service.remove(terminal_caller(), name, force=flag(command, "force"))
        out.success(f"{name} is deleted.")
        return 0


class _Run(_Processor):
    command = "run"
    description = "Runs a flow by hand: --input <json>, --draft for the draft, --wait for the final status; --debug to trace and pause it; `run show|trace|debug <id>`"
    required_permissions = [P.run]
    parameters = [Param("debug", "A debug run: it records a trace per step and can be paused", False, "boolean"),
                  Param("pause", "Pause before the first step (first) or before every step (each)", False, "string"),
                  Param("break", "Pause before this step (repeat or comma separate)", False, "string"),
                  Param("mock", "Do not run a step: --mock <step>=<port>[:<json output>]", False, "string"),
                  Param("from-run", "Use the input and trigger payload of this run", False, "string"),
                  Param("input", "The input as JSON: --input '{\"name\":\"Ana\"}'", False, "string"),
                  Param("draft", "Run the draft instead of the published version", False, "boolean"),
                  Param("wait", "Wait for the run to finish (exit code 1 unless completed)", False, "boolean"), JSON_FLAG]
    examples = [CliCommandExample("flows run hello --input '{\"name\":\"Ana\"}' --wait", "Runs hello and waits for it")]

    def __init__(self, service: FlowsService) -> None:
        super().__init__(service)
        self._processors = [_RunShow(service), _RunTrace(service), _RunDebug(service)]

    @property
    def processors(self) -> list:
        return self._processors

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        name = self.name_of(command, "flows run <name> [--input <json>] [--draft] [--wait]")
        body: dict[str, Any] = {}
        raw = arg(command, "input")
        if raw is not None:
            try:
                body["input"] = json.loads(raw)
            except ValueError:
                return _fail(out, "--input must be valid JSON")
        if flag(command, "draft"):
            body["version"] = "draft"
        from_run = arg(command, "from-run") or arg(command, "fromRun")
        if from_run:
            body["fromRun"] = from_run
        if flag(command, "debug"):
            body["debug"] = True
        if arg(command, "pause"):
            body["pause"] = arg(command, "pause")
        if list_arg(command, "break"):
            body["breakpoints"] = list_arg(command, "break")
        mocks = parse_mocks(list_arg(command, "mock"))
        if mocks:
            body["mocks"] = mocks
        caller = terminal_caller()
        started = await self.service.start_run(name, body, caller)
        if not flag(command, "wait"):
            if flag(command, "json"):
                _json(out, started)
            else:
                out.success(f"Run {started['runId']} is queued.")
            return 0
        run = await self.service.wait_for_run(caller, started["runId"])
        if flag(command, "json"):
            _json(out, run)
            return 0 if run["status"] == "completed" else 1
        return _print_run(out, run)


class _RunShow(_Processor):
    command = "show"
    read_only = True
    description = "A run: its status and, when it is queued or waiting, what it waits for"
    required_permissions = [P.read]
    parameters = [JSON_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        positional = get_positionals(command)
        if not positional:
            return _fail(out, "name the run: flows run show <id>")
        run = await self.service.run(terminal_caller(), positional[0])
        if flag(command, "json"):
            _json(out, run)
            return 0
        out.info(f"Run {run['id']} of {run['flowName']}{' (debug)' if run.get('debug') else ''}: {run['status']}")
        if run.get("waitingFor"):
            out.warning(f"It is {waiting_text(run['waitingFor'])}")
        error = run.get("error")
        if error:
            out.error(f"Error {error['code']}{' at ' + error['nodeId'] if error.get('nodeId') else ''}: {error['message']}")
        return 0


class _RunTrace(_Processor):
    command = "trace"
    read_only = True
    description = "The trace of a debug run: per step its evaluations, decision and events (--step <id> for one step)"
    required_permissions = [P.read]
    parameters = [Param("step", "Only this step", False, "string"), JSON_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        positional = get_positionals(command)
        if not positional:
            return _fail(out, "name the run: flows run trace <id> [--step <id>]")
        only = arg(command, "step")
        explained = await self.service.explain_run(terminal_caller(), positional[0])
        steps = [s for s in explained["steps"] if not only or s["nodeId"] == only]
        if flag(command, "json"):
            _json(out, steps)
            return 0
        if not explained["debug"]:
            out.warning("This is not a debug run: nothing was recorded. Start one with flows run <name> --debug.")
        for s in steps:
            out.heading(f"{s['nodeId']} (visit {s['visit']}): {s['status']}{' by ' + s['port'] if s.get('port') else ''}", icon="file")
            t = s.get("trace")
            if not t:
                continue
            for e in t["evaluations"]:
                out.text(f"  {e['path']}: {e['source']}  ->  {json.dumps(e['value'], ensure_ascii=False)}")
            if t.get("decision"):
                d = t["decision"]
                out.text(f"  decision: {d['expression']} = {json.dumps(d['value'], ensure_ascii=False)}, took {d['port']}")
            if t.get("mocked"):
                out.text("  mocked: the step was not executed")
            if t.get("vars"):
                out.text(f"  vars: {json.dumps(t['vars'], ensure_ascii=False)}")
            for e in t["events"]:
                out.text(f"  {e['at']} {e['what']}{': ' + e['detail'] if e.get('detail') else ''}")
        return 0


class _RunDebug(_Processor):
    command = "debug"
    description = "Answers a paused debug run: flows run debug <id> step|continue|stop"
    required_permissions = [P.run, P.edit]
    parameters = [Param("break", "Replace the breakpoints (repeat or comma separate)", False, "string"), Param("mock", "Replace the mocks: <step>=<port>[:<json>]", False, "string"), JSON_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        positional = get_positionals(command)
        if len(positional) < 2:
            return _fail(out, "usage: flows run debug <id> step|continue|stop")
        args = command.args or {}
        body: dict[str, Any] = {"action": positional[1]}
        if args.get("break") is not None:
            body["breakpoints"] = list_arg(command, "break")
        if args.get("mock") is not None:
            body["mocks"] = parse_mocks(list_arg(command, "mock"))
        answered = await self.service.debug_action(terminal_caller(), positional[0], body)
        if flag(command, "json"):
            _json(out, answered)
        else:
            out.success(f"Run {answered['runId']}: {answered['action']}.")
        return 0


class _Steps(_Processor):
    command = "steps"
    description = "The step catalog: type, group, title, availability and the permissions it needs"
    required_permissions = [P.read]
    parameters = [JSON_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        catalog = self.service.step_catalog(terminal_caller())
        if flag(command, "json"):
            _json(out, catalog)
            return 0
        out.table([[s["type"], s["group"], s["title"], s["available"], ", ".join(s.get("requiredPermissions") or [])] for s in catalog],
                  [col.code("Type"), col.text("Group"), col.text("Title"), col.bool("Available"), col.text("Permissions")])
        return 0


def _ms(v: Optional[int]) -> str:
    """``840 ms``, ``4.10 s``, ``12.3 s``: JavaScript's ``toFixed`` of the Node server (the exact value of the double, a tie rounds up)."""
    if v is None:
        return "-"
    if v < 1000:
        return f"{v} ms"
    places = Decimal("0.01") if v < 10_000 else Decimal("0.1")
    return f"{Decimal(v / 1000).quantize(places, rounding=ROUND_HALF_UP)} s"


class _Stats(_Processor):
    command = "stats"
    description = "How the flows are doing: runs now, runs in a range by status, durations, the busiest and the failing flows"
    required_permissions = [P.read]
    parameters = [Param("range", "The range: 1h, 24h (default) or 7d", False, "string"), JSON_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        stats = await self.service.stats(terminal_caller(), {"range": arg(command, "range")})
        if flag(command, "json"):
            _json(out, stats)
            return 0
        out.heading(f"Flows: the last {stats['range']}", icon="file")
        out.key_value([{"key": "Flows", "value": f"{stats['flows']['total']} ({stats['flows']['enabled']} enabled)"}])
        out.heading("Now", level=2)
        now = stats["now"]
        out.key_value([{"key": "Running", "value": str(now["running"])}, {"key": "Waiting", "value": str(now["waiting"])}, {"key": "Queued", "value": str(now["queued"])},
                       {"key": "Waiting since", "value": now["waitingSince"] or "-"}])
        out.heading("Runs", level=2)
        runs = stats["runs"]
        out.key_value([{"key": "Total", "value": str(runs["total"])}, {"key": "Completed", "value": str(runs["completed"])}, {"key": "Failed", "value": str(runs["failed"])},
                       {"key": "Timed out", "value": str(runs["timedOut"])}, {"key": "Cancelled", "value": str(runs["cancelled"])}, {"key": "Active", "value": str(runs["active"])}])
        out.heading("Duration", level=2)
        d = stats["durationMs"]
        out.key_value([{"key": "Average", "value": _ms(d["avg"])}, {"key": "p95", "value": _ms(d["p95"])}, {"key": "Longest", "value": _ms(d["max"])},
                       {"key": "Runs measured", "value": str(d["sample"])}])
        if runs["total"] == 0:
            out.info(f"No runs in the last {stats['range']}.")
            return 0
        out.heading("Top flows", level=2)
        out.table([[f["flowName"], f["runs"], f["failed"], "" if f["avgMs"] is None else _ms(f["avgMs"]), f["lastRunAt"]] for f in stats["topFlows"]],
                  [col.text("Flow"), col.number("Runs"), col.number("Failed"), col.text("Average"), col.datetime("Last run")])
        if stats["failing"]:
            out.heading("Failing flows", level=2)
            out.table([[f["flowName"], f["failed"], f["lastFailedAt"], f["lastError"] or ""] for f in stats["failing"]],
                      [col.text("Flow"), col.number("Failed"), col.datetime("Last failed"), col.code("Last error")])
        return 0


class _SourcesReload(_Processor):
    command = "reload"
    description = "Reloads a definition source now (flows sources reload <id>); a fault keeps the previous flows and exits 1"
    required_permissions = [P.admin]
    parameters = [JSON_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        positional = get_positionals(command)
        if not positional:
            return _fail(out, "name the source: flows sources reload <id>")
        info = await self.service.reload_source(terminal_caller(), positional[0])
        if flag(command, "json"):
            _json(out, info)
        else:
            out.success(f"Source {positional[0]} reloaded: {info.get('flows', 0)} flow(s).")
        return 0


class _Sources(_Processor):
    command = "sources"
    description = "The flow definition sources (code, files, directory, package, plugins) with their state; `sources reload <id>` reloads one"
    required_permissions = [P.admin]
    parameters = [JSON_FLAG]

    def __init__(self, service: FlowsService) -> None:
        super().__init__(service)
        self._processors = [_SourcesReload(service)]

    @property
    def processors(self) -> list:
        return self._processors

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        sources = self.service.list_sources(terminal_caller())
        if flag(command, "json"):
            _json(out, sources)
            return 0
        out.table([[x["id"], x["title"], x["kind"], x["mode"], x["flows"], x.get("lastLoadedAt", ""), x.get("error", "")] for x in sources],
                  [col.code("Id"), col.text("Title"), col.text("Kind"), col.text("Mode"), col.number("Flows"), col.text("Loaded"), col.text("Error")],
                  row_command=[f"flows sources reload {x['id']}" if x["reloadable"] else "flows sources" for x in sources])
        return 0


DEFINITION_FLAG = Param("definition", "The flow as YAML or JSON text", True, "string")


class _Check(_Processor):
    command = "check"
    read_only = True
    description = "Checks YAML text and lists the problems as line:column code message; nothing is saved (exit 1 when there are any)"
    required_permissions = [P.read]
    parameters = [DEFINITION_FLAG, JSON_FLAG]
    examples = [CliCommandExample("flows check --definition 'name: x\\ntrigger:\\n  type: manual'", "Checks a flow")]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        result = await self.service.yaml_check(terminal_caller(), {"yaml": arg(command, "definition")})
        if flag(command, "json"):
            _json(out, result)
        elif not result["errors"]:
            names = ", ".join(f["name"] for f in result["flows"])
            out.success(f"{len(result['flows'])} flow(s) read without problems{': ' + names if result['flows'] else ''}.")
        else:
            for e in result["errors"]:
                out.error(f"{e['line']}:{e['column']} {e['code']} {e['message']}")
        return 0 if not result["errors"] else 1


class _Export(_Processor):
    command = "export"
    description = "Prints a flow as YAML (--json: { yaml })"
    required_permissions = [P.read]
    parameters = [JSON_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        result = await self.service.to_yaml(terminal_caller(), {"ids": [self.name_of(command, "flows export <name>")]})
        if flag(command, "json"):
            _json(out, result)
        else:
            out.text(result["yaml"][:-1] if result["yaml"].endswith("\n") else result["yaml"])
        return 0


class _Import(_Processor):
    command = "import"
    description = "Imports the flows of YAML or JSON text as drafts, all or none (--overwrite replaces the draft of an existing flow)"
    required_permissions = [P.edit]
    parameters = [DEFINITION_FLAG, Param("overwrite", "Replace the draft of a flow of the same name", False, "boolean"), JSON_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        try:
            result = await self.service.import_yaml(terminal_caller(), {"yaml": arg(command, "definition"), "overwrite": flag(command, "overwrite")})
        except FlowsError as err:
            if err.code == "invalid_yaml" and not flag(command, "json"):
                for e in (err.details or {}).get("errors") or []:
                    out.error(f"{e['line']}:{e['column']} {e['code']} {e['message']}")
                out.error("Error: nothing was imported")
                return 1
            raise
        if flag(command, "json"):
            _json(out, result)
        else:
            for f in result["flows"]:
                out.success(f"{f['name']} {'created' if f['created'] else 'replaced'}.")
        return 0


class _RunsList(_Processor):
    command = "list"
    read_only = True
    description = "Lists runs, newest first"
    required_permissions = [P.read]
    parameters = [Param("flow", "Only runs of this flow", False, "string"),
                  Param("status", "queued, running, waiting, completed, failed, cancelled, timed_out (a comma separated list)", False, "string"),
                  Param("waiting-for", "Only runs waiting for these kinds: task, event, timer, retry, subflow, debugger, queue, worker", False, "string"),
                  Param("waiting-over", "Only runs waiting longer than this (30m, 1h, 2d)", False, "string"),
                  Param("debug", "Only debug runs", False, "boolean"), JSON_FLAG, *QdPaging.parameters(20)]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        page = QdPaging.from_command(command, 20)
        query: dict[str, Any] = {k: v for k, v in {"flow": arg(command, "flow"), "status": arg(command, "status"), "waitingFor": arg(command, "waiting-for") or arg(command, "waitingFor"),
                                                    "waitingOver": arg(command, "waiting-over") or arg(command, "waitingOver"), "debug": True if flag(command, "debug") else None}.items() if v is not None}
        result = await self.service.runs(terminal_caller(), {**query, **_page_query(page)})
        if flag(command, "json"):
            _json(out, result)
            return 0
        if not result["items"]:
            out.info("No runs.")
            return 0
        out.table([[r["id"], r["flowName"] + (" (debug)" if r.get("debug") else ""), r["status"], waiting_text(r["waitingFor"]) if r.get("waitingFor") else "",
                    (r.get("startedBy") or {}).get("userName") or "", r["createdAt"], r.get("completedAt") or ""] for r in result["items"]],
                  [col.code("Run"), col.text("Flow"), col.status("Status", RUN_TONES), col.text("Waiting for"), col.text("Started by"), col.datetime("Created"), col.datetime("Completed")],
                  page=page, total=result["total"], row_command=[f"flows runs show {r['id']}" for r in result["items"]])
        return 0


class _RunsShow(_Processor):
    command = "show"
    read_only = True
    description = "One run with its steps"
    required_permissions = [P.read]
    parameters = [JSON_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        positional = get_positionals(command)
        if not positional:
            return _fail(out, "name the run: flows runs show <id>")
        caller = terminal_caller()
        run = await self.service.run(caller, positional[0])
        steps = await self.service.steps(caller, positional[0], {"size": 100})
        if flag(command, "json"):
            _json(out, {**run, "steps": steps["items"]})
            return 0
        out.heading(f"Run {run['id']}", icon="file")
        error = run.get("error")
        out.key_value([{"key": "Flow", "value": f"{run['flowName']}{' v' + str(run['flowVersion']) if run.get('flowVersion') else ' (draft)'}"},
                       {"key": "Status", "value": run["status"]}, {"key": "Created", "value": run["createdAt"]},
                       {"key": "Completed", "value": run.get("completedAt") or ""}, {"key": "Error", "value": f"{error['code']}: {error['message']}" if error else ""},
                       {"key": "Output", "value": "" if run.get("output") is None else json.dumps(run["output"], ensure_ascii=False, separators=(",", ":"))}])
        out.table([[s["seq"], s["nodeId"], s["type"], s["status"], s["attempt"], s.get("port") or "", (s.get("error") or {}).get("message", "")] for s in steps["items"]],
                  [col.number("#"), col.code("Step"), col.text("Type"), col.status("Status", RUN_TONES), col.number("Attempt"), col.text("Port"), col.text("Error")])
        return 0


class _RunsAction(_Processor):
    required_permissions = [P.run]
    parameters = [JSON_FLAG]

    def __init__(self, service: FlowsService, command: str) -> None:
        super().__init__(service)
        self._command = command

    @property
    def command(self) -> str:  # type: ignore[override]
        return self._command

    @property
    def description(self) -> str:  # type: ignore[override]
        return "Cancels a run (a running step gets the abort signal)" if self._command == "cancel" else "Retries a failed or timed out run from the step that failed"

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        positional = get_positionals(command)
        if not positional:
            return _fail(out, f"name the run: flows runs {self._command} <id>")
        run_id = positional[0]
        result = await (self.service.cancel if self._command == "cancel" else self.service.retry)(terminal_caller(), run_id)
        if flag(command, "json"):
            _json(out, result)
        else:
            out.success(f"Run {run_id} is being cancelled." if self._command == "cancel" else f"Run {run_id} is queued again.")
        return 0


class _RunsPrune(_Processor):
    command = "prune"
    destructive = True
    description = "Deletes finished runs older than a duration (needs --yes)"
    required_permissions = [P.admin]
    parameters = [Param("older", "Older than: 30d, 12h, 90m (at least 1m)", True, "string"), YES_FLAG, JSON_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        older = arg(command, "older")
        ms = parse_duration(older) if older is not None else None
        if ms is None:
            return _fail(out, "--older must be a duration such as 30d, 12h or 90m")
        if not flag(command, "yes"):
            return _fail(out, f"this deletes finished runs older than {older}: add --yes to confirm")
        result = await self.service.prune_runs(terminal_caller(), ms)
        if flag(command, "json"):
            _json(out, result)
        else:
            out.success(f"{result['removed']} run(s) deleted.")
        return 0


class _Runs(CliCommandProcessor):
    command = "runs"
    description = "Runs: list (default), show, cancel, retry, prune"
    value_required = False

    def __init__(self, service: FlowsService) -> None:
        self._list = _RunsList(service)
        self._processors = [self._list, _RunsShow(service), _RunsAction(service, "cancel"), _RunsAction(service, "retry"), _RunsPrune(service)]

    @property
    def processors(self) -> list:
        return self._processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return await self._list.handle_output(command, out)


class CliFlowsCommandProcessor(CliCommandProcessor):
    """``flows``: the flows, their versions and runs, from the terminal."""

    command = "flows"
    description = "Flows: automations of triggers, commands, HTTP calls, events and notifications; their versions and runs"
    module = "flows"
    icon = "🔀"
    value_required = False
    required_permissions: list = []

    def __init__(self, service: FlowsService, actions: Any = None, tasks: Any = None) -> None:
        self._list = _List(service)
        self._processors = [self._list, _Show(service), _Validate(service), _Publish(service), _Enable(service, "enable"), _Enable(service, "disable"),
                            _Duplicate(service), _Delete(service), _Run(service), _Runs(service), _Steps(service), _Stats(service), _Sources(service), _Check(service), _Export(service), _Import(service)]
        if actions is not None:
            from .actions.commands import FlowsActionsProcessor

            self._processors.append(FlowsActionsProcessor(actions))
        if tasks is not None:
            from .tasks.commands import FlowsTasksProcessor

            self._processors.append(FlowsTasksProcessor(tasks))

    @property
    def processors(self) -> list:
        return self._processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return await self._list.handle_output(command, out)
