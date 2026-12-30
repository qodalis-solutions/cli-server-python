"""The ``docker`` terminal commands, output v2 (typed tables with status tones, key-value panels, progress; errors are one
``Error: <text>`` line, exit 1).  They call the same service as the routes, so hide, protect and read-only hold for them
too.  The output of each is the one of the Node plugin (``docs/output-v2-commands.md`` there)."""

from __future__ import annotations

import asyncio
import json
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional, Sequence

from qodalis_server_abstractions import (
    CliCommandExample,
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliModule,
    CliOutput,
    CliPromptUnavailableError,
    CliProcessCommand,
    QdSessionUnavailableError,
    ICliCommandProcessor,
    col,
    get_positionals,
    quote_shell_word,
    split_shell_words,
)

from .controller import DOCKER_ADMIN, DOCKER_EXEC, DOCKER_MANAGE, DOCKER_READ
from .engine import DockerError
from .exec_socket import EXEC_SOCKET_PATH
from .registries import normalize_registry_server
from .run_options import RUN_OPTION_NAMES, parse_options, words_after_verb
from .service import CONTAINER_ACTIONS, DockerCaller, DockerService
from .shapes import parse_time

_HOST = CliCommandParameterDescriptor("host", "The Docker host (default: local)", False, "string")
_JSON = CliCommandParameterDescriptor("json", "Print the result as JSON", False, "boolean")
_YES = CliCommandParameterDescriptor("yes", "Do not ask for confirmation", False, "boolean", aliases=["y"])


def _force(text: str) -> CliCommandParameterDescriptor:
    return CliCommandParameterDescriptor("force", text, False, "boolean")


CONTAINER_STATE_TONES = {"running": "success", "paused": "warning", "restarting": "warning", "removing": "warning", "created": "muted", "exited": "muted", "dead": "error"}
HEALTH_TONES = {"healthy": "success", "unhealthy": "error", "starting": "warning"}
STACK_STATE_TONES = {"running": "success", "partial": "warning", "stopped": "muted", "down": "muted"}
HOST_STATE_TONES = {"reachable": "success", "unreachable": "error"}


def _host_of(command: CliProcessCommand) -> Optional[str]:
    h = (command.args or {}).get("host")
    return h if isinstance(h, str) and h else None


def _flag(command: CliProcessCommand, name: str, alias: Optional[str] = None) -> bool:
    for key in (name, alias):
        if not key:
            continue
        v = (command.args or {}).get(key)
        if v is True or v == "true":
            return True
    return False


def _str_arg(command: CliProcessCommand, *names: str) -> Optional[str]:
    for name in names:
        v = (command.args or {}).get(name)
        if isinstance(v, str):
            return v
    return None


def _caller() -> DockerCaller:
    """The user running the command (``get_qd_caller``), when the server provides it; ``signed_in`` feeds the sign-in rule."""
    try:
        from qodalis_server import get_qd_caller  # the server package, optional here
    except ImportError:
        return DockerCaller()
    caller = get_qd_caller()
    name = getattr(caller, "user_name", None) if caller is not None else None
    admin = False  # no principal: the service decides (allowUnprotected)
    if caller is not None:
        can = getattr(caller, "can", None)
        admin = bool(can(DOCKER_ADMIN)) if callable(can) else False
    return DockerCaller(name=name or None, signed_in=caller is not None, admin=admin)


def _fail(out: CliOutput, err: Any) -> int:
    """``Error: <message>`` (error style); exit code 1."""
    text = err.message if isinstance(err, DockerError) else str(err)
    out.error(text if text.startswith("Error: ") else f"Error: {text}")
    return 1


async def _guarded(out: CliOutput, body: Any) -> int:
    """Runs a command body, turning any error into the ``Error:`` line."""
    try:
        code = await body()
        return 0 if code is None else code
    except (CliPromptUnavailableError, QdSessionUnavailableError):
        # the framework writes the one error of a prompt or a session nobody can answer
        raise
    except Exception as err:  # noqa: BLE001
        return _fail(out, err)


def _print_json(out: CliOutput, payload: Any) -> int:
    out.text(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


def format_bytes(value: float) -> str:
    """1536 -> ``1.5 KB``."""
    units = ["B", "KB", "MB", "GB", "TB"]
    unit = 0
    while value >= 1024 and unit < len(units) - 1:
        value /= 1024
        unit += 1
    if unit == 0:
        shown = str(int(value)) if float(value).is_integer() else str(value)
    else:
        shown = f"{value:.{1 if value < 10 else 0}f}"
    return f"{shown} {units[unit]}"


def ports_text(container: dict[str, Any]) -> str:
    """``8080->80/tcp, 5432/tcp``: the ports of a container, the IPv4 and IPv6 binding of one port shown once."""
    seen: list[str] = []
    for p in container["ports"]:
        text = f"{p['public']}->{p['private']}/{p['type']}" if p.get("public") else f"{p['private']}/{p['type']}"
        if text not in seen:
            seen.append(text)
    return ", ".join(seen)


def _duration_seconds(text: str) -> Optional[int]:
    m = re.match(r"^(\d+)([smhd])$", text.strip())
    if not m:
        return None
    return int(m.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]


def _iso_ms(seconds: float) -> str:
    moment = datetime.fromtimestamp(math.floor(seconds * 1000) / 1000, tz=timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def _since_of(command: CliProcessCommand, now: datetime) -> dict[str, Any] | str:
    """``--since``: a duration (``10m``) before now or an ISO time; an ``Error:`` text when invalid."""
    raw = (command.args or {}).get("since")
    if raw is None:
        return {}
    text = str(raw)
    if raw is True or not text:
        return "Error: --since needs a value"
    seconds = _duration_seconds(text)
    if seconds is not None:
        return {"seconds": seconds, "iso": _iso_ms(now.timestamp() - seconds)}
    parsed = parse_time(text)
    if parsed is None:
        return "Error: --since must be a duration (30s, 10m, 2h, 1d) or an ISO 8601 time"
    return {"iso": _iso_ms(parsed), "seconds": max(1, math.floor((now.timestamp() - parsed) + 0.5))}


def _whole_arg(command: CliProcessCommand, name: str, low: int, high: int) -> int | None | str:
    raw = (command.args or {}).get(name)
    if raw is None or raw is True:
        return None
    try:
        n = float(raw) if not isinstance(raw, bool) else float("nan")
    except (TypeError, ValueError):
        n = float("nan")
    if n != n or not n.is_integer() or n < low or n > high:
        return f"Error: --{name} must be a whole number from {low} to {high}"
    return int(n)


def _names(items: Sequence[str]) -> str:
    return ", ".join(items)


async def _confirmed(command: CliProcessCommand, out: CliOutput, question: str) -> bool:
    """Asks ``question`` (flag ``yes``, ``-y``); false when declined."""
    if _flag(command, "y"):
        return True
    return await out.confirm(question, flag="yes")


def _write_containers(out: CliOutput, containers: list[dict[str, Any]], with_stack: bool) -> None:
    columns = [col.text("Name"), col.text("Image"), col.status("State", CONTAINER_STATE_TONES), col.text("Status"), col.status("Health", HEALTH_TONES), col.text("Ports")]
    if with_stack:
        columns.append(col.text("Stack"))
    out.table(
        [[c["name"], c["image"], c["state"], c["status"], c["health"] or "", ports_text(c), *([c["stack"] or ""] if with_stack else [])] for c in containers],
        columns,
        row_command=[f"docker inspect {c['name']}" for c in containers],
    )


async def _follow_operation(service: DockerService, start: dict[str, Any], out: CliOutput, running: str, done: str, failed: str) -> int:
    """Follows an operation (pull): one progress block whose label shows the bytes; the final label says the result."""
    progress = out.progress(running)
    last = ""
    waiter = asyncio.ensure_future(service.wait_operation(start["id"]))
    tick = service.progress_tick
    try:
        while tick > 0:
            await asyncio.wait({waiter}, timeout=tick)
            if waiter.done():
                break
            try:
                op = service.operation(start["id"], _caller())["operation"]
            except DockerError:
                continue
            if op.get("progress") and (op["kind"] == "pull" or op["kind"].startswith("container-")):
                label = f"{running}: {format_bytes(op['progress']['current'])} / {format_bytes(op['progress']['total'])}"
            elif op.get("message"):
                label = f"{running}: {op['message']}"
            else:
                label = running
            if label != last:
                last = label
                progress.update(0, label)
        final = await waiter
    finally:
        if not waiter.done():
            waiter.cancel()
    if final["state"] == "failed":
        progress.fail(failed)
        out.error(f"Error: {final.get('error')}")
        return 1
    progress.done(done)
    return 0


class _DockerProcessor(CliCommandProcessor):
    # plain attributes (not the base class's properties) so a processor can set them per instance
    command = ""
    description = ""
    aliases: Any = None
    examples: Any = None
    processors: Any = None
    parameters = [_HOST]
    required_permissions: list[str] | None = None  # type: ignore[assignment]

    def __init__(self, service: DockerService) -> None:
        self.service = service

    async def _guarded(self, out: CliOutput, body: Any) -> int:
        """:func:`_guarded`, after the sign-in rule (the Docker plugin needs a protected server unless ``allowUnprotected`` is on)."""

        async def checked() -> Any:
            self.service.assert_caller(_caller())
            return await body()

        return await _guarded(out, checked)


def _write_sub_commands(out: CliOutput, path: str, description: str, processors: Sequence[ICliCommandProcessor]) -> None:
    """``docker <group>`` run alone: a heading and the sub-commands."""
    out.heading(description, icon="server")
    out.table(
        [[p.command, p.description or ""] for p in processors],
        [col.code("Command"), col.text("Description")],
        row_command=[None if p.value_required else f"{path} {p.command}" for p in processors],
    )


def _write_hosts(out: CliOutput, hosts: list[dict[str, Any]]) -> None:
    out.table(
        [[h["name"], h["endpoint"], "reachable" if h["reachable"] else "unreachable", h.get("version") or "", h.get("containers")] for h in hosts],
        [col.text("Name"), col.text("Endpoint"), col.status("State", HOST_STATE_TONES), col.text("Version"), col.number("Containers")],
    )
    for h in hosts:
        if not h["reachable"] and h.get("error"):
            out.warning(f"{h['name']}: {h['error']}")


# -- hosts, ps, inspect, logs, stats ------------------------------------------------------------------------------------


class _HostsProcessor(_DockerProcessor):
    command = "hosts"
    read_only = True
    description = "Lists the Docker hosts and whether they answer"
    parameters = [_JSON]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            result = await self.service.hosts()
            if _flag(command, "json"):
                return _print_json(out, result)
            _write_hosts(out, result["hosts"])
            return None

        return await self._guarded(out, body)


class _PsProcessor(_DockerProcessor):
    command = "ps"
    read_only = True
    description = "Lists containers (the running ones; --all for every one)"
    aliases = ["ls"]
    examples = [CliCommandExample("docker ps --all --stack shop", "Every container of the stack shop")]
    parameters = [_HOST, CliCommandParameterDescriptor("all", "Include stopped containers", False, "boolean", aliases=["a"]),
                  CliCommandParameterDescriptor("stack", "Only this compose stack", False, "string"), _JSON]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            stack = command.args.get("stack") if isinstance(command.args.get("stack"), str) else None
            result = await self.service.list_containers(_host_of(command), all=_flag(command, "all", "a"), stack=stack)
            if _flag(command, "json"):
                return _print_json(out, result)
            if not result["containers"]:
                out.info("No containers.")
                return None
            _write_containers(out, result["containers"], True)
            return None

        return await self._guarded(out, body)


class _InspectProcessor(_DockerProcessor):
    command = "inspect"
    read_only = True
    description = "Shows a container in detail"
    value_required = True
    parameters = [_HOST, _JSON]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            refs = get_positionals(command)
            if not refs:
                return _fail(out, "name a container: docker inspect <container>")
            result = await self.service.get_container(_host_of(command), refs[0])
            if _flag(command, "json"):
                return _print_json(out, result)
            c = result["container"]
            out.panel("Container", lambda p: p.key_value([
                {"key": "Name", "value": c["name"]},
                {"key": "ID", "value": c["shortId"]},
                {"key": "Image", "value": c["image"]},
                {"key": "State", "value": c["state"], "type": "status", "tones": CONTAINER_STATE_TONES},
                {"key": "Status", "value": c["status"]},
                {"key": "Health", "value": c["health"] or "", "type": "status", "tones": HEALTH_TONES},
                {"key": "Created", "value": c["createdAt"], "type": "datetime"},
                {"key": "Started", "value": c["startedAt"], "type": "datetime"},
                {"key": "Finished", "value": c["finishedAt"], "type": "datetime"},
                {"key": "Exit code", "value": c["exitCode"], "type": "number"},
                {"key": "Restart policy", "value": c["restartPolicy"]},
                {"key": "Restarts", "value": c["restartCount"], "type": "number"},
                {"key": "Command", "value": " ".join(c["command"])},
                {"key": "Stack", "value": c["stack"] or ""},
                {"key": "Service", "value": c["service"] or ""},
                {"key": "Platform", "value": c["platform"]},
                {"key": "Protected", "value": c["protected"], "type": "bool"},
            ]))

            def ports(p: CliOutput) -> None:
                if not c["ports"]:
                    p.info("No ports.")
                else:
                    p.table([[x.get("ip", ""), x.get("public"), x["private"], x["type"]] for x in c["ports"]],
                            [col.text("IP"), col.number("Public"), col.number("Private"), col.text("Type")])

            def mounts(p: CliOutput) -> None:
                if not c["mounts"]:
                    p.info("No mounts.")
                else:
                    p.table([[m["type"], m["source"], m["destination"], m["rw"]] for m in c["mounts"]],
                            [col.text("Type"), col.text("Source"), col.text("Destination"), col.bool("Writable")])

            def networks(p: CliOutput) -> None:
                if not c["networks"]:
                    p.info("No networks.")
                else:
                    p.table([[n["name"], n["ip"], n["gateway"], n["mac"]] for n in c["networks"]],
                            [col.text("Name"), col.text("IP"), col.text("Gateway"), col.text("MAC")])

            def environment(p: CliOutput) -> None:
                if not c["env"]:
                    p.info("No environment.")
                else:
                    p.key_value([
                        {"key": e[:e.index("=")] if "=" in e else e, "value": e[e.index("=") + 1:] if "=" in e else ""} for e in c["env"]
                    ])

            out.panel("Ports", ports)
            out.panel("Mounts", mounts)
            out.panel("Networks", networks)
            out.panel("Environment", environment)
            return None

        return await self._guarded(out, body)


class _LogsProcessor(_DockerProcessor):
    command = "logs"
    description = "Shows the log of a container"
    examples = [CliCommandExample("docker logs web --tail 50 --since 10m", "The last 50 lines of the last ten minutes")]
    value_required = True
    parameters = [
        _HOST,
        CliCommandParameterDescriptor("tail", "How many lines (1-2000, default 100)", False, "number", aliases=["n"], default_value=100),
        CliCommandParameterDescriptor("since", "Only lines after this: 10m, 2h, 1d or an ISO 8601 time", False, "string"),
        CliCommandParameterDescriptor("timestamps", "Show the time of each line", False, "boolean", aliases=["t"]),
        CliCommandParameterDescriptor("follow", "Keep streaming new lines until stopped", False, "boolean", aliases=["f"]),
        _JSON,
    ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            refs = get_positionals(command)
            if not refs:
                return _fail(out, "name a container: docker logs <container>")
            ref = refs[0]
            tail = _whole_arg(command, "tail", 1, 2000)
            if tail is None:
                tail = _whole_arg(command, "n", 1, 2000)
            if isinstance(tail, str):
                return _fail(out, tail)
            since = _since_of(command, self.service.clock)
            if isinstance(since, str):
                return _fail(out, since)
            timestamps = _flag(command, "timestamps", "t")

            def write(lines: list[dict[str, Any]]) -> None:
                group: list[str] = []
                stream = ""

                def flush() -> None:
                    nonlocal group
                    if group:
                        out.text("\n".join(group), "warning" if stream == "stderr" else None)
                    group = []

                for line in lines:
                    if line["stream"] != stream:
                        flush()
                    stream = line["stream"]
                    group.append(f"{line['time']} {line['text']}" if timestamps and line.get("time") else line["text"])
                flush()

            if _flag(command, "follow", "f"):
                if not out.interactive:
                    return _fail(out, "--follow needs a streaming terminal")
                await self.service.follow_logs(_host_of(command), ref, write, tail=tail, since=since.get("iso"), timestamps=True)
                return None
            result = await self.service.logs(_host_of(command), ref, tail=tail, since=since.get("iso"), timestamps=True)
            if _flag(command, "json"):
                return _print_json(out, result)
            if not result["lines"]:
                out.info("No log lines.")
                return None
            write(result["lines"])
            return None

        return await self._guarded(out, body)


class _StatsProcessor(_DockerProcessor):
    command = "stats"
    description = "Shows CPU, memory, network and block I/O of the running containers"
    parameters = [_HOST, CliCommandParameterDescriptor("watch", "Refresh every 2 seconds until stopped", False, "boolean", aliases=["w"]), _JSON]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            refs = get_positionals(command)
            columns = [col.text("Name"), col.number("CPU (%)", "cpu"), col.bytes("Memory"), col.bytes("Limit"), col.number("Memory (%)", "memoryPercent"),
                       col.bytes("Net in"), col.bytes("Net out"), col.bytes("Block read"), col.bytes("Block write"), col.number("PIDs")]

            def rows(stats: list[dict[str, Any]]) -> list[list[Any]]:
                return [[s["name"], s["cpuPercent"], s["memoryBytes"], s["memoryLimitBytes"], s["memoryPercent"], s["netRxBytes"], s["netTxBytes"],
                         s["blockReadBytes"], s["blockWriteBytes"], s["pids"]] for s in stats]

            async def once() -> dict[str, Any]:
                return await self.service.stats(_host_of(command), refs or None)

            first = await once()
            if _flag(command, "json"):
                return _print_json(out, first)
            if not first["stats"]:
                out.info("No running containers.")
                return None
            watch = _flag(command, "watch", "w")
            out.table(rows(first["stats"]), columns, id="docker-stats" if watch else None)
            if not watch:
                return None
            if not out.interactive:
                return _fail(out, "--watch needs a streaming terminal")
            while True:
                await asyncio.sleep(2)
                out.table(rows((await once())["stats"]), columns, id="docker-stats")

        return await self._guarded(out, body)


# -- container actions, rm, exec ----------------------------------------------------------------------------------------

_PAST = {"start": "started", "stop": "stopped", "restart": "restarted", "kill": "killed", "pause": "paused", "unpause": "unpaused"}


class _ActionProcessor(_DockerProcessor):
    command = ""
    description = ""
    value_required = True
    required_permissions = [DOCKER_MANAGE]  # type: ignore[assignment]

    def __init__(self, service: DockerService, action: str) -> None:
        super().__init__(service)
        self.action = action
        self.command = action
        if action in ("stop", "restart", "kill"):
            self.destructive = True
        self.description = f"{action[0].upper()}{action[1:]}s one or more containers"
        self.examples = [CliCommandExample(f"docker {action} web db")]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            refs = get_positionals(command)
            if not refs:
                return _fail(out, f"name a container: docker {self.action} <container...>")
            code = 0
            for ref in refs:
                try:
                    result = await self.service.container_action(_host_of(command), ref, self.action, _caller())
                    out.success(f"{result['container']['name']}: {_PAST[self.action]}")
                except Exception as err:  # noqa: BLE001
                    code = 1
                    out.error(f"Error: {ref}: {err.message if isinstance(err, DockerError) else err}")
            return code

        return await self._guarded(out, body)


class _RmProcessor(_DockerProcessor):
    command = "rm"
    destructive = True
    description = "Removes one or more containers"
    value_required = True
    required_permissions = [DOCKER_ADMIN]  # type: ignore[assignment]
    parameters = [_HOST, _force("Remove a running container (kill it first)"),
                  CliCommandParameterDescriptor("volumes", "Remove the anonymous volumes of the containers too", False, "boolean", aliases=["v"]), _YES]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            refs = get_positionals(command)
            if not refs:
                return _fail(out, "name a container: docker rm <container...>")
            self.service.assert_writable()
            if not await _confirmed(command, out, f"Remove {'container' if len(refs) == 1 else 'containers'} {_names(refs)}?"):
                out.info("Not removed.")
                return None
            code = 0
            for ref in refs:
                try:
                    await self.service.remove_container(_host_of(command), ref, force=_flag(command, "force"), volumes=_flag(command, "volumes", "v"), caller=_caller())
                    out.success(f"{ref}: removed")
                except Exception as err:  # noqa: BLE001
                    code = 1
                    out.error(f"Error: {ref}: {err.message if isinstance(err, DockerError) else err}")
            return code

        return await self._guarded(out, body)


_INTERACTIVE_FLAGS = ["it", "ti", "interactive", "i", "tty", "t"]
#: Flags of ``docker exec`` that take a value.
_EXEC_VALUE_FLAGS = {"user", "u", "workdir", "w", "timeout", "host"}
_FLAG_WORD = re.compile(r"^--?([A-Za-z][\w-]*)(=.*)?$")


@dataclass
class _ExecInvocation:
    """What ``docker exec`` was typed with: its options (only those before the container), the container and the command words."""

    interactive: bool = False
    host: Optional[str] = None
    user: Optional[str] = None
    workdir: Optional[str] = None
    timeout: Optional[str] = None
    ref: Optional[str] = None
    words: list[str] = field(default_factory=list)


def _parse_exec(command: CliProcessCommand) -> _ExecInvocation:
    """``docker exec [options] <container> [command...]``, as in the docker CLI: the options (``-i``, ``-t``, ``-it``,
    ``--interactive``, ``--tty``, ``--user``/``-u``, ``--workdir``/``-w``, ``--timeout``, ``--host``, also as ``--name=value``)
    are recognised only BEFORE the container; everything after the container word is the command, taken verbatim from the raw
    command line and split like a shell line (quotes respected), including words that start with ``-``.  The request's own
    ``args`` are not used when the raw line is there: its parser takes ``-a`` or ``-c`` of the command for options of this
    command.  Without a raw line (MCP, other clients) the parsed positionals and args are used."""
    tokens = split_shell_words(command.raw_command or "")
    if "exec" not in tokens:
        return _exec_from_parsed_args(command)
    result = _ExecInvocation()
    start = tokens.index("exec")
    # a host given before ``exec`` (``docker --host prod exec web ls``) is the command's own option
    for k in range(start):
        m0 = re.match(r"^--host(?:=(.*))?\Z", tokens[k], re.DOTALL)
        if m0:
            result.host = m0.group(1) if m0.group(1) is not None else (tokens[k + 1] if k + 1 < len(tokens) else None)
    i = start + 1
    while i < len(tokens):
        m = _FLAG_WORD.match(tokens[i])
        if not m:
            break  # the container
        name = m.group(1)
        inline = m.group(2)[1:] if m.group(2) is not None else None
        if name in _INTERACTIVE_FLAGS and inline is None:
            result.interactive = True
        elif name in _EXEC_VALUE_FLAGS:
            if inline is None:
                i += 1
                if i >= len(tokens):
                    break
                value = tokens[i]
            else:
                value = inline
            if name in ("user", "u"):
                result.user = value
            elif name in ("workdir", "w"):
                result.workdir = value
            elif name == "timeout":
                result.timeout = value
            else:
                result.host = value
        else:
            break  # an unknown option is taken as the container, which then does not exist: the error says so
        i += 1
    result.ref = tokens[i] if i < len(tokens) else None
    result.words = tokens[i + 1:]
    return result


def _exec_from_parsed_args(command: CliProcessCommand) -> _ExecInvocation:
    args = command.args or {}

    def text(*keys: str) -> Optional[str]:
        return next((args[k] for k in keys if isinstance(args.get(k), str) and args[k] != ""), None)

    interactive = any(args.get(k) not in (None, False, "false") for k in _INTERACTIVE_FLAGS)
    positionals = get_positionals(command)
    timeout = args.get("timeout")
    return _ExecInvocation(
        interactive=interactive, host=_host_of(command), user=text("user", "u"), workdir=text("workdir", "w"),
        timeout=None if timeout is None or timeout is True else str(timeout),
        ref=positionals[0] if positionals else None, words=positionals[1:],
    )


class _ExecProcessor(_DockerProcessor):
    command = "exec"
    description = "Runs a command in a running container and prints its output"
    examples = [
        CliCommandExample("docker exec web nginx -t", "Run a command"),
        CliCommandExample("docker exec db ls -la /var/lib", "Everything after the container is the command, flags included"),
        CliCommandExample('docker exec -u root web sh -c "echo a; exit 3"', "Options go before the container"),
        CliCommandExample("docker exec -it web", "An interactive shell in the container"),
    ]
    documentation = (
        "docker exec [options] <container> [command...]. Options (-i, -t, -it, --interactive, --tty, --user/-u, --workdir/-w, "
        "--timeout, --host) go BEFORE the container; everything after the container is the command, flags included "
        '(docker exec web ls -la /, docker exec web sh -c "echo a; exit 3"). Without a command, or with -it, it opens an '
        "interactive session in a web terminal."
    )
    value_required = True
    required_permissions = [DOCKER_EXEC]  # type: ignore[assignment]
    parameters = [
        _HOST,
        CliCommandParameterDescriptor("user", "Run as this user", False, "string", aliases=["u"]),
        CliCommandParameterDescriptor("workdir", "Working directory", False, "string", aliases=["w"]),
        CliCommandParameterDescriptor("timeout", "Give up after this many seconds (1-300, default 30)", False, "number", default_value=30),
        CliCommandParameterDescriptor("interactive", "Open an interactive session in the terminal", False, "boolean", aliases=["i"]),
        CliCommandParameterDescriptor("tty", "Allocate a TTY (an interactive session always has one)", False, "boolean", aliases=["t"]),
        CliCommandParameterDescriptor("it", "Short for --interactive --tty", False, "boolean"),
    ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            inv = _parse_exec(command)
            interactive, ref, user = inv.interactive, inv.ref, inv.user
            # one quoted word is a command line, as in the non-interactive form
            words = split_shell_words(inv.words[0]) if len(inv.words) == 1 and re.search(r"\s", inv.words[0]) else inv.words
            if not ref:
                return _fail(out, "usage: docker exec [options] <container> [command...]")
            if interactive or not words:
                checked = await self.service.check_exec(inv.host, ref, _caller())
                params: dict[str, str] = {"host": checked["host"], "container": checked["container"]["name"]}
                if words:
                    params["cmd"] = " ".join(quote_shell_word(w) for w in words)
                if user:
                    params["user"] = user
                out.session(EXEC_SOCKET_PATH, params, title=checked["container"]["name"])
                return 0
            timeout: Optional[int] = None
            if inv.timeout is not None:
                try:
                    number = float(inv.timeout)
                except ValueError:
                    number = float("nan")
                if number != number or not number.is_integer() or number < 1 or number > 300:
                    return _fail(out, "Error: --timeout must be a whole number from 1 to 300")
                timeout = int(number)
            result = await self.service.exec(
                inv.host, ref, {"command": words, "user": user, "workdir": inv.workdir, "timeoutSeconds": timeout}, _caller(),
            )
            if result["stdout"]:
                out.text(re.sub(r"\n\Z", "", result["stdout"]))
            if result["stderr"]:
                out.text(re.sub(r"\n\Z", "", result["stderr"]), "warning")
            if result["truncated"]:
                out.warning("The output was cut at 1 MB.")
            return result["exitCode"]

        return await self._guarded(out, body)


# -- creating and editing containers (section 13) ---------------------------------------------------------------------------


_RUN_PARAMETERS = [
    _HOST,
    *[
        CliCommandParameterDescriptor(o["name"], f"Option --{o['name']} of docker run", False, "boolean" if o["kind"] == "bool" else "string", aliases=[o["short"]] if o["short"] else None)
        for o in RUN_OPTION_NAMES
        if o["name"] != "host"
    ],
]


def _write_result(service: DockerService, op: dict[str, Any], out: CliOutput, verb: str, ok: bool) -> None:
    """``Created <name> (<shortId>), <state>`` after a create, run or update."""
    container = (service.operation(op["id"], _caller())["operation"].get("result") or {}).get("container")
    if not container:
        return
    if ok:
        out.success(f"{verb} {container['name']} ({container['shortId']}), {container['state']}")
    else:
        out.info(f"The container {container['name']} ({container['shortId']}) exists, {container['state']}.")


class _CreateProcessor(_DockerProcessor):
    """Output v2: a progress block ``Creating <name or image>`` whose label shows the step (and the pull's bytes), then a success
    line ``Created <name> (<shortId>), <state>``; a failure ends with ``Error: <message>`` (exit 1), and when the container exists
    (a failed start leaves it, as ``docker run`` does) an info line says so.  Options go before the image; everything after the
    image is the command, taken from the raw line."""

    value_required = True
    required_permissions = [DOCKER_ADMIN]  # type: ignore[assignment]
    parameters = _RUN_PARAMETERS
    start_after = True

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            self.service.assert_writable()
            after = words_after_verb(split_shell_words(command.raw_command or ""), self.command)
            parsed = parse_options(after["words"], "run")
            if not parsed.positionals:
                return _fail(out, f"name an image: docker {self.command} [options] <image> [command...]")
            image, rest = parsed.positionals[0], parsed.positionals[1:]
            spec = {**parsed.spec, "image": image, **({"command": rest} if rest else {})}
            label = spec.get("name") or image
            body_: dict[str, Any] = {"spec": spec, "start": self.start_after}
            if parsed.pull:
                body_["pull"] = parsed.pull
            op = await self.service.create_container(parsed.host or after["host"] or _host_of(command), body_, _caller())
            code = await _follow_operation(self.service, op, out, f"Creating {label}", f"Created {label}", f"Could not create {label}")
            _write_result(self.service, op, out, "Created", code == 0)
            return code

        return await self._guarded(out, body)


class _RunProcessor(_CreateProcessor):
    command = "run"
    description = "Creates and starts a container from an image"
    documentation = (
        "docker run [options] <image> [command...]. Options (as the docker CLI spells them: --name, -p, -e, -v, --network, --restart, -m, --cpus, ...) go BEFORE the image; everything after it is the command. "
        "The container always runs detached: use docker exec -it to get a terminal in it. Needs docker:admin; bind mounts and privileged settings are checked against the bindMounts and allowPrivileged settings."
    )
    examples = [
        CliCommandExample("docker run --name web -p 8080:80 nginx:1.27", "Start nginx on port 8080"),
        CliCommandExample("docker run --name db -e POSTGRES_PASSWORD=secret -v pgdata:/var/lib/postgresql/data --restart unless-stopped postgres:17"),
        CliCommandExample("docker run --rm alpine:3.20 echo hello", "Everything after the image is the command"),
    ]
    start_after = True


class _CreateContainerProcessor(_CreateProcessor):
    command = "create"
    description = "Creates a container from an image without starting it"
    documentation = "docker create [options] <image> [command...]: the same options as docker run; the container is created and left stopped."
    examples = [CliCommandExample("docker create --name web -p 8080:80 nginx:1.27")]
    start_after = False


class _UpdateProcessor(_DockerProcessor):
    command = "update"
    description = "Changes the restart policy and resource limits of a container in place"
    documentation = (
        "docker update [--restart <policy>[:<n>]] [--memory <size>] [--memory-reservation <size>] [--memory-swap <size>] [--cpus <n>] [--cpu-shares <n>] "
        "[--cpuset-cpus <list>] [--pids-limit <n>] <container>. An in-place change only; nothing is recreated."
    )
    value_required = True
    required_permissions = [DOCKER_ADMIN]  # type: ignore[assignment]
    parameters = [
        _HOST,
        *[
            CliCommandParameterDescriptor(n, f"Option --{n} of docker update", False, "string", aliases=["m"] if n == "memory" else None)
            for n in ("restart", "memory", "memory-reservation", "memory-swap", "cpus", "cpu-shares", "cpuset-cpus", "pids-limit")
        ],
    ]
    examples = [CliCommandExample("docker update --memory 512m --cpus 1.5 web"), CliCommandExample("docker update --restart on-failure:3 worker")]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Output v2: a progress block ``Updating <name>``, then a success line ``Updated <name> (<shortId>), <state>``; errors as
        the other commands."""

        async def body() -> Optional[int]:
            self.service.assert_writable()
            after = words_after_verb(split_shell_words(command.raw_command or ""), "update")
            parsed = parse_options(after["words"], "update")
            if not parsed.positionals:
                return _fail(out, "name a container: docker update [options] <container>")
            if len(parsed.positionals) > 1:
                return _fail(out, "docker update takes one container")
            if parsed.options == 0:
                return _fail(out, "nothing to update: give at least one option (--restart, --memory, --cpus, ...)")
            ref = parsed.positionals[0]
            host_name = parsed.host or after["host"] or _host_of(command)
            current = (await self.service.container_spec(host_name, ref))["spec"]
            patched = {**current, **parsed.spec}
            if parsed.spec.get("restartPolicy") is not None and parsed.spec.get("maxRetries") is None:
                patched.pop("maxRetries", None)
            op = await self.service.update_container(host_name, ref, {"spec": patched}, _caller(), in_place_only=True)
            code = await _follow_operation(self.service, op, out, f"Updating {ref}", f"Updated {ref}", f"Could not update {ref}")
            _write_result(self.service, op, out, "Updated", code == 0)
            return code

        return await self._guarded(out, body)


# -- images -------------------------------------------------------------------------------------------------------------


class _ImagesPruneProcessor(_DockerProcessor):
    command = "prune"
    destructive = True
    description = "Removes dangling images (--all: every unused image)"
    required_permissions = [DOCKER_ADMIN]  # type: ignore[assignment]
    parameters = [_HOST, CliCommandParameterDescriptor("all", "Every unused image, not only dangling ones", False, "boolean", aliases=["a"]), _YES]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            everything = _flag(command, "all", "a")
            self.service.assert_writable()
            if not await _confirmed(command, out, "Remove every unused image?" if everything else "Remove dangling images?"):
                out.info("Nothing removed.")
                return None
            r = await self.service.prune_images(_host_of(command), all=everything, caller=_caller())
            out.success(f"Removed {len(r['removed'])} item(s), reclaimed {format_bytes(r['reclaimedBytes'])}")
            return None

        return await self._guarded(out, body)


class _ImagesProcessor(_DockerProcessor):
    command = "images"
    description = "Lists images (images prune removes unused ones)"
    parameters = [_HOST, _JSON]

    def __init__(self, service: DockerService) -> None:
        super().__init__(service)
        self.processors = [_ImagesPruneProcessor(service)]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            result = await self.service.images(_host_of(command))
            if _flag(command, "json"):
                return _print_json(out, result)
            if not result["images"]:
                out.info("No images.")
                return None
            out.table(
                [[_names(i["tags"]) if i["tags"] else "<none>", i["shortId"], i["sizeBytes"], i["createdAt"], i["containers"]] for i in result["images"]],
                [col.text("Image"), col.code("ID"), col.bytes("Size"), col.datetime("Created"), col.number("Used by")],
            )
            return None

        return await self._guarded(out, body)


class _PullProcessor(_DockerProcessor):
    command = "pull"
    description = "Pulls an image"
    examples = [CliCommandExample("docker pull busybox:musl")]
    value_required = True
    required_permissions = [DOCKER_MANAGE]  # type: ignore[assignment]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            refs = get_positionals(command)
            if not refs:
                return _fail(out, "name an image: docker pull <image>")
            op = await self.service.pull(_host_of(command), refs[0], _caller())
            ref = re.sub(r"^Pull ", "", op["title"])
            return await _follow_operation(self.service, op, out, f"Pulling {ref}", f"Pulled {ref}", f"Could not pull {ref}")

        return await self._guarded(out, body)


class _RmiProcessor(_DockerProcessor):
    command = "rmi"
    destructive = True
    description = "Removes one or more images"
    value_required = True
    required_permissions = [DOCKER_ADMIN]  # type: ignore[assignment]
    parameters = [_HOST, _force("Remove an image that containers use"), _YES]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            refs = get_positionals(command)
            if not refs:
                return _fail(out, "name an image: docker rmi <image...>")
            self.service.assert_writable()
            if not await _confirmed(command, out, f"Remove {'image' if len(refs) == 1 else 'images'} {_names(refs)}?"):
                out.info("Not removed.")
                return None
            code = 0
            for ref in refs:
                try:
                    await self.service.remove_image(_host_of(command), ref, force=_flag(command, "force"), caller=_caller())
                    out.success(f"{ref}: removed")
                except Exception as err:  # noqa: BLE001
                    code = 1
                    out.error(f"Error: {ref}: {err.message if isinstance(err, DockerError) else err}")
            return code

        return await self._guarded(out, body)


# -- stacks -------------------------------------------------------------------------------------------------------------


class _StacksShowProcessor(_DockerProcessor):
    command = "show"
    read_only = True
    description = "Shows the containers of a stack and its compose file"
    value_required = True
    parameters = [_HOST, _JSON]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            refs = get_positionals(command)
            if not refs:
                return _fail(out, "name a stack: docker stacks show <name>")
            result = await self.service.stack(_host_of(command), refs[0])
            if _flag(command, "json"):
                return _print_json(out, result)
            out.heading(f"Stack {result['stack']['name']} ({result['stack']['state']})", icon="server")
            _write_containers(out, result["containers"], False)
            if result["composeFile"]:
                out.code(result["composeFile"]["content"], language="yaml", title=result["composeFile"]["path"])
            return None

        return await self._guarded(out, body)


class _StackActionProcessor(_DockerProcessor):
    command = ""
    description = ""
    value_required = True
    required_permissions = [DOCKER_MANAGE]  # type: ignore[assignment]

    def __init__(self, service: DockerService, action: str, aliases: Optional[list[str]] = None) -> None:
        super().__init__(service)
        self.action = action
        self.command = action
        self.aliases = list(aliases) if aliases else None
        if action in ("stop", "restart"):
            self.destructive = True
        self.description = f"{action[0].upper()}{action[1:]}s the containers of a stack"

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            refs = get_positionals(command)
            if not refs:
                return _fail(out, f"name a stack: docker stacks {self.action} <name>")
            result = await self.service.stack_action(_host_of(command), refs[0], self.action, _caller())
            for r in result["results"]:
                if r["ok"]:
                    out.success(f"{r['container']}: {_PAST[self.action]}")
                else:
                    out.error(f"Error: {r['container']}: {r.get('error')}")
            return 0 if result["ok"] else 1

        return await self._guarded(out, body)


class _StackPullProcessor(_DockerProcessor):
    command = "pull"
    description = "Pulls the images of a stack"
    value_required = True
    required_permissions = [DOCKER_MANAGE]  # type: ignore[assignment]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            refs = get_positionals(command)
            if not refs:
                return _fail(out, "name a stack: docker stacks pull <name>")
            name = refs[0]
            op = await self.service.stack_pull(_host_of(command), name, _caller())
            return await _follow_operation(
                self.service, op, out, f"Pulling the images of {name}", f"Pulled the images of {name}", f"Could not pull the images of {name}",
            )

        return await self._guarded(out, body)


class _StackDownProcessor(_DockerProcessor):
    command = "down"
    destructive = True
    description = "Stops and removes the containers and networks of a stack (volumes stay unless --volumes)"
    value_required = True
    required_permissions = [DOCKER_ADMIN]  # type: ignore[assignment]
    parameters = [_HOST, CliCommandParameterDescriptor("volumes", "Remove the stack's volumes too (a stack with a compose file)", False, "boolean", aliases=["v"]), _YES]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            refs = get_positionals(command)
            if not refs:
                return _fail(out, "name a stack: docker stacks down <name>")
            name = refs[0]
            self.service.assert_writable()
            shown = await self.service.stack(_host_of(command), name)
            volumes = _flag(command, "volumes", "v")
            if volumes and not shown["stack"].get("composeFile"):
                return _fail(out, "volumes needs a compose file")
            question = f"Remove the containers, networks and volumes of stack {name}?" if volumes else f"Remove the containers and networks of stack {name}?"
            if not await _confirmed(command, out, question):
                out.info("Not removed.")
                return None
            r = await self.service.stack_down(_host_of(command), name, _caller(), True if volumes else None)
            if r["removedContainers"]:
                out.success(f"Removed containers: {_names(r['removedContainers'])}")
            if r["removedNetworks"]:
                out.success(f"Removed networks: {_names(r['removedNetworks'])}")
            for e in r["errors"]:
                out.error(f"Error: {e}")
            return 0 if r["ok"] else 1

        return await self._guarded(out, body)


class _StackUpProcessor(_DockerProcessor):
    command = "up"
    description = "Deploys a stack from its compose file (docker compose up -d)"
    value_required = True
    required_permissions = [DOCKER_ADMIN]  # type: ignore[assignment]
    parameters = [
        _HOST,
        CliCommandParameterDescriptor("file", "A compose file under composeRoots, for a stack that has none by the rule", False, "string"),
        CliCommandParameterDescriptor("pull", "Pull the images first (--pull always)", False, "boolean"),
    ]
    examples = [CliCommandExample("docker stacks up shop --pull")]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            refs = get_positionals(command)
            if not refs:
                return _fail(out, "name a stack: docker stacks up <name>")
            name = refs[0]
            file = (command.args or {}).get("file")
            body_: dict[str, Any] = {}
            if isinstance(file, str) and file:
                body_["file"] = file
            if _flag(command, "pull"):
                body_["pull"] = True
            op = await self.service.up_stack(_host_of(command), name, body_, _caller())
            code = await _follow_operation(self.service, op, out, f"Deploying stack {name}", f"Deployed stack {name}", f"Could not deploy stack {name}")
            log = self.service.operation(op["id"], _caller())["operation"]["log"]
            if code != 0 and log:
                out.code("\n".join(log), title="Compose output")
            return code

        return await self._guarded(out, body)


class _StackRmProcessor(_DockerProcessor):
    command = "rm"
    destructive = True
    description = "Deletes the compose file of a stack that is down"
    value_required = True
    required_permissions = [DOCKER_ADMIN]  # type: ignore[assignment]
    parameters = [_HOST, _YES]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            refs = get_positionals(command)
            if not refs:
                return _fail(out, "name a stack: docker stacks rm <name>")
            name = refs[0]
            self.service.assert_writable()
            if not await _confirmed(command, out, f"Delete the compose file of stack {name}?"):
                out.info("Not removed.")
                return None
            await self.service.delete_stack_compose(_host_of(command), name, _caller())
            out.success(f"Deleted the compose file of stack {name}")
            return None

        return await self._guarded(out, body)


class _StacksProcessor(_DockerProcessor):
    command = "stacks"
    description = "Lists the compose stacks (the containers with a compose project label)"
    aliases = ["stack", "compose"]
    parameters = [_HOST, _JSON]

    def __init__(self, service: DockerService) -> None:
        super().__init__(service)
        self.processors = [
            _StacksShowProcessor(service), _StackUpProcessor(service), _StackActionProcessor(service, "start"), _StackActionProcessor(service, "stop"),
            _StackActionProcessor(service, "restart"), _StackPullProcessor(service), _StackDownProcessor(service), _StackRmProcessor(service),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            result = await self.service.stacks(_host_of(command))
            if _flag(command, "json"):
                return _print_json(out, result)
            if not result["stacks"]:
                out.info("No stacks.")
                return None
            out.table(
                [[s["name"], s["state"], s["containers"], _names(s["services"])] for s in result["stacks"]],
                [col.text("Name"), col.status("State", STACK_STATE_TONES), col.number("Containers"), col.text("Services")],
                row_command=[f"docker stacks show {s['name']}" for s in result["stacks"]],
            )
            return None

        return await self._guarded(out, body)


# -- volumes and networks -----------------------------------------------------------------------------------------------


class _VolumesInspectProcessor(_DockerProcessor):
    command = "inspect"
    read_only = True
    description = "Shows a volume"
    value_required = True
    parameters = [_HOST, _JSON]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            refs = get_positionals(command)
            if not refs:
                return _fail(out, "name a volume: docker volumes inspect <name>")
            result = await self.service.volume(_host_of(command), refs[0])
            if _flag(command, "json"):
                return _print_json(out, result)
            v = result["volume"]
            out.key_value([
                {"key": "Name", "value": v["name"]},
                {"key": "Driver", "value": v["driver"]},
                {"key": "Mountpoint", "value": v["mountpoint"]},
                {"key": "Created", "value": v["createdAt"], "type": "datetime"},
                {"key": "Stack", "value": v["stack"] or ""},
                {"key": "In use", "value": v["inUse"], "type": "bool"},
                {"key": "Labels", "value": [f"{k}={x}" for k, x in v["labels"].items()], "type": "tags"},
            ])
            if result["containers"]:
                out.table([[c["name"], c["id"][:12]] for c in result["containers"]], [col.text("Container"), col.text("ID")])
            return None

        return await self._guarded(out, body)


class _VolumesCreateProcessor(_DockerProcessor):
    command = "create"
    description = "Creates a volume"
    value_required = True
    required_permissions = [DOCKER_ADMIN]  # type: ignore[assignment]
    parameters = [_HOST, CliCommandParameterDescriptor("driver", "The volume driver (default local)", False, "string", aliases=["d"])]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            refs = get_positionals(command)
            if not refs:
                return _fail(out, "name a volume: docker volumes create <name>")
            r = await self.service.create_volume(_host_of(command), {"name": refs[0], "driver": _str_arg(command, "driver", "d")}, _caller())
            out.success(f"Created volume {r['volume']['name']}")
            return None

        return await self._guarded(out, body)


class _VolumesRmProcessor(_DockerProcessor):
    command = "rm"
    destructive = True
    description = "Removes one or more volumes"
    value_required = True
    required_permissions = [DOCKER_ADMIN]  # type: ignore[assignment]
    parameters = [_HOST, _force("Force the removal"), _YES]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            refs = get_positionals(command)
            if not refs:
                return _fail(out, "name a volume: docker volumes rm <name...>")
            self.service.assert_writable()
            if not await _confirmed(command, out, f"Remove {'volume' if len(refs) == 1 else 'volumes'} {_names(refs)}?"):
                out.info("Not removed.")
                return None
            code = 0
            for ref in refs:
                try:
                    await self.service.remove_volume(_host_of(command), ref, force=_flag(command, "force"), caller=_caller())
                    out.success(f"{ref}: removed")
                except Exception as err:  # noqa: BLE001
                    code = 1
                    out.error(f"Error: {ref}: {err.message if isinstance(err, DockerError) else err}")
            return code

        return await self._guarded(out, body)


class _VolumesPruneProcessor(_DockerProcessor):
    command = "prune"
    destructive = True
    description = "Removes the unused volumes"
    required_permissions = [DOCKER_ADMIN]  # type: ignore[assignment]
    parameters = [_HOST, _YES]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            self.service.assert_writable()
            if not await _confirmed(command, out, "Remove every unused volume?"):
                out.info("Nothing removed.")
                return None
            r = await self.service.prune_volumes(_host_of(command), _caller())
            out.success(f"Removed {len(r['removed'])} volume(s), reclaimed {format_bytes(r['reclaimedBytes'])}")
            return None

        return await self._guarded(out, body)


class _VolumesProcessor(_DockerProcessor):
    command = "volumes"
    description = "Lists volumes"
    aliases = ["volume"]
    parameters = [_HOST, _JSON]

    def __init__(self, service: DockerService) -> None:
        super().__init__(service)
        self.processors = [_VolumesInspectProcessor(service), _VolumesCreateProcessor(service), _VolumesRmProcessor(service), _VolumesPruneProcessor(service)]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            result = await self.service.volumes(_host_of(command))
            if _flag(command, "json"):
                return _print_json(out, result)
            if not result["volumes"]:
                out.info("No volumes.")
                return None
            out.table(
                [[v["name"], v["driver"], v["stack"] or "", v["inUse"], v["createdAt"]] for v in result["volumes"]],
                [col.text("Name"), col.text("Driver"), col.text("Stack"), col.bool("In use"), col.datetime("Created")],
                row_command=[f"docker volumes inspect {v['name']}" for v in result["volumes"]],
            )
            return None

        return await self._guarded(out, body)


class _NetworksInspectProcessor(_DockerProcessor):
    command = "inspect"
    read_only = True
    description = "Shows a network and the containers attached to it"
    value_required = True
    parameters = [_HOST, _JSON]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            refs = get_positionals(command)
            if not refs:
                return _fail(out, "name a network: docker networks inspect <name>")
            result = await self.service.network(_host_of(command), refs[0])
            if _flag(command, "json"):
                return _print_json(out, result)
            n = result["network"]
            out.key_value([
                {"key": "Name", "value": n["name"]},
                {"key": "ID", "value": n["shortId"]},
                {"key": "Driver", "value": n["driver"]},
                {"key": "Scope", "value": n["scope"]},
                {"key": "Internal", "value": n["internal"], "type": "bool"},
                {"key": "Created", "value": n["createdAt"], "type": "datetime"},
                {"key": "Subnets", "value": n["subnets"], "type": "tags"},
                {"key": "Stack", "value": n["stack"] or ""},
                {"key": "Built-in", "value": n["builtin"], "type": "bool"},
            ])
            if result["containers"]:
                out.table([[c["name"], c["ip"]] for c in result["containers"]], [col.text("Container"), col.text("IP")])
            return None

        return await self._guarded(out, body)


class _NetworksCreateProcessor(_DockerProcessor):
    command = "create"
    description = "Creates a network"
    value_required = True
    required_permissions = [DOCKER_ADMIN]  # type: ignore[assignment]
    parameters = [
        _HOST,
        CliCommandParameterDescriptor("driver", "The network driver (default bridge)", False, "string", aliases=["d"]),
        CliCommandParameterDescriptor("internal", "No access to the outside", False, "boolean"),
        CliCommandParameterDescriptor("subnet", "The subnet as a CIDR, e.g. 10.20.0.0/24", False, "string"),
    ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            refs = get_positionals(command)
            if not refs:
                return _fail(out, "name a network: docker networks create <name>")
            subnet = command.args.get("subnet") if isinstance(command.args.get("subnet"), str) else None
            r = await self.service.create_network(
                _host_of(command), {"name": refs[0], "driver": _str_arg(command, "driver", "d"), "internal": True if _flag(command, "internal") else None, "subnet": subnet},
                _caller(),
            )
            out.success(f"Created network {r['network']['name']}")
            return None

        return await self._guarded(out, body)


def _list_arg(command: CliProcessCommand, name: str) -> list[str]:
    """The values of a flag given once or several times (``--alias a --alias b``)."""
    v = (command.args or {}).get(name)
    return [x for x in (v if isinstance(v, list) else [v]) if isinstance(x, str) and x != ""]


class _NetworksConnectProcessor(_DockerProcessor):
    command = "connect"
    description = "Connects a container to a network"
    value_required = True
    required_permissions = [DOCKER_ADMIN]  # type: ignore[assignment]
    parameters = [_HOST, CliCommandParameterDescriptor("alias", "A name the container answers to on the network (repeat the flag for more)", False, "string")]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            positionals = get_positionals(command)
            if len(positionals) < 2:
                return _fail(out, "name a network and a container: docker networks connect <network> <container>")
            network, container = positionals[0], positionals[1]
            aliases = _list_arg(command, "alias")
            await self.service.change_network(_host_of(command), network, "connect", {"container": container, **({"aliases": aliases} if aliases else {})}, _caller())
            out.success(f"Connected {container} to {network}")
            return None

        return await self._guarded(out, body)


class _NetworksDisconnectProcessor(_DockerProcessor):
    command = "disconnect"
    description = "Disconnects a container from a network"
    value_required = True
    required_permissions = [DOCKER_ADMIN]  # type: ignore[assignment]
    parameters = [_HOST, _force("Force the disconnect")]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            positionals = get_positionals(command)
            if len(positionals) < 2:
                return _fail(out, "name a network and a container: docker networks disconnect <network> <container>")
            network, container = positionals[0], positionals[1]
            await self.service.change_network(_host_of(command), network, "disconnect", {"container": container, **({"force": True} if _flag(command, "force") else {})}, _caller())
            out.success(f"Disconnected {container} from {network}")
            return None

        return await self._guarded(out, body)


class _NetworksRmProcessor(_DockerProcessor):
    command = "rm"
    destructive = True
    description = "Removes one or more networks"
    value_required = True
    required_permissions = [DOCKER_ADMIN]  # type: ignore[assignment]
    parameters = [_HOST, _YES]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            refs = get_positionals(command)
            if not refs:
                return _fail(out, "name a network: docker networks rm <name...>")
            self.service.assert_writable()
            if not await _confirmed(command, out, f"Remove {'network' if len(refs) == 1 else 'networks'} {_names(refs)}?"):
                out.info("Not removed.")
                return None
            code = 0
            for ref in refs:
                try:
                    await self.service.remove_network(_host_of(command), ref, _caller())
                    out.success(f"{ref}: removed")
                except Exception as err:  # noqa: BLE001
                    code = 1
                    out.error(f"Error: {ref}: {err.message if isinstance(err, DockerError) else err}")
            return code

        return await self._guarded(out, body)


class _NetworksPruneProcessor(_DockerProcessor):
    command = "prune"
    destructive = True
    description = "Removes the unused networks"
    required_permissions = [DOCKER_ADMIN]  # type: ignore[assignment]
    parameters = [_HOST, _YES]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            self.service.assert_writable()
            if not await _confirmed(command, out, "Remove every unused network?"):
                out.info("Nothing removed.")
                return None
            r = await self.service.prune_networks(_host_of(command), _caller())
            out.success(f"Removed {len(r['removed'])} network(s)")
            return None

        return await self._guarded(out, body)


class _NetworksProcessor(_DockerProcessor):
    command = "networks"
    description = "Lists networks"
    aliases = ["network"]
    parameters = [_HOST, _JSON]

    def __init__(self, service: DockerService) -> None:
        super().__init__(service)
        self.processors = [
            _NetworksInspectProcessor(service), _NetworksCreateProcessor(service), _NetworksConnectProcessor(service), _NetworksDisconnectProcessor(service),
            _NetworksRmProcessor(service), _NetworksPruneProcessor(service),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            result = await self.service.networks(_host_of(command))
            if _flag(command, "json"):
                return _print_json(out, result)
            out.table(
                [[n["name"], n["driver"], n["scope"], n["subnets"], n["containers"], n["stack"] or ""] for n in result["networks"]],
                [col.text("Name"), col.text("Driver"), col.text("Scope"), col.tags("Subnets"), col.number("Containers"), col.text("Stack")],
                row_command=[f"docker networks inspect {n['name']}" for n in result["networks"]],
            )
            return None

        return await self._guarded(out, body)


# -- registries ---------------------------------------------------------------------------------------------------------


class _RegistriesProcessor(_DockerProcessor):
    command = "registries"
    read_only = True
    description = "Lists the registry logins"
    aliases = ["registry"]
    required_permissions = [DOCKER_ADMIN]  # type: ignore[assignment]
    parameters = [_JSON]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            result = self.service.registries()
            if _flag(command, "json"):
                return _print_json(out, result)
            if not result["registries"]:
                out.info("No registries.")
                return None
            out.table(
                [[r["server"], r["username"], r["addedBy"], r["updatedAt"]] for r in result["registries"]],
                [col.text("Server"), col.text("Username"), col.text("Added by", "addedBy"), col.datetime("Updated")],
            )
            return None

        return await self._guarded(out, body)


class _LoginProcessor(_DockerProcessor):
    command = "login"
    description = "Saves the login to a private registry (the password is asked)"
    value_required = True
    required_permissions = [DOCKER_ADMIN]  # type: ignore[assignment]
    parameters = [_HOST, CliCommandParameterDescriptor("username", "The user name (asked when missing)", False, "string")]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Asks the user name (when ``--username`` is missing) and the password (a password prompt), checks the login with the engine of
        the host and adds or updates the entry.  There is no flag that takes a password."""
        async def body() -> Optional[int]:
            positionals = get_positionals(command)
            if not positionals:
                return _fail(out, "name a registry: docker login <server>")
            if (command.args or {}).get("password") is not None:
                return _fail(out, "docker login has no --password flag: it asks for the password")
            server = normalize_registry_server(positionals[0])
            self.service.assert_writable()
            if not out.interactive:
                return _fail(out, "docker login needs an interactive terminal")
            given = (command.args or {}).get("username")
            username = given if isinstance(given, str) and given else await out.input("Username")
            if not username:
                return _fail(out, "a username is required")
            password = await out.password("Password")
            if not password:
                return _fail(out, "a password is required")
            if self.service.registry(server):
                await self.service.update_registry(_host_of(command), server, {"username": username, "password": password}, _caller())
            else:
                await self.service.add_registry(_host_of(command), {"server": server, "username": username, "password": password}, _caller())
            out.success(f"Logged in to {server} as {username}")
            return None

        return await self._guarded(out, body)


class _LogoutProcessor(_DockerProcessor):
    command = "logout"
    destructive = True
    description = "Removes the login to a registry"
    value_required = True
    required_permissions = [DOCKER_ADMIN]  # type: ignore[assignment]
    parameters = [_YES]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            positionals = get_positionals(command)
            if not positionals:
                return _fail(out, "name a registry: docker logout <server>")
            self.service.assert_writable()
            found = self.service.registry(positionals[0])
            if not found:
                raise DockerError(404, f"no such registry: {positionals[0]}")
            if not await _confirmed(command, out, f"Remove the login to {found['server']}?"):
                out.info("Not removed.")
                return None
            await self.service.remove_registry(found["server"], _caller())
            out.success(f"Removed the login to {found['server']}")
            return None

        return await self._guarded(out, body)


# -- system -------------------------------------------------------------------------------------------------------------


class _SystemInfoProcessor(_DockerProcessor):
    command = "info"
    description = "Shows the Docker engine"
    parameters = [_HOST, _JSON]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            i = await self.service.info(_host_of(command))
            if _flag(command, "json"):
                return _print_json(out, i)
            out.key_value([
                {"key": "Host", "value": i["host"]},
                {"key": "Engine", "value": i["version"]},
                {"key": "API version", "value": i["apiVersion"]},
                {"key": "OS", "value": i["os"]},
                {"key": "Kernel", "value": i["kernel"]},
                {"key": "Architecture", "value": i["arch"]},
                {"key": "CPUs", "value": i["cpus"], "type": "number"},
                {"key": "Memory", "value": i["memoryBytes"], "type": "bytes"},
                {"key": "Name", "value": i["name"]},
                {"key": "Storage driver", "value": i["storageDriver"]},
                {"key": "Root directory", "value": i["rootDir"]},
                {"key": "Containers", "value": f"{i['containers']['running']} running, {i['containers']['paused']} paused, {i['containers']['stopped']} stopped"},
                {"key": "Images", "value": i["images"], "type": "number"},
            ])
            return None

        return await self._guarded(out, body)


class _SystemDfProcessor(_DockerProcessor):
    command = "df"
    description = "Shows the disk usage of Docker and what can be reclaimed"
    parameters = [_HOST, _JSON]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            d = await self.service.df(_host_of(command))
            if _flag(command, "json"):
                return _print_json(out, d)
            kinds = [("Images", d["images"]), ("Containers", d["containers"]), ("Volumes", d["volumes"]), ("Build cache", d["buildCache"])]
            out.table(
                [[name, u["count"], u["sizeBytes"], u["reclaimableBytes"]] for name, u in kinds],
                [col.text("Type"), col.number("Count"), col.bytes("Size"), col.bytes("Reclaimable")],
            )
            return None

        return await self._guarded(out, body)


class _SystemEventsProcessor(_DockerProcessor):
    command = "events"
    description = "Shows the recent Docker events (--follow keeps streaming)"
    parameters = [
        _HOST,
        CliCommandParameterDescriptor("since", "How far back: 30s, 10m, 1h, 1d (default 1h, at most 1d)", False, "string", default_value="1h"),
        CliCommandParameterDescriptor("follow", "Keep streaming new events until stopped", False, "boolean", aliases=["f"]),
        _JSON,
    ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            parsed = {"seconds": 3600} if (command.args or {}).get("since") is None else _since_of(command, self.service.clock)
            if isinstance(parsed, str):
                return _fail(out, parsed)
            seconds = parsed.get("seconds") or 3600
            columns = [col.datetime("Time"), col.text("Type"), col.text("Action"), col.text("Name")]

            def rows(events: list[dict[str, Any]]) -> list[list[Any]]:
                return [[e["time"], e["type"], e["action"], e["name"] or e["id"][:12]] for e in events]

            result = await self.service.events(_host_of(command), since=seconds, limit=200)
            if _flag(command, "json"):
                return _print_json(out, result)
            if not result["events"]:
                out.info("No events.")
            else:
                out.table(rows(result["events"]), columns)
            if not _flag(command, "follow", "f"):
                return None
            if not out.interactive:
                return _fail(out, "--follow needs a streaming terminal")
            await self.service.follow_events(_host_of(command), 1, lambda events: out.table(rows(events), columns))
            return None

        return await self._guarded(out, body)


class _SystemProcessor(_DockerProcessor):
    command = "system"
    read_only = True
    description = "The Docker engine: info, disk usage, events"

    def __init__(self, service: DockerService) -> None:
        super().__init__(service)
        self.processors = [_SystemInfoProcessor(service), _SystemDfProcessor(service), _SystemEventsProcessor(service)]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        _write_sub_commands(out, "docker system", self.description, self.processors)
        return 0


# -- the root -----------------------------------------------------------------------------------------------------------


class DockerRootProcessor(_DockerProcessor):
    command = "docker"
    description = "Docker containers, images, stacks, volumes and networks"
    module = "docker"
    icon = "🐳"
    required_permissions = [DOCKER_READ]  # type: ignore[assignment]
    documentation = (
        "Manages the Docker hosts of the server through the Docker Engine API. Every command takes --host <name> (default local) and, "
        "where it prints data, --json. Containers can be hidden or protected and the plugin can be read-only (settings of the docker plugin)."
    )

    def __init__(self, service: DockerService) -> None:
        super().__init__(service)
        self.processors = [
            _HostsProcessor(service), _PsProcessor(service), _InspectProcessor(service), _LogsProcessor(service), _StatsProcessor(service),
            *[_ActionProcessor(service, a) for a in CONTAINER_ACTIONS],
            _RmProcessor(service), _ExecProcessor(service), _RunProcessor(service), _CreateContainerProcessor(service), _UpdateProcessor(service),
            _ImagesProcessor(service), _PullProcessor(service), _RmiProcessor(service),
            _StacksProcessor(service), _VolumesProcessor(service), _NetworksProcessor(service),
            _RegistriesProcessor(service), _LoginProcessor(service), _LogoutProcessor(service), _SystemProcessor(service),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        async def body() -> Optional[int]:
            out.heading("Docker", icon="server")
            result = await self.service.hosts()
            hosts, read_only = result["hosts"], result["readOnly"]
            if not hosts:
                out.warning("No Docker host is configured: set endpoint in the docker settings.")
            else:
                _write_hosts(out, hosts)
                local = next((h for h in hosts if h["default"]), None)
                if local and local["reachable"]:
                    info = await self.service.info(local["name"])
                    out.key_value([
                        {"key": "Engine", "value": info["version"]},
                        {"key": "Containers", "value": f"{info['containers']['running']} running of {info['containers']['total']}"},
                        {"key": "Images", "value": info["images"], "type": "number"},
                        {"key": "Mode", "value": "read only" if read_only else "read-write"},
                    ])
            _write_sub_commands(out, "docker", "Commands", self.processors)
            return None

        return await self._guarded(out, body)


class DockerModule(CliModule):
    """The ``docker`` commands as a module."""

    name = "docker"
    version = "1.0.0"
    description = "Docker containers, images, stacks, volumes and networks"
    icon = "🐳"

    def __init__(self, service: DockerService) -> None:
        self._processors: list[ICliCommandProcessor] = [DockerRootProcessor(service)]

    @property
    def processors(self) -> Sequence[ICliCommandProcessor]:  # type: ignore[override]
        return self._processors
