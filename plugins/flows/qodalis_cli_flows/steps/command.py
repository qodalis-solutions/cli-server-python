"""``action.command``: runs a terminal command as the flow through the shared command action."""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from qodalis_cli_server_abstractions import (
    CommandActionDeps,
    CommandActionInput,
    FlowStepContext,
    FlowStepError,
    FlowStepPort,
    missing_permissions,
    run_command_action,
)

__all__ = ["create_command_step"]

#: The text of a failed command kept in the error message.
MAX_MESSAGE = 2000


def create_command_step(executor: Any) -> Callable[[FlowStepContext], Awaitable[Any]]:
    async def execute(ctx: FlowStepContext) -> Any:
        command = str(ctx.config.get("command") if ctx.config.get("command") is not None else "")
        # The executor refuses too, but with a text; the step names the missing permissions as the error they are
        missing = missing_permissions(executor.required_permissions(command), ctx.caller.permissions)
        if missing:
            raise FlowStepError("permission_denied", f"the flow does not grant {', '.join(missing)}, which the command needs")
        result = await run_command_action(CommandActionDeps(executor), CommandActionInput(commands=[command]), ctx.caller, ctx.cancellation_event)
        output = {"exitCode": result.exit_code, "outputs": result.outputs, "text": result.text}
        if result.exit_code != 0:
            raise FlowStepError("command_failed", result.text[:MAX_MESSAGE] or f"the command exited with {result.exit_code}", output)
        return FlowStepPort(port="out", output=output)

    return execute
