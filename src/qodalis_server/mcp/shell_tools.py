"""The shell as tools, over the runner (one command without a terminal): ``shell_run``, ``shell_start``, ``shell_read`` and ``shell_stop``, all
needing ``shell:execute``.  It has tools only where the runner is available (the shell on, in ``users`` or ``anonymous`` mode).  The MCP endpoint
leaves them out unless ``QdMcpOptions.shell`` is set; the tool service always has them."""

from __future__ import annotations

from typing import Any

from qodalis_server_abstractions.qd_caller import QdCaller

from ..services.cli_command_executor_service import get_qd_caller
from ..services.qd_shell_runner import QdShellRunError, QdShellRunner, ShellRunRequest, ShellRunResult
from ..shell_security import SHELL_PERMISSION
from .core import TIER_BUILTIN, McpCallContext, McpTool, McpToolResult, object_schema

#: The provider whose tools the endpoint hides unless ``QdMcpOptions.shell`` is set.
SHELL_PROVIDER = "shell"

#: The caller of a shell tool: the signed-in one (the ambient caller of the tool call), else the anonymous caller of an open (anonymous mode) shell.
_ANONYMOUS = QdCaller(user_id="anonymous", user_name="anonymous", permissions=[])


def _caller() -> QdCaller:
    return get_qd_caller() or _ANONYMOUS


def _refusal(exc: Exception) -> McpToolResult:
    if isinstance(exc, QdShellRunError):
        return McpToolResult.error(f"{exc.code}: {exc}")
    return McpToolResult.error(f"Error: {exc}")


def _run_text(result: ShellRunResult) -> str:
    head = "The command timed out and was killed." if result.timed_out else (
        "The command was killed." if result.exit_code is None else f"Exit code: {result.exit_code}")
    lines = [head, *(["The output is cut: the first and the last part are shown."] if result.truncated else []), "", result.output]
    return "\n".join(lines)


class ShellMcpToolProvider:
    mcp_tier = TIER_BUILTIN
    name = SHELL_PROVIDER

    def __init__(self, runner: QdShellRunner) -> None:
        self.runner = runner

    def get_tools(self, context: McpCallContext | None = None) -> list[McpTool]:
        runner = self.runner
        if not runner.available():
            return []
        required = [SHELL_PERMISSION]
        command = {"type": "string", "description": "The command line, run by the server's shell (`sh -c`)"}
        cwd = {"type": "string", "description": "Working directory (an existing directory; relative paths start at the shell's directory)"}
        job_id = {"type": "string", "description": "The id `shell_start` returned"}

        async def run(args: dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            try:
                seconds = args.get("timeoutSeconds")
                request = ShellRunRequest(
                    command=args["command"], cwd=args.get("cwd") if isinstance(args.get("cwd"), str) else None,
                    timeout=float(seconds) if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and seconds > 0 else None,
                )
                result = await runner.run(request, _caller(), ctx.signal)
            except Exception as exc:  # noqa: BLE001 - reported as a tool error
                return _refusal(exc)
            return McpToolResult(
                text=_run_text(result), is_error=False,
                structured={"exitCode": result.exit_code, "output": result.output, "truncated": result.truncated, "timedOut": result.timed_out},
            )

        async def start(args: dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            try:
                started = await runner.start(ShellRunRequest(command=args["command"], cwd=args.get("cwd") if isinstance(args.get("cwd"), str) else None), _caller())
            except Exception as exc:  # noqa: BLE001
                return _refusal(exc)
            return McpToolResult(text=f"Started: {started['id']}", structured={"id": started["id"]})

        async def read(args: dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            try:
                after = args.get("after")
                state = runner.read(args["id"], _caller(), after if isinstance(after, int) and not isinstance(after, bool) else 0)
            except Exception as exc:  # noqa: BLE001
                return _refusal(exc)
            head = "Running." if state["running"] else f"Ended, exit code: {state['exit_code'] if state['exit_code'] is not None else 'killed'}."
            return McpToolResult(
                text=f"{head} Next offset: {state['next']}\n\n{state['output']}",
                structured={"output": state["output"], "next": state["next"], "running": state["running"], "exitCode": state["exit_code"]},
            )

        async def stop(args: dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            try:
                await runner.stop(args["id"], _caller())
            except Exception as exc:  # noqa: BLE001
                return _refusal(exc)
            return McpToolResult(text=f"Stopped: {args['id']}", structured={"id": args["id"], "stopped": True})

        return [
            McpTool(
                "shell_run",
                "Run one command in the server's shell, without a terminal, and wait for it: returns the exit code and the output (stdout and stderr together, "
                "at most 256 KiB: the first and the last part). It cannot read input. Ends after the timeout (default 60 s).",
                object_schema({
                    "command": command, "cwd": cwd,
                    "timeoutSeconds": {"type": "integer", "description": "Kill the command after this many seconds (default 60)", "minimum": 1},
                }, ["command"]),
                run, required, {"destructiveHint": True},
            ),
            McpTool(
                "shell_start",
                "Start a command in the background (a server, a long build) and return its id; read its output with `shell_read`, end it with `shell_stop`.",
                object_schema({"command": command, "cwd": cwd}, ["command"]), start, required, {"destructiveHint": True},
            ),
            McpTool(
                "shell_read",
                "Read the output of a background command since the offset `after` (default 0), with the offset to continue from and whether it still runs.",
                object_schema({
                    "id": job_id,
                    "after": {"type": "integer", "description": "The `next` of the previous read (default 0: everything kept)", "minimum": 0},
                }, ["id"]),
                read, required, {"readOnlyHint": True},
            ),
            McpTool(
                "shell_stop", "Kill a background command and everything it started.", object_schema({"id": job_id}, ["id"]), stop, required,
                {"destructiveHint": True},
            ),
        ]
