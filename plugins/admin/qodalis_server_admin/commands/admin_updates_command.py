"""``admin updates [check]``: the available updates of server and Console plugins (plugin store installs, plugins
added in code) and the server package, as the Console's Updates tab; ``updates:read`` or ``plugins:install`` on a
protected server, like ``GET /api/v1/qd/updates``.  The same output as the Node server."""

from __future__ import annotations

from typing import Any, Optional

from qodalis_server_abstractions import (
    CliCommandExample,
    CliCommandProcessor,
    CliOutput,
    CliProcessCommand,
    ICliCommandProcessor,
    col,
)

from ..controllers.updates_controller import can_read_updates
from ..services.server_plugin_marketplace import SERVER_PLUGIN_PLATFORM
from ..services.update_checker import UPDATES_READ_PERMISSION, UpdateChecker
from .admin_output import JSON_PARAM, json_text


def _kind_text(item: dict[str, Any]) -> str:
    """``dashboard`` -> ``Console plugin``, ``server`` -> ``server plugin``, ``core`` -> ``server``."""
    if item.get("kind") == "core":
        return "server"
    return "server plugin" if item.get("kind") == "server" else "Console plugin"


def _update_command(item: dict[str, Any]) -> Optional[str]:
    """The command that updates it here, or ``None`` (updated in code)."""
    if not item.get("canUpdate") or item.get("source") != "marketplace":
        return None
    return f"admin plugins update {item['name']}" if item.get("kind") == "server" else f"admin console update {item['name']}"


def _how_text(item: dict[str, Any]) -> str:
    """How to update it: the command, else this platform's install command, else why it cannot be updated here."""
    install = item.get("install") if isinstance(item.get("install"), dict) else {}
    return _update_command(item) or install.get(SERVER_PLUGIN_PLATFORM) or item.get("reason") or "update in code"


def _refused() -> Optional[str]:
    """The ``updates:read`` (or ``plugins:install``) check of ``GET /updates``; an error text when refused."""
    try:
        from qodalis_server import get_qd_caller  # the server package, optional here
    except ImportError:  # pragma: no cover
        return None
    caller = get_qd_caller()
    if caller is not None and not can_read_updates(caller.permissions):
        return f"Error: forbidden: missing permission {UPDATES_READ_PERMISSION}"
    return None


def write_updates_result(result: dict[str, Any], out: CliOutput) -> None:
    """A key-value Last checked (datetime), Updates (number); the last check's error as a callout; a table Kind, Name,
    Package, Current, Latest, Update with (each row that can be updated here opens its update command), or a line;
    action Check now."""
    server = result.get("server") or None
    items = [
        *(result.get("serverPlugins") or []), *(result.get("consolePlugins") or []), *(result.get("codePlugins") or []),
        *([server] if server and server.get("updateAvailable") else []),
    ]
    checked = result.get("checkedAt")
    entries: list[dict[str, Any]] = [
        {"key": "Last checked", "value": checked, "type": "datetime"} if checked else {"key": "Last checked", "value": "never"},
        {"key": "Updates", "value": result.get("count", 0), "type": "number"},
    ]
    if result.get("checking"):
        entries.append({"key": "Checking", "value": True, "type": "bool"})
    out.key_value(entries)
    if result.get("error"):
        out.callout("warning", str(result["error"]), title="The last check failed")
    if items:
        out.table(
            [[_kind_text(i), i.get("name"), i.get("package"), i.get("current"), i.get("latest"), _how_text(i)] for i in items],
            [col.text("Kind"), col.text("Name"), col.text("Package"), col.text("Current"), col.text("Latest"),
             col.code("Update with")],
            row_command=[_update_command(i) for i in items],
        )
    elif checked:
        out.success("Everything is up to date.")
    else:
        out.info("Not checked yet: admin updates check asks the plugin store now.")
    out.actions([{"label": "Check now", "command": "admin updates check"}])


class AdminUpdatesCheckProcessor(CliCommandProcessor):
    command = "check"
    description = "Checks the plugin store (and PyPI for the server package) for updates now, then lists them"
    parameters = [JSON_PARAM]

    def __init__(self, checker: UpdateChecker) -> None:
        self._checker = checker

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Output v2: a progress ``Checking for updates ...`` done with ``Checked.``, then the result as
        ``admin updates``."""
        denied = _refused()
        if denied:
            out.error(denied)
            return 1
        quiet = bool((command.args or {}).get("json"))
        progress = None if quiet else out.progress("Checking for updates ...")
        try:
            result = await self._checker.check()
        except Exception as exc:  # noqa: BLE001
            text = f"Error: {str(exc) or 'update check failed'}"
            if progress is not None:
                progress.fail(text)
            else:
                out.error(text)
            return 1
        if progress is not None:
            progress.done("Checked.")
        if quiet:
            out.text(json_text(result))
        else:
            write_updates_result(result, out)
        return 0


class AdminUpdatesProcessor(CliCommandProcessor):
    command = "updates"
    read_only = True
    description = "The available updates: server and Console plugins, plugins added in code, the server package; updates check checks now"
    parameters = [JSON_PARAM]
    examples = [
        CliCommandExample("admin updates", "The last check"),
        CliCommandExample("admin updates check", "Check now"),
    ]

    def __init__(self, checker: UpdateChecker) -> None:
        self._checker = checker
        self._processors: list[ICliCommandProcessor] = [AdminUpdatesCheckProcessor(checker)]

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return self._processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Output v2: the last check's result (see :func:`write_updates_result`). ``--json``: as ``GET /updates``."""
        denied = _refused()
        if denied:
            out.error(denied)
            return 1
        result = await self._checker.current()
        if (command.args or {}).get("json"):
            out.text(json_text(result))
        else:
            write_updates_result(result, out)
        return 0
