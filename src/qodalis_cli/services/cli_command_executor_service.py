from __future__ import annotations

import abc
import asyncio
import logging
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Iterator, Sequence

from qodalis_cli_server_abstractions import (
    CliCollectingOutput,
    CliCommandRefusal,
    CliPromptUnavailableError,
    CliSessionUnavailableError,
    has_output_method,
    run_output_method,
)
from qodalis_cli_server_abstractions.events import CliEventAudience, ICliEventBus

from ..abstractions import CliProcessCommand, ICliCommandProcessor, ICliProcessorFilter
from ..models.cli_server_output import CliServerTextOutput
from ..models.cli_server_response import CliServerResponse
from .cli_command_registry import ICliCommandRegistry
from .cli_command_usage import CliCommandUsageTracker
from .cli_output_limits import DEFAULT_MAX_TABLE_ROWS, apply_response_limits

logger = logging.getLogger(__name__)

#: Permission of the ``command:executed`` event's audience.
AUDIT_READ = "audit:read"

#: The user running the current command (``command:executed``'s ``userId``),
#: set by the REST API and the MCP endpoint around an execution.
command_user_id: ContextVar[str | None] = ContextVar("qcli_command_user_id", default=None)

#: The auth context of the current command's caller (see :func:`get_cli_caller`).
command_auth: ContextVar[Any] = ContextVar("qcli_command_auth", default=None)

#: The origin (``https://host``) the current command's request came in on, for commands that make absolute links
#: (the reports plugin's signed download links); ``None`` outside a request.
command_origin: ContextVar[str | None] = ContextVar("qcli_command_origin", default=None)


_trust_proxy = False


def set_trust_proxy(value: bool) -> None:
    """Whether ``X-Forwarded-Proto`` / ``X-Forwarded-Host`` are believed (set from the shell options' ``trust_proxy``)."""
    global _trust_proxy
    _trust_proxy = bool(value)


def request_origin(request: Any, trust_proxy: bool | None = None) -> str | None:
    """The origin of an HTTP request: the request's own scheme and ``Host``; ``X-Forwarded-Proto`` and ``X-Forwarded-Host`` only
    when the server trusts its proxy (the shell options' ``trust_proxy``, which also governs per-address limits).  The default port of the scheme is dropped."""
    trusted = _trust_proxy if trust_proxy is None else trust_proxy
    try:
        headers = request.headers
        scheme = ((headers.get("x-forwarded-proto") if trusted else None) or request.url.scheme or "http").split(",")[0].strip().lower()
        host = ((headers.get("x-forwarded-host") if trusted else None) or headers.get("host") or request.url.netloc or "").split(",")[0].strip()
    except Exception:  # noqa: BLE001
        return None
    if not host or scheme not in ("http", "https"):
        return None
    if (scheme == "https" and host.endswith(":443")) or (scheme == "http" and host.endswith(":80")):
        host = host.rsplit(":", 1)[0]
    return f"{scheme}://{host}"


@dataclass(frozen=True)
class CliCaller:
    """The caller of the CLI request being handled (see :func:`get_cli_caller`)."""

    user_id: str
    user_name: str
    permissions: list[str] = field(default_factory=list)
    session_id: str | None = None
    #: Set when an API token signed the caller in (e.g. a terminal linked with ``server add``).
    token_id: str | None = None


def get_cli_caller() -> CliCaller | None:
    """The caller of the CLI request being handled, as the auth provider (e.g. the users plugin) authenticated it:
    a session, an API token or the host's adapter. Lets host code, such as a processor's services, read the
    signed-in user, e.g. for a host command run from a terminal linked with an API token; ``token_id`` tells
    token sign-ins apart. ``None`` outside an authenticated CLI request (an unprotected server, a background job).
    """
    auth = command_auth.get()
    user_id = caller_user_id(auth)
    if user_id is None:
        return None
    user = getattr(auth, "user", None)
    session = getattr(auth, "session", None)
    api_token = getattr(auth, "api_token", None)
    return CliCaller(
        user_id=user_id,
        user_name=str(getattr(user, "name", "") or ""),
        permissions=list(getattr(auth, "permissions", None) or []),
        session_id=getattr(session, "id", None),
        token_id=getattr(api_token, "id", None),
    )


def caller_user_id(auth: Any) -> str | None:
    """The user id of an auth context (``None`` without one)."""
    user = getattr(auth, "user", None)
    user_id = getattr(user, "id", None)
    return user_id if isinstance(user_id, str) and user_id else None


@contextmanager
def executing_as(auth: Any, origin: str | None = None) -> Iterator[None]:
    """Run commands in this block as the caller of ``auth`` (an auth context); ``origin``: where the request came in."""
    token = command_user_id.set(caller_user_id(auth))
    auth_token = command_auth.set(auth)
    origin_token = command_origin.set(origin)
    try:
        yield
    finally:
        command_origin.reset(origin_token)
        command_auth.reset(auth_token)
        command_user_id.reset(token)


class ICliCommandExecutorService(abc.ABC):
    """Interface for a service that executes parsed CLI commands."""

    @abc.abstractmethod
    async def execute_async(
        self,
        command: CliProcessCommand,
        cancellation_event: asyncio.Event | None = None,
        *,
        output_version: int = 1,
        sessions: bool = False,
    ) -> CliServerResponse:
        """Execute a command and return a structured response.

        Args:
            command: The parsed command to execute.
            cancellation_event: Optional event that is set when the caller
                requests cancellation.
            output_version: The highest output version the caller renders
                (1 = v1 blocks only: v2 blocks are downgraded). Never
                interactive: a prompt answers its default or fails.
            sessions: Whether the caller can open interactive sessions (output
                v2 ``session`` blocks); without it such a command fails.

        Returns:
            A ``CliServerResponse`` containing outputs and an exit code.
        """
        ...

    @abc.abstractmethod
    def is_blocked(self, processor: "ICliCommandProcessor") -> bool:
        """Return True if any filter blocks this processor."""
        ...


class CliCommandExecutorService(ICliCommandExecutorService):
    """Default executor that resolves processors from a registry and runs them."""

    def __init__(
        self,
        registry: ICliCommandRegistry,
        filters: Sequence[ICliProcessorFilter] | None = None,
        max_table_rows: int = DEFAULT_MAX_TABLE_ROWS,
    ) -> None:
        """
        Args:
            registry: The command processor registry.
            filters: Optional processor filters for runtime enable/disable checks.
            max_table_rows: Unpaged tables longer than this are cut and marked
                truncated (``CliServerOptions.max_table_rows``; 0 = no limit).
        """
        self._registry = registry
        self._filters: list[ICliProcessorFilter] = list(filters or [])
        self.max_table_rows = max_table_rows
        #: Executions per root command since start (``GET /commands/stats``).
        self.usage = CliCommandUsageTracker()
        #: The server's event bus: ``command:executed`` after every command
        #: (set by ``create_cli_server``).
        self.event_bus: ICliEventBus | None = None

    def record_usage(self, command: str, duration_ms: float, failed: bool) -> None:
        """Count one execution of the root command ``command`` (named as the
        registry resolves it; unknown commands under their own name)."""
        name = (command or "").strip()
        if not name:
            return
        processor = self._registry.find_processor(name, None)
        self.usage.record(
            processor.command if processor is not None else name.split()[0],
            known=processor is not None,
            duration_ms=duration_ms,
            failed=failed,
        )

    async def notify_executed(
        self, command: str, duration_ms: float, failed: bool, user_id: str | None = None,
    ) -> None:
        """Publish ``command:executed`` for the root command ``command``: the
        processor's name only (never arguments or input), so unknown commands
        are not published.  ``user_id`` defaults to the current caller."""
        bus = self.event_bus
        name = (command or "").strip()
        if bus is None or not name:
            return
        processor = self._registry.find_processor(name, None)
        if processor is None:
            return
        data: dict[str, Any] = {
            "command": processor.command,
            "success": not failed,
            "durationMs": round(duration_ms),
        }
        user_id = user_id or command_user_id.get()
        if user_id:
            data["userId"] = user_id
        await bus.publish("command:executed", data, CliEventAudience(permission=AUDIT_READ))

    def add_filter(self, filter_: ICliProcessorFilter) -> None:
        """Register an additional processor filter at runtime (once: adding
        the same filter again does nothing).

        Args:
            filter_: The filter to add.
        """
        if filter_ not in self._filters:
            self._filters.append(filter_)

    def is_blocked(self, processor: ICliCommandProcessor) -> bool:
        """Return True if any filter blocks this processor."""
        return any(not f.is_allowed(processor) for f in self._filters)

    async def execute_async(
        self,
        command: CliProcessCommand,
        cancellation_event: asyncio.Event | None = None,
        *,
        output_version: int = 1,
        sessions: bool = False,
    ) -> CliServerResponse:
        started = time.perf_counter()
        failed = True
        try:
            response = await self._execute(command, cancellation_event, output_version, sessions)
            failed = response.exit_code != 0
            return response
        finally:
            duration_ms = (time.perf_counter() - started) * 1000
            self.record_usage(command.command, duration_ms, failed)
            await self.notify_executed(command.command, duration_ms, failed)

    async def _execute(
        self,
        command: CliProcessCommand,
        cancellation_event: asyncio.Event | None = None,
        output_version: int = 1,
        sessions: bool = False,
    ) -> CliServerResponse:
        chain = command.chain_commands if command.chain_commands else None
        full_command = (
            f"{command.command} {' '.join(chain)}" if chain else command.command
        )

        logger.info("Executing command: %s", full_command)

        processor = self._registry.find_processor(command.command, chain)

        if processor is None:
            logger.warning("Unknown command: %s", full_command)
            return CliServerResponse(
                exitCode=1,
                outputs=[
                    CliServerTextOutput(
                        value=f"Unknown command: {command.command}",
                        style="error",
                    )
                ],
            )

        if self.is_blocked(processor):
            logger.warning(
                "Command blocked by filter (plugin disabled): %s", full_command
            )
            return CliServerResponse(
                exitCode=1,
                outputs=[
                    CliServerTextOutput(
                        value=f"Command '{command.command}' is currently disabled.",
                        style="error",
                    )
                ],
            )

        if has_output_method(processor):
            return await self._execute_output(processor, command, full_command, output_version, sessions, cancellation_event)

        try:
            structured = await processor.handle_structured_async(command, cancellation_event)
            if structured is not processor._STRUCTURED_NOT_IMPLEMENTED:
                logger.info("Command completed (structured): %s", full_command)
                return apply_response_limits(structured, self.max_table_rows)
            result = await processor.handle_async(command, cancellation_event)
            if isinstance(result, CliCommandRefusal):
                logger.warning("Command refused: %s (%s)", full_command, result)
                return CliServerResponse(
                    exitCode=1,
                    outputs=[CliServerTextOutput(value=str(result), style="error")],
                )
            logger.info("Command completed: %s", full_command)
            return CliServerResponse(
                exitCode=0,
                outputs=[CliServerTextOutput(value=result)],
            )
        except Exception as exc:
            logger.error("Command failed: %s — %s", full_command, exc, exc_info=True)
            return CliServerResponse(
                exitCode=1,
                outputs=[
                    CliServerTextOutput(
                        value=f"Error executing command: {exc}",
                        style="error",
                    )
                ],
            )

    async def _execute_output(
        self,
        processor: ICliCommandProcessor,
        command: CliProcessCommand,
        full_command: str,
        output_version: int,
        sessions: bool = False,
        cancellation_event: asyncio.Event | None = None,
    ) -> CliServerResponse:
        """Runs ``handle_output`` and collects its blocks (the last version of
        each id; v1 blocks for a v1 caller)."""
        out = CliCollectingOutput(
            version=output_version, args=command.args, max_table_rows=self.max_table_rows,
            sessions=sessions,
        )
        try:
            exit_code = await run_output_method(processor, command, out, cancellation_event)
            logger.info("Command completed (output): %s", full_command)
            return CliServerResponse.model_construct(exit_code=exit_code, outputs=out.blocks)
        except (CliPromptUnavailableError, CliSessionUnavailableError) as exc:
            logger.warning("Command needs an answer: %s", full_command)
            out.error(str(exc))
            return CliServerResponse.model_construct(exit_code=1, outputs=out.blocks)
        except Exception as exc:
            logger.error("Command failed: %s — %s", full_command, exc, exc_info=True)
            return CliServerResponse(
                exitCode=1,
                outputs=[CliServerTextOutput(value=f"Error executing command: {exc}", style="error")],
            )
