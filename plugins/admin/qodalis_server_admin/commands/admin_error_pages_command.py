"""``admin maintenance status|on|off`` and ``admin error-pages show|set|reset``: the settings ``console`` / ``errorPages`` from the terminal, written through
the config service (validated, audited; the Node plugin's ``admin-error-pages-command.ts``)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable, Optional

from qodalis_server_abstractions import (
    CliCommandExample,
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliOutput,
    CliProcessCommand,
    ICliCommandProcessor,
    col,
    get_positionals,
    has_qd_permission,
)
from qodalis_server_abstractions.config import QdConfigCaller, QdConfigError, QdConfigPermissions, QdConfigValidationError, qd_config_context

SETTINGS = {404: "notFound", 403: "noAccess", 500: "serverError", 503: "maintenancePage"}
NAMES = {"notfound": 404, "noaccess": 403, "servererror": 500, "maintenance": 503, "maintenancepage": 503}
#: The most of a page read from a file (the setting refuses a page that is larger anyway).
MAX_PAGE_BYTES = 512 * 1024

_JSON = CliCommandParameterDescriptor("json", "Print the result as JSON", False, "boolean")


@dataclass
class ErrorPagesCommandDeps:
    """The config service (the settings live in ``console`` / ``errorPages``), the server's pages and, for ``--file``, the file service."""

    config: Callable[[], Any]
    error_pages: Callable[[], Any]
    files: Optional[Callable[[], Any]] = None


def _caller() -> Any:
    try:
        from qodalis_server import get_qd_caller  # the server package, optional here
    except ImportError:  # pragma: no cover
        return None
    return get_qd_caller()


def _context() -> Any:
    caller = _caller()
    return qd_config_context(QdConfigCaller(user_id=caller.user_id, user_name=caller.user_name, permissions=tuple(caller.permissions)) if caller else None, "terminal")


def _status_of(word: Optional[str]) -> int:
    status = int(word) if word and word.isdigit() else NAMES.get((word or "").lower())
    if status not in SETTINGS:
        raise ValueError(f"name the page: 404, 403, 500 or 503 (or {', '.join(SETTINGS.values())})")
    return status


def _error_text(err: BaseException) -> str:
    if isinstance(err, QdConfigValidationError):
        return f"{err}: {json.dumps(err.errors)}"
    if isinstance(err, QdConfigError):
        errors = getattr(err, "errors", None)
        return f"{getattr(err, 'message', None) or err}{': ' + json.dumps(errors) if errors else ''}"
    return str(err)


class _Base(CliCommandProcessor):
    value_required = False

    def __init__(self, deps: ErrorPagesCommandDeps) -> None:
        self.deps = deps

    def _service(self) -> Any:
        service = self.deps.config()
        if service is None:
            raise ValueError("the server has no configuration service")
        return service

    async def _change(self, changes: dict[str, Any]) -> None:
        await self._service().update("console", "errorPages", {"changes": changes}, _context())

    async def body(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        raise NotImplementedError

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        try:
            return (await self.body(command, out)) or 0
        except Exception as err:  # noqa: BLE001 - shown to the user
            out.error(f"Error: {_error_text(err)}")
            return 1


class _MaintenanceStatus(_Base):
    command = "status"
    read_only = True
    description = "Whether maintenance is on (every site and unmatched address answers 503 while it is)"
    parameters = [_JSON]
    examples = [CliCommandExample("admin maintenance status", "Whether maintenance is on")]

    async def body(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        pages = self.deps.error_pages()
        on = bool(pages is not None and pages.is_maintenance())
        if (command.args or {}).get("json"):
            out.text(json.dumps({"maintenance": on}))
        else:
            out.text("Maintenance is ON: sites and unmatched addresses answer 503; /qd, /api and /ws keep working." if on else "Maintenance is off.")
        return None


class _MaintenanceSwitch(_Base):
    required_permissions = [QdConfigPermissions.WRITE]

    def __init__(self, deps: ErrorPagesCommandDeps, name: str, description: str) -> None:
        super().__init__(deps)
        self._name, self._text = name, description
        self._examples = [CliCommandExample(f"admin maintenance {name}", description)]

    @property
    def command(self) -> str:  # type: ignore[override]
        return self._name

    @property
    def description(self) -> str:  # type: ignore[override]
        return self._text

    @property
    def examples(self) -> list:  # type: ignore[override]
        return self._examples

    async def body(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        await self._change({"maintenance": self._name == "on"})
        out.success("Maintenance is on: every site and unmatched address answers 503." if self._name == "on" else "Maintenance is off.")
        return None


class _ErrorPagesShow(_Base):
    command = "show"
    read_only = True
    description = "Shows the pages the server answers itself: which are custom; with a page (404, 403, 500, 503) its HTML (admin error-pages show 404 [--default])"
    parameters = [CliCommandParameterDescriptor("default", "The built-in page, not the custom one", False, "boolean"), _JSON]
    examples = [CliCommandExample("admin error-pages show 404", "The 404 page")]

    async def body(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        pages = self.deps.error_pages()
        if pages is None:
            raise ValueError("the server has no error pages service")
        words = get_positionals(command)
        args = command.args or {}
        if not words:
            rows = [[status, setting, "custom" if pages.custom and pages.custom(status) else "built-in"] for status, setting in SETTINGS.items()]
            if args.get("json"):
                out.text(json.dumps([{"status": r[0], "setting": r[1], "kind": r[2]} for r in rows]))
            else:
                out.table(rows, [col.number("Status"), col.code("Setting"), col.text("Page")])
            return None
        status = _status_of(words[0])
        use_default = args.get("default") in (True, "true")
        custom = None if use_default or not pages.custom else pages.custom(status)
        out.text(custom or pages.default_page(status))
        return None


class _ErrorPagesSet(_Base):
    command = "set"
    description = ("Sets a page (needs config:write): admin error-pages set 404 --html <text> | --file <path in Files>; one HTML document, "
                   "the tokens {{path}}, {{status}}, {{serverName}} and {{homeUrl}} are filled in")
    required_permissions = [QdConfigPermissions.WRITE]
    parameters = [CliCommandParameterDescriptor("html", "The page as text", False, "string"),
                  CliCommandParameterDescriptor("file", "A file of Files with the page (needs files:read)", False, "string")]
    examples = [CliCommandExample("admin error-pages set 404 --file /data/404.html", "Set the 404 page from a file")]

    async def body(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        words = get_positionals(command)
        status = _status_of(words[0] if words else None)
        args = command.args or {}
        text, file = args.get("html"), args.get("file")
        text = text if isinstance(text, str) and text != "true" else None
        file = file if isinstance(file, str) and file != "true" else None
        if text is not None and file is not None:
            raise ValueError("give --html or --file, not both")
        if file is not None:
            files = self.deps.files() if self.deps.files else None
            if files is None:
                raise ValueError("the filesystem plugin is not loaded: --file reads a file of Files; use --html")
            caller = _caller()
            if caller is not None and not has_qd_permission(caller.permissions, "files:read"):
                raise ValueError("forbidden: missing permission files:read")
            stat = await files.stat(file)
            if stat.type != "file":
                raise ValueError(f"{file} is a folder")
            html = (await files.read_bytes(file, min(stat.size, MAX_PAGE_BYTES))).decode("utf-8", errors="replace")
        elif text is not None:
            html = text
        else:
            raise ValueError("usage: admin error-pages set <404|403|500|503> --html <text> | --file <path>")
        await self._change({SETTINGS[status]: html})
        out.success(f"The {status} page is set.")
        return None


class _ErrorPagesReset(_Base):
    command = "reset"
    description = "Puts the built-in page back (needs config:write): admin error-pages reset 404"
    required_permissions = [QdConfigPermissions.WRITE]
    examples = [CliCommandExample("admin error-pages reset 404", "The built-in 404 page again")]

    async def body(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        words = get_positionals(command)
        status = _status_of(words[0] if words else None)
        await self._change({SETTINGS[status]: None})
        out.success(f"The {status} page is the built-in one again.")
        return None


class _Group(CliCommandProcessor):
    value_required = False

    def __init__(self, name: str, description: str, subs: list[ICliCommandProcessor], fallback: ICliCommandProcessor) -> None:
        self._name, self._text, self._subs, self._fallback = name, description, subs, fallback

    @property
    def command(self) -> str:  # type: ignore[override]
        return self._name

    @property
    def description(self) -> str:  # type: ignore[override]
        return self._text

    @property
    def processors(self) -> list[ICliCommandProcessor]:  # type: ignore[override]
        return self._subs

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return await self._fallback.handle_output(command, out) or 0  # type: ignore[attr-defined]


def error_page_processors(deps: ErrorPagesCommandDeps) -> list[ICliCommandProcessor]:
    """``admin maintenance`` and ``admin error-pages``: the settings ``console`` / ``errorPages`` written through the config service."""
    status = _MaintenanceStatus(deps)
    show = _ErrorPagesShow(deps)
    return [
        _Group("maintenance", "Maintenance: status, on, off", [
            status, _MaintenanceSwitch(deps, "on", "Turns maintenance on: sites and unmatched addresses answer 503 (needs config:write)"),
            _MaintenanceSwitch(deps, "off", "Turns maintenance off (needs config:write)")], status),
        _Group("error-pages", "The pages the server answers itself (404, 403, 500, 503): show, set, reset", [show, _ErrorPagesSet(deps), _ErrorPagesReset(deps)], show),
    ]
