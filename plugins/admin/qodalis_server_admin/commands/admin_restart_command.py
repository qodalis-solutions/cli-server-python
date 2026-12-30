"""``admin restart [--yes] [--reason <text>]`` and ``admin restart status [--json]``: restarting the server from the
terminal, and the changes waiting for a restart."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from qodalis_server_abstractions import (
    CliCommandExample,
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliOutput,
    CliProcessCommand,
    ICliCommandProcessor,
    col,
)
from qodalis_server_abstractions.config import has_qd_permission
from qodalis_server_abstractions.restart import (
    QD_SERVER_RESTART_PERMISSION,
    QdServerRestartActor,
    QdServerRestartError,
    QdServerRestartRequest,
)

_JSON = CliCommandParameterDescriptor("json", "Print the result as JSON", False, "boolean")


def _short_time(iso: str) -> str:
    """``2026-11-25T10:04:05.123Z`` -> ``2026-11-25 10:04:05``."""
    return re.sub(r"(\.\d+)?Z$", "", iso.replace("T", " ", 1))


def _caller() -> Any:
    try:
        from qodalis_server import get_qd_caller  # the server package, optional here
    except ImportError:  # pragma: no cover
        return None
    return get_qd_caller()


def _write_pending(status: dict[str, Any], out: CliOutput) -> None:
    """The pending changes: a table Change, Source, Since (datetime) under a heading with their count, or a text
    when there are none."""
    pending = status["pending"]
    if not pending:
        out.text("No changes are waiting for a restart.")
        return
    out.heading(f"{len(pending)} change(s) take effect after a restart", level=2, icon="refresh")
    out.table(
        [[p["description"], p["source"], p["since"]] for p in pending],
        [col.text("Change"), col.text("Source"), col.datetime("Since")],
    )


def _mode_text(status: dict[str, Any]) -> str:
    """How the server restarts."""
    if not status["supported"]:
        return f"not supported ({status.get('reason') or 'no mode'})"
    mode = status["mode"]
    if mode == "exit":
        how = f"exits for {status.get('supervisor') or 'the supervisor'} to start it again"
    elif mode == "self":
        how = "starts itself again"
    else:
        how = "the host's handler"
    return f"{mode} ({how})"


def _flag(command: CliProcessCommand, *names: str) -> bool:
    args = command.args or {}
    return any(args.get(n) is True or (isinstance(args.get(n), str) and args[n].lower() in ("true", "1", "")) for n in names)


class AdminRestartStatusProcessor(CliCommandProcessor):
    command = "status"
    read_only = True
    description = "Whether the server can restart itself, how, since when it runs, and the changes waiting for a restart"
    parameters = [_JSON]

    def __init__(self, restart: Any) -> None:
        self._restart = restart

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> None:
        """Output v2: a key-value Running since (datetime), Mode, Supported (bool); the pending changes; action
        Restart when some wait."""
        status = self._restart.status()
        if _flag(command, "json"):
            out.text(json.dumps(status, indent=2, ensure_ascii=False))
            return
        out.key_value([
            {"key": "Running since", "value": status["startedAt"], "type": "datetime"},
            {"key": "Mode", "value": _mode_text(status)},
            {"key": "Supported", "value": bool(status["supported"]), "type": "bool"},
        ])
        _write_pending(status, out)
        if status["supported"] and status["pending"]:
            out.actions([{"label": "Restart", "command": "admin restart"}])


class AdminRestartProcessor(CliCommandProcessor):
    """``admin restart [--yes] [--reason <text>]``: restarts the server (``server:restart``) after a confirm (``--yes``
    / ``-y`` answers it; a request that cannot answer prompts needs it).  ``admin restart status`` needs only
    ``admin:access``."""

    command = "restart"
    destructive = True
    description = "Restarts the server after a confirm (--yes skips it; needs server:restart); restart status shows the changes waiting for it"
    parameters = [
        CliCommandParameterDescriptor("yes", "Restart without asking", False, "boolean", ["y"]),
        CliCommandParameterDescriptor("reason", "Why, kept in the audit log", False, "string"),
    ]
    examples = [
        CliCommandExample("admin restart", "What is pending, then asks to restart"),
        CliCommandExample('admin restart --yes --reason "apply CORS"', "Restart now"),
        CliCommandExample("admin restart status", "Mode, supervisor, start time, pending changes"),
    ]

    def __init__(self, restart: Any) -> None:
        self._restart = restart
        self._processors: list[ICliCommandProcessor] = [AdminRestartStatusProcessor(restart)]

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return self._processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Output v2: the pending changes (see ``restart status``), a key-value Mode, then the confirm ``Restart the
        server now?`` (flag ``yes``); a callout warning when restarting."""
        status = self._restart.status()
        caller = _caller()
        # Checked here, not as required_permissions: ``admin restart status`` needs only admin:access
        if caller is not None and not has_qd_permission(caller.permissions, QD_SERVER_RESTART_PERMISSION):
            out.error(f"Error: forbidden: missing permission {QD_SERVER_RESTART_PERMISSION}")
            return 1
        if not status["supported"]:
            out.error(f"Error: restart not supported: {status.get('reason')}")
            _write_pending(status, out)
            return 1
        _write_pending(status, out)
        out.key_value([{"key": "Mode", "value": _mode_text(status)}])
        yes = _flag(command, "yes", "y") or await out.confirm("Restart the server now?", flag="yes")
        if not yes:
            out.info("Not restarted.")
            return 0
        reason = (command.args or {}).get("reason")
        try:
            result = await self._restart.restart(QdServerRestartRequest(
                reason=reason.strip() if isinstance(reason, str) and reason.strip() else None,
                actor=QdServerRestartActor(user_name=caller.user_name, user_id=caller.user_id) if caller is not None else None,
                via="command",
            ))
        except QdServerRestartError as exc:
            out.error(f"Error: {exc.message}")
            return 1
        applied = f" to apply {len(result['pending'])} pending change(s)" if result["pending"] else ""
        out.callout(
            "warning", "The connection drops and comes back once it runs again.",
            title=f"Restarting the server{applied} ({status['mode']} mode)",
        )
        return 0
