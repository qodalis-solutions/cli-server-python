"""Actions plugins share: run commands as a caller, make guarded HTTP calls.  The permission and network rules are the
server's, not the plugin's own."""

from .action_error import CliActionError
from .command_action import CommandActionDeps, CommandActionInput, CommandActionResult, run_command_action
from .http_action import (
    HTTP_ACTION_MAX_BODY_BYTES,
    HttpActionDeps,
    HttpActionInput,
    HttpActionResult,
    host_allowed,
    run_http_action,
)

__all__ = [
    "CliActionError",
    "CommandActionDeps",
    "CommandActionInput",
    "CommandActionResult",
    "HTTP_ACTION_MAX_BODY_BYTES",
    "HttpActionDeps",
    "HttpActionInput",
    "HttpActionResult",
    "host_allowed",
    "run_command_action",
    "run_http_action",
]
