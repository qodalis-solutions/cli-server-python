"""MCP tools of the Docker plugin (``docker_*``), registered on the server's MCP tool registry when the plugin is mounted:
``docker_list_containers``, ``docker_inspect_container``, ``docker_logs``, ``docker_stats``, ``docker_list_images``,
``docker_list_stacks``, ``docker_system_info`` (``docker:read``), ``docker_start``, ``docker_stop``, ``docker_restart``
(``docker:manage``) and ``docker_exec`` (``docker:exec``).  No remove or prune tools.  Imported lazily (needs ``qodalis_server``)."""

from __future__ import annotations

import json
from typing import Any, Awaitable, Callable, Optional

from qodalis_server.mcp import McpCallContext, McpTool, McpToolResult, object_schema

from .controller import DOCKER_EXEC, DOCKER_MANAGE, DOCKER_READ, caller_from_auth
from .service import DockerService

READ_ONLY = {"readOnlyHint": True}
DESTRUCTIVE = {"destructiveHint": True}
_HOST = {"host": {"type": "string", "description": "The Docker host (default: local)"}}
_CONTAINER = {"container": {"type": "string", "description": "A container name, id or id prefix"}}

Handler = Callable[[dict[str, Any], McpCallContext], Awaitable[McpToolResult]]


def _json(value: dict[str, Any], text: Optional[str] = None) -> McpToolResult:
    return McpToolResult(text=text if text is not None else json.dumps(value, indent=2, ensure_ascii=False), structured=value, is_error=False)


def _optional(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and value else None


def _guarded(fn: Handler, service: DockerService) -> Handler:
    async def call(args: dict[str, Any], context: McpCallContext) -> McpToolResult:
        try:
            service.assert_caller(caller_from_auth(context.auth))
            return await fn(args, context)
        except Exception as exc:  # noqa: BLE001 - the tool's error
            return McpToolResult.error(getattr(exc, "message", None) or str(exc))

    return call


class DockerMcpToolProvider:
    """The ``docker_*`` tools (the REST shapes as JSON)."""

    name = "docker"

    def __init__(self, service: DockerService) -> None:
        self.service = service

    def get_tools(self, context: McpCallContext) -> list[McpTool]:
        s = self.service

        def lifecycle(action: str, text: str) -> McpTool:
            async def run(args: dict[str, Any], ctx: McpCallContext) -> McpToolResult:
                result = await s.container_action(_optional(args.get("host")), str(args.get("container")), action, caller_from_auth(ctx.auth))
                return _json(dict(result), f"{action}: {result['container']['name']} is {result['container']['state']}")

            return McpTool(f"docker_{action}", text, object_schema({**_CONTAINER, **_HOST}, ["container"]), _guarded(run, s), [DOCKER_MANAGE], dict(DESTRUCTIVE) if action in ("stop", "restart", "kill") else None)

        async def list_containers(args: dict[str, Any], _: McpCallContext) -> McpToolResult:
            return _json(dict(await s.list_containers(_optional(args.get("host")), all=args.get("all") is not False, stack=_optional(args.get("stack")))))

        async def inspect(args: dict[str, Any], _: McpCallContext) -> McpToolResult:
            return _json(dict(await s.get_container(_optional(args.get("host")), str(args.get("container")))))

        async def logs(args: dict[str, Any], _: McpCallContext) -> McpToolResult:
            tail = args.get("tail")
            result = await s.logs(_optional(args.get("host")), str(args.get("container")), tail=tail if isinstance(tail, int) and not isinstance(tail, bool) else None,
                                  since=_optional(args.get("since")), timestamps=True)
            text = "\n".join(
                f"{line.get('time', '')} {'[stderr] ' if line['stream'] == 'stderr' else ''}{line['text']}".strip() for line in result["lines"]
            ) or "No log lines"
            return _json(dict(result), text)

        async def stats(args: dict[str, Any], _: McpCallContext) -> McpToolResult:
            containers = args.get("containers")
            return _json(dict(await s.stats(_optional(args.get("host")), [str(c) for c in containers] if isinstance(containers, list) else None)))

        async def images(args: dict[str, Any], _: McpCallContext) -> McpToolResult:
            return _json(dict(await s.images(_optional(args.get("host")))))

        async def stacks(args: dict[str, Any], _: McpCallContext) -> McpToolResult:
            return _json(dict(await s.stacks(_optional(args.get("host")))))

        async def system_info(args: dict[str, Any], _: McpCallContext) -> McpToolResult:
            return _json(dict(await s.info(_optional(args.get("host")))))

        async def run_exec(args: dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            timeout = args.get("timeoutSeconds")
            result = await s.exec(
                _optional(args.get("host")), str(args.get("container")),
                {"command": args.get("command"), "user": _optional(args.get("user")), "workdir": _optional(args.get("workdir")),
                 "timeoutSeconds": timeout if isinstance(timeout, (int, float)) and not isinstance(timeout, bool) else None},
                caller_from_auth(ctx.auth),
            )
            text = f"exit code {result['exitCode']}\n{result['stdout']}" + (f"\n[stderr]\n{result['stderr']}" if result["stderr"] else "")
            return McpToolResult(text=text, structured=dict(result), is_error=result["exitCode"] != 0)

        return [
            McpTool(
                "docker_list_containers", "The containers of a Docker host (all by default, or only the running ones), optionally of one compose stack",
                object_schema({"all": {"type": "boolean", "description": "Include stopped containers (default true)", "default": True},
                               "stack": {"type": "string", "description": "Only this compose stack"}, **_HOST}),
                _guarded(list_containers, s), [DOCKER_READ], dict(READ_ONLY),
            ),
            McpTool(
                "docker_inspect_container", "A container in detail: command, environment (secret-looking values masked), mounts, networks, restart policy, exit code",
                object_schema({**_CONTAINER, **_HOST}, ["container"]), _guarded(inspect, s), [DOCKER_READ], dict(READ_ONLY),
            ),
            McpTool(
                "docker_logs", "The last lines of a container's log, oldest first",
                object_schema({**_CONTAINER, "tail": {"type": "integer", "description": "How many lines (1-2000, default 100)", "default": 100},
                               "since": {"type": "string", "description": "Only lines after this ISO 8601 time"}, **_HOST}, ["container"]),
                _guarded(logs, s), [DOCKER_READ], dict(READ_ONLY),
            ),
            McpTool(
                "docker_stats", "CPU, memory, network and block I/O of the running containers (or of the given ones)",
                object_schema({"containers": {"type": "array", "items": {"type": "string"}, "description": "Container names or ids (default: every running container)"}, **_HOST}),
                _guarded(stats, s), [DOCKER_READ], dict(READ_ONLY),
            ),
            McpTool(
                "docker_list_images", "The images of a Docker host: tags, size, containers using them, dangling or not",
                object_schema({**_HOST}), _guarded(images, s), [DOCKER_READ], dict(READ_ONLY),
            ),
            McpTool(
                "docker_list_stacks", "The compose stacks of a Docker host (grouped by the compose project label) with their state",
                object_schema({**_HOST}), _guarded(stacks, s), [DOCKER_READ], dict(READ_ONLY),
            ),
            McpTool(
                "docker_system_info", "The Docker engine: version, OS, CPUs, memory, storage driver and the container and image counts",
                object_schema({**_HOST}), _guarded(system_info, s), [DOCKER_READ], dict(READ_ONLY),
            ),
            lifecycle("start", "Start a container (nothing happens when it is running)"),
            lifecycle("stop", "Stop a container (nothing happens when it is stopped)"),
            lifecycle("restart", "Restart a container"),
            McpTool(
                "docker_exec", "Run a command inside a running container and return its output and exit code (not interactive; each stream is capped at 1 MB)",
                object_schema({
                    **_CONTAINER,
                    "command": {"type": "array", "items": {"type": "string"}, "description": 'The command and its arguments, e.g. ["ls", "-la", "/app"]'},
                    "user": {"type": "string", "description": "Run as this user"},
                    "workdir": {"type": "string", "description": "Working directory"},
                    "timeoutSeconds": {"type": "integer", "description": "Give up after this many seconds (1-300, default 30)", "default": 30},
                    **_HOST,
                }, ["container", "command"]),
                _guarded(run_exec, s), [DOCKER_EXEC], dict(DESTRUCTIVE),
            ),
        ]
