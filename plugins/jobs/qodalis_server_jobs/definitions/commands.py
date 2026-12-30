"""The ``jobs`` terminal command: ``jobs list``, ``jobs trigger <id|name> [--params <json>]`` and ``jobs definitions ...`` (list, show, create, update,
delete, test, versions, restore, check, import, export).  Each subcommand declares the permission it needs (the executor checks it, the service again)."""

from __future__ import annotations

import json
from typing import Any, Optional, Sequence

from qodalis_server_abstractions import (
    CliCommandParameterDescriptor as Param,
    CliCommandProcessor,
    CliModule,
    CliOutput,
    QdPaging,
    CliProcessCommand,
    ICliCommandProcessor,
    col,
    get_positionals,
)

from ..qd_job_scheduler import QdJobScheduler, InvalidInputError, InvalidOperationError
from .controller import terminal_caller
from .errors import JobDefinitionError
from .service import JOBS_PERMISSIONS as P
from .service import JobDefinitionsService

TONES = {"completed": "success", "failed": "error", "timed_out": "error", "cancelled": "muted"}
JSON_FLAG = Param("json", "Print the result as JSON", False, "boolean")
YES_FLAG = Param("yes", "Confirm the action", False, "boolean")
DEFINITION = Param("definition", "The job as YAML or JSON text", True, "string")
PARAMS = Param("params", "The job's parameters as JSON: --params '{\"name\":\"Ana\"}'", False, "string")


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


def _json(out: CliOutput, value: Any) -> None:
    out.text(json.dumps(value, indent=2, ensure_ascii=False, default=str))


def _page_query(page: Any) -> dict[str, int]:
    size = min(max(page.take, 1), 100)
    return {"page": page.skip // size + 1, "size": size}


def params_of(command: CliProcessCommand) -> Optional[dict[str, Any]]:
    """``--params <json>``: an object, or ``None`` when not given."""
    text = arg(command, "params")
    if text is None:
        return None
    try:
        value = json.loads(text)
    except ValueError:
        raise JobDefinitionError(400, "invalid_input", "--params must be JSON", "params") from None
    if not isinstance(value, dict):
        raise JobDefinitionError(400, "invalid_input", "--params must be a JSON object", "params")
    return value


def _name_of(command: CliProcessCommand, usage: str, index: int = 0) -> str:
    positional = get_positionals(command)
    if len(positional) <= index:
        raise JobDefinitionError(400, "invalid_input", f"name the job: {usage}")
    return positional[index]


def _message(err: Any) -> Any:
    return err.message if isinstance(err, JobDefinitionError) else err


def _print_yaml_errors(out: CliOutput, err: Any) -> bool:
    if isinstance(err, JobDefinitionError) and err.code == "invalid_yaml":
        for e in (err.details or {}).get("errors") or []:
            out.error(f"{e['line']}:{e['column']} {e['code']} {e['message']}")
        return True
    return False


class _Processor(CliCommandProcessor):
    value_required = False

    def __init__(self, service: JobDefinitionsService) -> None:
        self.service = service

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        try:
            return await self.run(command, out) or 0
        except Exception as exc:  # noqa: BLE001 - shown to the user
            return self.failed(command, out, exc)

    def failed(self, command: CliProcessCommand, out: CliOutput, exc: Exception) -> int:
        return _fail(out, _message(exc))

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:  # pragma: no cover - abstract
        raise NotImplementedError


class _YamlProcessor(_Processor):
    """A command whose YAML problems print as ``line:column code message`` (unless ``--json``) and which says what was not done."""

    nothing_done = ""

    def failed(self, command: CliProcessCommand, out: CliOutput, exc: Exception) -> int:
        if not flag(command, "json") and _print_yaml_errors(out, exc):
            if self.nothing_done:
                out.error(f"Error: {self.nothing_done}")
            return 1
        return _fail(out, _message(exc))


class _List(_Processor):
    command = "list"
    description = "Lists the jobs defined at runtime: name, kind, origin and state"
    required_permissions = [P["read"]]
    parameters = [Param("q", "Text in the name, title or description", False, "string"), JSON_FLAG, *QdPaging.parameters(20)]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        page = QdPaging.from_command(command, 20)
        query: dict[str, Any] = {"q": arg(command, "q"), **_page_query(page)}
        result = await self.service.list(terminal_caller(), query)
        if flag(command, "json"):
            _json(out, result)
            return 0
        if not result["items"]:
            out.info("No jobs defined at runtime.")
            return 0
        out.table([[j["name"], j.get("title", ""), j["kind"], j["origin"], "enabled" if j["enabled"] else "disabled"] for j in result["items"]],
                  [col.code("Name"), col.text("Title"), col.text("Kind"), col.text("Origin"), col.status("State", {"enabled": "success", "disabled": "muted"})],
                  page=page, total=result["total"], row_command=[f"jobs definitions show {j['name']}" for j in result["items"]])
        return 0


class _Show(_Processor):
    command = "show"
    read_only = True
    description = "One job defined at runtime (--yaml prints its YAML)"
    required_permissions = [P["read"]]
    parameters = [Param("yaml", "Print the definition as YAML", False, "boolean"), JSON_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        view = await self.service.get(terminal_caller(), _name_of(command, "jobs definitions show <name>"))
        if flag(command, "yaml"):
            text = (await self.service.to_yaml(terminal_caller(), {"ids": [view["name"]]}))["yaml"]
            if flag(command, "json"):
                _json(out, {"yaml": text})
            else:
                out.text(text[:-1] if text.endswith("\n") else text)
        elif flag(command, "json"):
            _json(out, view)
        else:
            version = f", version {view['definitionVersion']}" if view.get("definitionVersion") else ""
            out.text(f"{view['name']} ({view['origin']}, {view['kind']}, revision {view['revision']}{version}, {'enabled' if view['enabled'] else 'disabled'})")
            out.text(json.dumps(view["definition"], indent=2, ensure_ascii=False))
        return 0


class _Create(_YamlProcessor):
    command = "create"
    description = "Creates the jobs of YAML or JSON text (all or none; fails when a name exists)"
    required_permissions = [P["edit"]]
    parameters = [DEFINITION, JSON_FLAG]
    nothing_done = "nothing was created"

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        result = await self.service.import_yaml(terminal_caller(), {"yaml": arg(command, "definition")})
        if flag(command, "json"):
            _json(out, result)
        else:
            for j in result["definitions"]:
                out.success(f"{j['name']} created.")
        return 0


class _Update(_YamlProcessor):
    command = "update"
    description = "Replaces the definition of a job with YAML or JSON text of one job (every save is a version)"
    required_permissions = [P["edit"]]
    parameters = [DEFINITION, Param("expected-revision", "The revision you read (default: the current one)", False, "number"), JSON_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        caller = terminal_caller()
        name = _name_of(command, "jobs definitions update <name> --definition <yaml>")
        current = await self.service.get(caller, name)
        read = await self.service.yaml_check(caller, {"yaml": arg(command, "definition")})
        if read["errors"]:
            raise JobDefinitionError.invalid_yaml(read["errors"])
        if len(read["jobs"]) != 1:
            raise JobDefinitionError(400, "invalid_field", "definition must hold exactly one job", "definition")
        revision = arg(command, "expected-revision")
        expected = current["revision"] if revision is None else _number(revision)
        view = await self.service.update(caller, name, {"definition": read["jobs"][0]["definition"], "expectedRevision": expected})
        if flag(command, "json"):
            _json(out, view)
        else:
            out.success(f"{view['name']} updated (revision {view['revision']}, version {view['definitionVersion']}).")
        return 0


def _number(text: str) -> Any:
    try:
        return int(text) if float(text) == int(float(text)) else float(text)
    except ValueError:
        return float("nan")


class _Delete(_Processor):
    command = "delete"
    description = "Deletes a job defined at runtime (needs --yes); its run history stays"
    required_permissions = [P["edit"]]
    parameters = [YES_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        name = _name_of(command, "jobs definitions delete <name> --yes")
        if not flag(command, "yes"):
            return _fail(out, f"this deletes the job {name}: add --yes to confirm")
        await self.service.remove(terminal_caller(), name)
        out.success(f"{name} deleted.")
        return 0


class _Test(_Processor):
    command = "test"
    description = "Runs a job now, outside its schedule, and prints its log (exit 1 unless it completed); --params <json> gives its parameters"
    required_permissions = [P["manage"]]
    parameters = [PARAMS, JSON_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        result = await self.service.test(terminal_caller(), _name_of(command, "jobs definitions test <name> [--params <json>]"), {"params": params_of(command)})
        if flag(command, "json"):
            _json(out, result)
        else:
            for line in result["logs"]:
                out.text(f"{line['timestamp']} {line['level'].ljust(7)} {line['message']}")
            text = f"Test run: {result['status']} in {result['duration']} ms{' - ' + result['error'] if result.get('error') else ''}"
            (out.success if result["status"] == "completed" else out.error)(text)
        return 0 if result["status"] == "completed" else 1


class _Versions(_Processor):
    command = "versions"
    read_only = True
    description = "The saved versions of a job, newest first"
    required_permissions = [P["read"]]
    parameters = [JSON_FLAG, *QdPaging.parameters(20)]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        page = QdPaging.from_command(command, 20)
        result = await self.service.versions(terminal_caller(), _name_of(command, "jobs definitions versions <name>"), _page_query(page))
        if flag(command, "json"):
            _json(out, result)
        else:
            out.table([[v["version"], v["savedAt"], v.get("savedBy") or "", v.get("note") or ""] for v in result["items"]],
                      [col.number("Version"), col.datetime("Saved"), col.text("By"), col.text("Note")], page=page, total=result["total"])
        return 0


class _Restore(_Processor):
    command = "restore"
    destructive = True
    description = "Saves an earlier version of a job as a new version (jobs definitions restore <name> <version>)"
    required_permissions = [P["edit"]]
    parameters = [JSON_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        name = _name_of(command, "jobs definitions restore <name> <version>")
        positional = get_positionals(command)
        try:
            version = int(positional[1])
        except (IndexError, ValueError):
            return _fail(out, "name the version: jobs definitions restore <name> <version>")
        view = await self.service.restore(terminal_caller(), name, version)
        if flag(command, "json"):
            _json(out, view)
        else:
            out.success(f"{name} restored from version {version} (now version {view['definitionVersion']}).")
        return 0


class _Check(_Processor):
    command = "check"
    read_only = True
    description = "Checks YAML text and lists the problems as line:column code message; nothing is saved (exit 1 when there are any)"
    required_permissions = [P["read"]]
    parameters = [DEFINITION, JSON_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        result = await self.service.yaml_check(terminal_caller(), {"yaml": arg(command, "definition")})
        if flag(command, "json"):
            _json(out, result)
        elif not result["errors"]:
            out.success(f"{len(result['jobs'])} job(s) read, no problems.")
        else:
            for e in result["errors"]:
                out.error(f"{e['line']}:{e['column']} {e['code']} {e['message']}")
        return 0 if not result["errors"] else 1


class _Import(_YamlProcessor):
    command = "import"
    destructive = True
    description = "Imports the jobs of YAML or JSON text, all or none (--overwrite replaces a job of the same name)"
    required_permissions = [P["edit"]]
    parameters = [DEFINITION, Param("overwrite", "Replace a job of the same name", False, "boolean"), JSON_FLAG]
    nothing_done = "nothing was imported"

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        result = await self.service.import_yaml(terminal_caller(), {"yaml": arg(command, "definition"), "overwrite": flag(command, "overwrite")})
        if flag(command, "json"):
            _json(out, result)
        else:
            for j in result["definitions"]:
                out.success(f"{j['name']} imported (revision {j['revision']}).")
        return 0


class _Export(_Processor):
    command = "export"
    read_only = True
    description = "Prints a job as YAML (--json: { yaml })"
    required_permissions = [P["read"]]
    parameters = [JSON_FLAG]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        result = await self.service.to_yaml(terminal_caller(), {"ids": [_name_of(command, "jobs definitions export <name>")]})
        if flag(command, "json"):
            _json(out, result)
        else:
            out.text(result["yaml"][:-1] if result["yaml"].endswith("\n") else result["yaml"])
        return 0


class _Definitions(CliCommandProcessor):
    command = "definitions"
    description = "Jobs defined at runtime: list (default), show [--yaml], create, update, delete, test, versions, restore, check, import, export"
    value_required = False
    required_permissions = [P["read"]]

    def __init__(self, service: JobDefinitionsService) -> None:
        self._list = _List(service)
        self._processors = [self._list, _Show(service), _Create(service), _Update(service), _Delete(service), _Test(service), _Versions(service), _Restore(service),
                            _Check(service), _Import(service), _Export(service)]

    @property
    def processors(self) -> list:
        return self._processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return await self._list.handle_output(command, out)


class _Trigger(CliCommandProcessor):
    command = "trigger"
    description = "Runs a job now (its id or name); --params <json> gives the values of its parameters (defaults fill the rest)"
    value_required = False
    required_permissions = [P["manage"]]
    parameters = [PARAMS, JSON_FLAG]

    def __init__(self, scheduler: QdJobScheduler) -> None:
        self.scheduler = scheduler

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        try:
            wanted = _name_of(command, "jobs trigger <id|name> [--params <json>]")
            regs = self.scheduler.registrations
            reg = regs.get(wanted) or next((r for r in regs.values() if r.options.name == wanted), None)
            if reg is None:
                raise JobDefinitionError(404, "not_found", f"job {wanted} not found")
            params = params_of(command)
            result = await self.scheduler.trigger(reg.id, params)
            await self.scheduler._broadcast({"type": "job:triggered", "jobId": reg.id, "actor": terminal_caller().user_name})  # noqa: SLF001 - the API's event
            queued = result == "queued"
            if flag(command, "json"):
                _json(out, {"ok": True, "id": reg.id, "queued": queued})
            else:
                out.success(f"{reg.id} queued." if queued else f"{reg.id} triggered.")
            return 0
        except (InvalidInputError, InvalidOperationError) as exc:
            out.error(f"Error: {exc}")
            return 1
        except Exception as exc:  # noqa: BLE001
            return _fail(out, _message(exc))


class _JobsList(CliCommandProcessor):
    command = "list"
    description = "Lists every job of the scheduler: id, state, schedule and last run"
    value_required = False
    required_permissions = [P["read"]]
    parameters = [JSON_FLAG]

    def __init__(self, scheduler: QdJobScheduler) -> None:
        self.scheduler = scheduler

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        from ..qd_jobs_controller import _job_dto

        jobs = [_job_dto(r, self.scheduler.history_retention) for r in self.scheduler.registrations.values()]
        if flag(command, "json"):
            _json(out, jobs)
            return 0
        if not jobs:
            out.info("No jobs.")
            return 0
        out.table([[j["id"], j.get("origin") or "code", j["status"], j.get("schedule") or j.get("interval") or "", j.get("lastRunStatus") or "", j.get("lastRunAt") or ""] for j in jobs],
                  [col.code("Id"), col.text("Origin"), col.text("State"), col.text("When"), col.status("Last run", TONES), col.datetime("Last started")])
        return 0


class CliJobsCommandProcessor(CliCommandProcessor):
    """``jobs``: the scheduler's jobs, and jobs defined at runtime (``jobs definitions ...``)."""

    command = "jobs"
    description = "Jobs: the scheduler's jobs, and jobs defined at runtime (jobs definitions ...)"
    module = "jobs"
    icon = "⏱️"
    value_required = False
    required_permissions: list = []

    def __init__(self, scheduler: QdJobScheduler, service: JobDefinitionsService) -> None:
        self._list = _JobsList(scheduler)
        self._processors = [self._list, _Trigger(scheduler), _Definitions(service)]

    @property
    def processors(self) -> list:
        return self._processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return await self._list.handle_output(command, out)


class JobsModule(CliModule):
    def __init__(self, processor: ICliCommandProcessor) -> None:
        self._processors = [processor]

    @property
    def name(self) -> str:
        return "jobs"

    @property
    def version(self) -> str:
        return "1.0.0"

    @property
    def description(self) -> str:
        return "Jobs: the scheduler's jobs and jobs defined at runtime"

    @property
    def icon(self) -> str:
        return "⏱️"

    @property
    def processors(self) -> Sequence[ICliCommandProcessor]:
        return self._processors
