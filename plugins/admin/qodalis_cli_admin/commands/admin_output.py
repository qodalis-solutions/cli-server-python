"""Shared pieces of the ``admin`` sub-commands' output (output v2), as the Node server's ``admin-output.ts``."""

from __future__ import annotations

import json
from typing import Any, Awaitable, Callable, Iterable, Optional, TypeVar, Union

from qodalis_cli_server_abstractions import CliCommandParameterDescriptor, CliOutput, CliProcessCommand

from ..services.console_marketplace import ConsoleMarketplaceActor, ConsoleMarketplaceError

T = TypeVar("T")

JSON_PARAM = CliCommandParameterDescriptor("json", "Print the result as JSON", False, "boolean")


def json_text(value: Any) -> str:
    """``JSON.stringify(value, null, 2)``."""
    return json.dumps(value, indent=2, ensure_ascii=False, default=str)


def yes_param(what: str) -> CliCommandParameterDescriptor:
    """``--yes`` / ``-y``: answers the confirm of a command that changes or removes something."""
    return CliCommandParameterDescriptor("yes", f"{what} without asking", False, "boolean", ["y"])


def flag(value: Any) -> bool:
    """A boolean flag (``--force``, ``--force=true``)."""
    return value is True or (isinstance(value, str) and value.lower() == "true")


def arg_flag(command: CliProcessCommand, name: str) -> bool:
    return flag((command.args or {}).get(name))


def terminal_actor() -> ConsoleMarketplaceActor:
    """Who runs the command: the signed-in caller, else ``anonymous`` (a server without sign-in)."""
    try:
        from qodalis_cli import get_cli_caller  # the server package, optional here
    except ImportError:  # pragma: no cover
        return ConsoleMarketplaceActor(user_name="anonymous", anonymous=True)
    caller = get_cli_caller()
    if caller is None:
        return ConsoleMarketplaceActor(user_name="anonymous", anonymous=True)
    return ConsoleMarketplaceActor(user_name=caller.user_name, user_id=caller.user_id)


async def confirmed(
    out: CliOutput, command: CliProcessCommand, message: str, *, also_yes: Iterable[str] = (), default_yes: bool = False,
) -> bool:
    """Asks ``message`` (flag ``yes``); ``-y`` and each of ``also_yes`` (``force``) on the command line answer yes too.
    With ``default_yes`` a request that cannot answer prompts goes ahead; without it, it needs ``--yes``."""
    if any(arg_flag(command, f) for f in ("yes", "y", *also_yes)):
        return True
    return await out.confirm(message, flag="yes", default=True if default_yes else None)


Hint = Optional[Callable[[ConsoleMarketplaceError], Optional[str]]]


def refusal_text(err: ConsoleMarketplaceError, hint: Hint = None) -> str:
    """``Error: <reason>``, a line ``  <key>: <message>`` per setting refused, then the hint when one applies."""
    lines = [f"Error: {err.message}", *(f"  {k}: {m}" for k, m in (err.errors or {}).items())]
    extra = hint(err) if hint is not None else None
    if extra:
        lines.append(extra)
    return "\n".join(lines)


async def store_call(out: CliOutput, fn: Callable[[], Awaitable[Optional[int]]], hint: Hint = None) -> int:
    """Runs a plugin store call: a refusal becomes one error text and exit code 1; other errors are raised."""
    try:
        return (await fn()) or 0
    except ConsoleMarketplaceError as exc:
        out.error(refusal_text(exc, hint))
        return 1


#: The callout of a change that runs after a restart.
RESTART_TITLE = "Restart required"
RESTART_TEXT = "Restart the server to apply it: admin restart (or the Console)."
RESTART_ACTION = {"label": "Restart", "command": "admin restart"}


def source_text(source: Optional[str]) -> str:
    """``source`` as people read it: ``marketplace`` is the plugin store."""
    if not source:
        return "-"
    return "plugin store" if source == "marketplace" else source


#: Tones of the status of a plugin in the plugin store (search, info).
STORE_STATUS_TONES = {
    "installed": "success",
    "update available": "warning",
    "installable": "info",
    "blocked": "error",
    "in code": "muted",
}


def write_actions(out: CliOutput, actions: list[dict[str, Any]]) -> None:
    if actions:
        out.actions(actions)


async def under_progress(
    out: CliOutput,
    label: str,
    fn: Callable[[], Awaitable[T]],
    done: Callable[[T], str],
    *,
    hint: Hint = None,
    quiet: bool = False,
) -> Union[T, int]:
    """Runs a store change under a progress: done with the result's line, or failed with the refusal and exit code 1.
    Returns the result, or the exit code (an ``int``). ``quiet`` (``--json``): no progress."""
    if quiet:
        try:
            return await fn()
        except ConsoleMarketplaceError as exc:
            out.error(refusal_text(exc, hint))
            return 1
    progress = out.progress(label)
    try:
        result = await fn()
    except ConsoleMarketplaceError as exc:
        progress.fail(refusal_text(exc, hint))
        return 1
    except Exception as exc:
        progress.fail(f"Error: {exc}")
        raise
    progress.done(done(result))
    return result
