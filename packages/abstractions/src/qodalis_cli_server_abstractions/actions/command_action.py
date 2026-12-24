from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Optional

from ..cli_caller import CliCaller
from ..command_access import ICliPluginCommandExecutor


@dataclass
class CommandActionDeps:
    executor: ICliPluginCommandExecutor


@dataclass
class CommandActionInput:
    #: Raw command lines, run in order.
    commands: list[str]
    #: Keep running after a command exits non-zero (default False).
    continue_on_error: bool = False


@dataclass
class CommandActionResult:
    #: The first non-zero exit code, 0 when every command passed.
    exit_code: int = 0
    #: The outputs of every command that ran, in order (the blocks in their wire form).
    outputs: list[Any] = field(default_factory=list)
    #: Their texts, joined with a newline.
    text: str = ""


def _exit_code_of(response: Any) -> int:
    value = response.get("exitCode") if isinstance(response, dict) else getattr(response, "exit_code", 0)
    return value if isinstance(value, int) else 0


def _outputs_of(response: Any) -> list[Any]:
    outputs = response.get("outputs") if isinstance(response, dict) else getattr(response, "outputs", None)
    return [o.model_dump(by_alias=True, exclude_none=True) if hasattr(o, "model_dump") else o for o in outputs or []]


async def run_command_action(
    deps: CommandActionDeps,
    input: CommandActionInput,  # noqa: A002 - the spec's name
    caller: CliCaller,
    cancellation_event: Optional[asyncio.Event] = None,
) -> CommandActionResult:
    """Runs commands in order as ``caller`` through the plugin command executor.  Stops at the first non-zero exit code unless
    ``continue_on_error``.  A refused command (missing permission, unknown) is an exit code 1 with its text, not an exception."""
    exit_code = 0
    outputs: list[Any] = []
    texts: list[str] = []
    for command in input.commands:
        if cancellation_event is not None and cancellation_event.is_set():
            break
        response = await deps.executor.execute(command, caller, cancellation_event)
        outputs.extend(_outputs_of(response))
        texts.append(deps.executor.text(response))
        code = _exit_code_of(response)
        if code != 0:
            if exit_code == 0:
                exit_code = code
            if not input.continue_on_error:
                break
    return CommandActionResult(exit_code=exit_code, outputs=outputs, text="\n".join(texts))
