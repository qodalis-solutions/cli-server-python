from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import platform
import time
from typing import Any, Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from ..abstractions import ICliCommandProcessor, command_matches
from ..abstractions.cli_process_command import CliProcessCommand
from qodalis_cli_server_abstractions import (
    OUTPUT_VERSION,
    CliPromptUnavailableError,
    CliSessionUnavailableError,
    CliStreamingOutput,
    has_output_method,
    is_stream_capable,
    run_output_method,
)
from ..models import CliServerCommandDescriptor, CliServerCommandParameterDescriptorDto, CliServerResponse
from ..services.cli_command_executor_service import (
    ICliCommandExecutorService,
    caller_user_id,
    command_auth,
    command_origin,
    request_origin,
    command_user_id,
    executing_as,
)
from ..services.cli_command_registry import ICliCommandRegistry
from ..services.cli_output_limits import DEFAULT_MAX_TABLE_ROWS, apply_output_limits
from ..services.cli_prompt_streams import CliPromptStreams
from ..paging import matches, parse_page, slice_page
from ..security import get_auth_context, missing_processor_permissions
from ..version import server_version

logger = logging.getLogger(__name__)


async def _set_when_client_goes_away(request: Request, event: asyncio.Event) -> None:
    """Sets ``event`` when the client disconnects.  Start it once the request body has been read (a plain handler is not
    cancelled when the client goes away, so a command that waits on something slow, a database for one, never learns
    it); stop it before the response is returned.  What is read here is what the ASGI server sends after the body: the
    disconnect."""
    try:
        while True:
            message = await request.receive()
            if message.get("type") == "http.disconnect":
                event.set()
                return
    except Exception:  # noqa: BLE001 - the connection is gone either way
        event.set()


class ExecuteRequest(BaseModel):
    """Request body for the v1 command execution endpoint."""

    command: str = ""
    raw_command: str = Field(alias="rawCommand", default="")
    value: str | None = None
    args: dict[str, Any] = Field(default_factory=dict)
    chain_commands: list[str] = Field(alias="chainCommands", default_factory=list)
    data: Any = None
    # Positional arguments split like a shell (quotes removed, flags excluded);
    # absent from older browsers, see ``get_positionals``.
    positionals: list[str] | None = None
    # Output v2: the highest output version the client renders (missing = 1)
    # and whether it answers prompts (``/execute/stream`` only).
    output_version: int | None = Field(alias="outputVersion", default=None)
    interactive: bool | None = None
    # The client can open interactive sessions (output v2 ``session`` blocks).
    sessions: bool | None = None

    model_config = {"populate_by_name": True}




def _map_to_descriptor(processor: ICliCommandProcessor) -> dict[str, Any]:
    """Convert a command processor into a JSON-serialisable descriptor dict."""
    params = None
    if processor.parameters:
        params = [
            CliServerCommandParameterDescriptorDto(
                name=p.name,
                description=p.description,
                required=p.required,
                type=p.type,
                aliases=p.aliases,
                defaultValue=p.default_value,
                allowedValues=list(getattr(p, "allowed_values", None) or []) or None,
                examples=list(getattr(p, "examples", None) or []) or None,
            ).model_dump(by_alias=True, exclude_none=True)
            for p in processor.parameters
        ]

    subs = None
    if processor.processors:
        subs = [_map_to_descriptor(p) for p in processor.processors]

    desc = CliServerCommandDescriptor(
        command=processor.command,
        description=processor.description,
        version=processor.version,
        parameters=params if params else None,
        processors=subs if subs else None,
        aliases=list(getattr(processor, "aliases", None) or []) or None,
        examples=[
            {"command": e.command, **({"description": e.description} if e.description else {})}
            for e in (getattr(processor, "examples", None) or [])
        ] or None,
        documentation=getattr(processor, "documentation", None) or None,
        module=getattr(processor, "module", None) or None,
        icon=getattr(processor, "icon", None) or None,
        allowUnlistedCommands=processor.allow_unlisted_commands,
        valueRequired=processor.value_required,
        author={"name": processor.author.name, "email": processor.author.email},
        requiredPermissions=list(getattr(processor, "required_permissions", None) or []) or None,
    )
    return desc.model_dump(by_alias=True, exclude_none=True)


def _chain_processors(root: ICliCommandProcessor | None, chain: list[str]) -> list[ICliCommandProcessor]:
    """The sub-processors along ``chain`` below ``root`` (each one's
    ``required_permissions`` applies to everything beneath it)."""
    out: list[ICliCommandProcessor] = []
    current = root
    for name in chain or []:
        if current is None or not isinstance(name, str):
            break
        subs = current.processors or []
        current = next((p for p in subs if p.command.lower() == name.lower()), None) or next(
            (p for p in subs if command_matches(p, name)), None,
        )
        if current is not None:
            out.append(current)
    return out


def _permission_denied(registry: ICliCommandRegistry, request: Request, command: str, chain: list[str]) -> JSONResponse | None:
    """403 response when the caller lacks a processor's declared permissions."""
    ctx = get_auth_context(request)
    if ctx is None:
        return None
    root = registry.find_processor(command, None)
    resolved = registry.find_processor(command, list(chain) if chain else None)
    missing = missing_processor_permissions(ctx, root, *_chain_processors(root, chain), resolved)
    if missing:
        return JSONResponse(status_code=403, content={"error": f"missing permission: {', '.join(missing)}"})
    return None


def create_cli_router(
    registry: ICliCommandRegistry,
    executor: ICliCommandExecutorService,
    *,
    enable_shell: bool = False,
    shell_auth: Callable[[], str | None] | None = None,
    extra_capabilities: Callable[[], dict[str, Any]] | None = None,
    max_table_rows: int | None = None,
    prompt_streams: CliPromptStreams | None = None,
) -> APIRouter:
    """Create a FastAPI router for the v1 CLI API.

    Args:
        registry: The command registry to query for available processors.
        executor: The executor service used to run commands.
        max_table_rows: Row cap for unpaged tables emitted by stream
            processors (0 = no limit); defaults to the executor's.
        prompt_streams: The interactive streams (prompt timeout); a new
            registry with the default timeout when not given.

    Returns:
        A configured ``APIRouter``.
    """
    router = APIRouter()
    if max_table_rows is None:
        max_table_rows = getattr(executor, "max_table_rows", DEFAULT_MAX_TABLE_ROWS)
    prompts = prompt_streams if prompt_streams is not None else CliPromptStreams()

    @router.get("/version")
    async def get_version() -> dict[str, str]:
        return {"version": server_version()}

    @router.get("/capabilities")
    async def get_capabilities() -> dict[str, Any]:
        detected_os = (
            "darwin" if platform.system() == "Darwin"
            else "win32" if platform.system() == "Windows"
            else "linux"
        )

        shell = "powershell" if platform.system() == "Windows" else "bash"
        shell_path = (
            "C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe"
            if platform.system() == "Windows"
            else "/bin/bash"
        )

        capabilities: dict[str, Any] = {
            "shell": enable_shell,
            "os": detected_os,
            "shellPath": shell_path,
            "version": server_version(),
            "streaming": True,
            "outputVersion": OUTPUT_VERSION,
            "prompts": True,
            "sessions": True,
        }
        if enable_shell:
            # users | token | custom | anonymous | locked (Appendix C1)
            capabilities["shellAuth"] = (shell_auth() if shell_auth else None) or "locked"
        if extra_capabilities:
            capabilities.update(extra_capabilities())
        return capabilities

    @router.get("/commands")
    async def get_commands(request: Request) -> Any:
        # A command added by a module is listed under the module's name unless it names a module itself
        module_of = getattr(registry, "module_of", None)
        descriptors = []
        for p in registry.processors:
            descriptor = _map_to_descriptor(p)
            module = descriptor.get("module") or (module_of(p) if module_of else None)
            if module:
                descriptor["module"] = module
            descriptors.append(descriptor)
        paging = parse_page(request.query_params)
        if paging is None:
            return descriptors
        q = request.query_params.get("q")
        rows = [
            d for d in descriptors
            if matches(q, d.get("command"), d.get("description"), d.get("module"), *(d.get("aliases") or []), *(d.get("requiredPermissions") or []))
        ]
        rows.sort(key=lambda d: (str(d.get("command", "")).lower(), str(d.get("command", ""))))
        return slice_page(rows, *paging)

    @router.get("/commands/stats")
    async def get_command_stats() -> dict[str, Any]:
        """Executions per root command since the server started."""
        usage = getattr(executor, "usage", None)
        if usage is None:
            return {"since": None, "commands": []}
        return usage.snapshot()

    @router.post("/execute")
    async def execute_command(request: ExecuteRequest, http_request: Request) -> JSONResponse:
        denied = _permission_denied(registry, http_request, request.command, request.chain_commands)
        if denied is not None:
            return denied
        logger.debug("Executing command: %s", request.command)
        cmd = CliProcessCommand(
            command=request.command,
            raw_command=request.raw_command,
            value=request.value,
            args=request.args,
            chain_commands=request.chain_commands,
            data=request.data,
            positionals=request.positionals,
        )
        # Set when the client goes away: the command's cancellation (it was never given one)
        cancellation_event = asyncio.Event()
        watcher = asyncio.get_running_loop().create_task(_set_when_client_goes_away(http_request, cancellation_event))
        try:
            with executing_as(get_auth_context(http_request), request_origin(http_request)):
                result = await executor.execute_async(
                    cmd, cancellation_event=cancellation_event, output_version=request.output_version or 1,
                    sessions=request.sessions is True,
                )
        finally:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await watcher
        return JSONResponse(result.model_dump(by_alias=True, exclude_none=True))

    @router.post("/execute/stream/answer")
    async def answer_prompt(http_request: Request):
        # Any body that is not an answer to a waiting prompt is a 404, as on Node
        try:
            body = await http_request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict) or not isinstance(body.get("streamId"), str) or not isinstance(body.get("id"), str):
            return JSONResponse(status_code=404, content={"error": "unknown or finished stream"})
        caller = caller_user_id(get_auth_context(http_request))
        answer: dict[str, Any] = (
            {"cancelled": True} if body.get("cancelled") is True or "value" not in body else {"value": body["value"]}
        )
        problem = prompts.answer(body["streamId"], body["id"], caller, answer)
        if problem is not None:
            return JSONResponse(status_code=404, content={"error": problem})
        return Response(status_code=204)

    @router.post("/execute/stream")
    async def execute_stream(request: ExecuteRequest, http_request: Request):
        denied = _permission_denied(registry, http_request, request.command, request.chain_commands)
        if denied is not None:
            return denied
        command = CliProcessCommand(
            command=request.command,
            raw_command=request.raw_command,
            value=request.value,
            args=request.args,
            chain_commands=request.chain_commands,
            data=request.data,
            positionals=request.positionals,
        )

        cancellation_event = asyncio.Event()
        caller_auth = get_auth_context(http_request)
        user_id = caller_user_id(caller_auth)

        async def event_generator():
            # The generator runs in the response's own task: the executor
            # reads the caller from there.
            command_user_id.set(user_id)
            command_auth.set(caller_auth)
            command_origin.set(request_origin(http_request))
            def sse_event(event_type: str, data: dict) -> str:
                data_text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
                return f"event: {event_type}\ndata: {data_text}\n\n"

            started = time.perf_counter()
            # Counted here unless the executor runs (and counts) the command:
            # None = not counted here, else whether it failed.
            usage_failed: bool | None = True
            try:
                processor = registry.find_processor(
                    command.command,
                    list(command.chain_commands) if command.chain_commands else None,
                )

                if processor is None:
                    yield sse_event("error", {"message": f"Unknown command: {command.command}"})
                    return

                if executor.is_blocked(processor):
                    blocked_msg = f"Command '{command.command}' is currently disabled."
                    yield sse_event("error", {"message": blocked_msg})
                    return

                if has_output_method(processor):
                    # A client that goes away counts as an execution, not a failure.
                    usage_failed = False
                    out_queue: asyncio.Queue[tuple[str, dict] | None] = asyncio.Queue()
                    stream = prompts.open(user_id) if request.interactive is True else None

                    def send_block(block: dict) -> None:
                        out_queue.put_nowait(("output", block))

                    async def ask(prompt: dict[str, Any]) -> Any:
                        assert stream is not None
                        return await prompts.ask(stream, prompt, lambda data: out_queue.put_nowait(("prompt", data)))

                    out = CliStreamingOutput(
                        send_block,
                        version=request.output_version or 1,
                        interactive=stream is not None,
                        args=command.args,
                        prompt_handler=ask if stream is not None else None,
                        max_table_rows=max_table_rows,
                        sessions=request.sessions is True,
                    )

                    async def run_output() -> int:
                        try:
                            return await run_output_method(processor, command, out, cancellation_event)
                        finally:
                            out_queue.put_nowait(None)

                    output_task = asyncio.ensure_future(run_output())
                    try:
                        while True:
                            item = await out_queue.get()
                            if item is None:
                                break
                            yield sse_event(*item)
                        try:
                            exit_code = output_task.result()
                        except (CliPromptUnavailableError, CliSessionUnavailableError) as exc:
                            yield sse_event("output", {"type": "text", "value": str(exc), "style": "error"})
                            exit_code = 1
                        except Exception as exc:
                            usage_failed = True
                            yield sse_event("error", {"message": f"Error executing command: {exc}"})
                            return
                        usage_failed = exit_code != 0
                    finally:
                        if not output_task.done():
                            # The client went away: tell the command, then stop it
                            cancellation_event.set()
                            output_task.cancel()
                        if stream is not None:
                            prompts.close(stream.id)
                elif is_stream_capable(processor):
                    # A client that goes away counts as an execution, not a failure.
                    usage_failed = False
                    queue: asyncio.Queue[str | None] = asyncio.Queue()

                    def emit_to_queue(output: dict) -> None:
                        if not cancellation_event.is_set():
                            queue.put_nowait(sse_event("output", apply_output_limits(output, max_table_rows)))

                    task = asyncio.ensure_future(
                        processor.handle_stream_async(command, emit_to_queue, cancellation_event)
                    )
                    while not task.done() or not queue.empty():
                        if cancellation_event.is_set():
                            task.cancel()
                            break
                        try:
                            chunk = queue.get_nowait()
                            yield chunk
                        except asyncio.QueueEmpty:
                            await asyncio.sleep(0)
                    if not cancellation_event.is_set():
                        try:
                            exit_code = task.result()
                        except Exception as exc:
                            usage_failed = True
                            yield sse_event("error", {"message": f"Error executing command: {exc}"})
                            return
                        usage_failed = exit_code not in (0, None)
                    else:
                        logger.debug("Stream cancelled for command: %s", command.command)
                        return
                else:
                    usage_failed = None
                    response = await executor.execute_async(
                        command, cancellation_event, output_version=request.output_version or 1,
                        sessions=request.sessions is True,
                    )
                    for output in response.outputs:
                        yield sse_event("output", output if isinstance(output, dict)
                                        else output.model_dump(by_alias=True, exclude_none=True))
                    exit_code = response.exit_code

                yield sse_event("done", {"exitCode": exit_code})
            except asyncio.CancelledError:
                logger.debug("Stream cancelled for command: %s", command.command)
            except Exception as exc:
                if usage_failed is not None:
                    usage_failed = True
                yield sse_event("error", {"message": f"Error executing command: {exc}"})
            finally:
                duration_ms = (time.perf_counter() - started) * 1000
                record = getattr(executor, "record_usage", None)
                if usage_failed is not None and callable(record):
                    record(command.command, duration_ms, usage_failed)
                notify = getattr(executor, "notify_executed", None)
                if usage_failed is not None and callable(notify):
                    await notify(command.command, duration_ms, usage_failed, user_id)

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    return router
