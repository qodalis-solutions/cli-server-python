"""The exec WebSocket (``/ws/v1/qcli/docker/exec?host=&container=&cmd=&user=&cols=&rows=&ticket=``, also
``/ws/qcli/docker/exec``): an interactive session with a TTY.  The messages are those of ``/ws/v1/qcli/shell``: the client
sends ``{"type": "stdin", "data"}`` and ``{"type": "resize", "cols", "rows"}``; the server ``{"type": "ready", "shell", "os"}``,
``{"type": "stdout", "data"}``, ``{"type": "exit", "code"}`` and ``{"type": "error", "message"}``.

A browser cannot read the status of a refused upgrade, so once the caller is signed in (the server closes the socket with
4401 otherwise, as for the shell socket) and has ``docker:exec`` (4403 ``forbidden``) every refusal (an unknown host or
container, a hidden or protected container, read-only mode, a container that is not running, an unreachable engine) is one
``{"type": "error", "message"}`` with the REST error's text, then a normal close (1000).  Closing the socket ends the session."""

from __future__ import annotations

import asyncio
import codecs
import json
from typing import Any, Callable, Optional

from starlette.websockets import WebSocket, WebSocketDisconnect

from qodalis_cli_server_abstractions import split_shell_words

from .controller import DOCKER_EXEC, caller_from_auth, scope_auth
from .service import DockerService

EXEC_SOCKET_PATH = "/ws/v1/qcli/docker/exec"
EXEC_SOCKET_PATH_UNVERSIONED = "/ws/qcli/docker/exec"


UNSUPERVISED_TEXT = "the exec session cannot be supervised on this server (update the users plugin)"
#: Frames of the client waiting to be written to the exec: more make the reader stop taking frames.
INBOX_FRAMES = 256


async def _watch_access(websocket: WebSocket, users: Any, auth: Any, interval: Optional[float], on_end: Callable[[], None]) -> None:
    """Closes the socket (4401) when the session ended or its user lost ``docker:exec``; checks on every change of
    sessions, users and groups and every ``interval`` seconds."""
    seconds = interval if interval is not None else getattr(users, "external_socket_check_interval", 30.0)
    seconds = min(max(float(seconds), 0.01), 60.0)
    loop = asyncio.get_running_loop()
    changed = asyncio.Event()

    def listener() -> None:
        try:
            loop.call_soon_threadsafe(changed.set)
        except RuntimeError:
            pass  # loop closed

    add, remove = getattr(users, "add_change_listener", None), getattr(users, "remove_change_listener", None)
    if callable(add):
        add(listener)
    try:
        while True:
            try:
                await asyncio.wait_for(changed.wait(), seconds)
            except (asyncio.TimeoutError, TimeoutError):
                pass
            changed.clear()
            try:
                state = await users.socket_access_state(auth, DOCKER_EXEC)
            except Exception:  # noqa: BLE001 - a failing check ends the session like the shell socket's
                state = False
            if state is True:
                continue
            on_end()  # the whole session ends: the exec stream, the pumps and the socket
            try:
                await websocket.close(code=4401, reason=state if isinstance(state, str) else SESSION_ENDED)
            except Exception:  # noqa: BLE001 - already gone
                pass
            return
    finally:
        if callable(remove):
            remove(listener)


def _dimension(value: Any, fallback: int) -> int:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return fallback
    return int(n) if n.is_integer() and 1 <= n <= 1000 else fallback


PERMISSION_REMOVED = "permission removed"
SESSION_ENDED = "session ended"


def create_exec_handler(
    service: DockerService, access: Optional[Callable[[], Any]] = None, check_interval: Optional[float] = None,
) -> Any:
    """The handler of the exec WebSocket (``await handler(websocket)``).

    ``access()`` returns the auth plugin of a protected server (``socket_access_state``/``add_change_listener``), if any:
    an open session ends with close 4401 ``permission removed`` when its user loses ``docker:exec`` and 4401
    ``session ended`` when the session ends (logout, revoke, expiry, user disabled or deleted), re-checked on every change
    and every ``check_interval`` seconds (default 30, at most 60), like the server's shell socket."""

    async def handler(websocket: WebSocket) -> None:
        await websocket.accept()
        auth = scope_auth(websocket)
        if auth is not None:
            can = getattr(auth, "can", None)
            if callable(can) and not can(DOCKER_EXEC):
                await websocket.close(code=4403, reason="forbidden")
                return

        monitor: Optional["asyncio.Future[None]"] = None
        users = access() if (access is not None and auth is not None) else None
        # a signed-in session that cannot be supervised would outlive its sign-out: refused (fail closed)
        unsupervised = auth is not None and not (users is not None and callable(getattr(users, "socket_access_state", None)))
        state: dict[str, Any] = {"closed": False, "upgrade": None}
        # the reader's queue is bounded: while the container does not read, no more frames are taken
        inbox: "asyncio.Queue[Optional[dict[str, Any]]]" = asyncio.Queue(maxsize=INBOX_FRAMES)

        def end_session() -> None:
            """Ends everything of the session: no more frames, the pumps wake, the exec stream closes."""
            state["closed"] = True
            try:
                inbox.put_nowait(None)
            except asyncio.QueueFull:
                pass
            if state["upgrade"] is not None:
                state["upgrade"].close()

        if not unsupervised and users is not None:
            monitor = asyncio.ensure_future(_watch_access(websocket, users, auth, check_interval, end_session))

        async def send(message: dict[str, Any]) -> None:
            try:
                await websocket.send_text(json.dumps(message, ensure_ascii=False))
            except Exception:  # noqa: BLE001 - the client is gone
                pass

        async def refuse(text: str) -> None:
            await send({"type": "error", "message": text})
            try:
                await websocket.close(code=1000, reason="error")
            except Exception:  # noqa: BLE001
                pass

        # The reader comes first: a client that leaves while the session starts must not leave the exec attached

        async def read_client() -> None:
            while True:
                try:
                    raw = await websocket.receive_text()
                except (WebSocketDisconnect, RuntimeError):
                    end_session()
                    return
                try:
                    message = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(message, dict):
                    await inbox.put(message)

        reader = asyncio.ensure_future(read_client())
        upgrade: Optional[Any] = None
        try:
            caller = caller_from_auth(auth)
            try:
                service.assert_same_site(caller, websocket.headers.get("origin"), websocket.headers.get("host"))
            except Exception as err:  # noqa: BLE001 - a foreign page cannot drive the plugin
                await websocket.close(code=4403, reason=getattr(err, "message", None) or service.CROSS_SITE_TEXT)
                return
            try:
                service.assert_caller(caller)
            except Exception:  # noqa: BLE001 - the sign-in rule
                await websocket.close(code=4401, reason="login required")
                return
            if unsupervised:
                return await refuse(UNSUPERVISED_TEXT)
            params = websocket.query_params
            container = params.get("container")
            if not container:
                return await refuse("container is required")
            try:
                cmd = params.get("cmd")
                session = await service.prepare_exec_session(
                    params.get("host") or None, container, command=split_shell_words(cmd) if cmd else None, user=params.get("user") or None, caller=caller,
                )
            except Exception as err:  # noqa: BLE001 - every refusal is the REST error's text
                return await refuse(getattr(err, "message", None) or str(err))
            if state["closed"]:
                return
            try:
                started, resize, exit_code = await service.start_exec_session(
                    session, cols=_dimension(params.get("cols"), 80), rows=_dimension(params.get("rows"), 24), caller=caller,
                )
            except Exception as err:  # noqa: BLE001
                return await refuse(getattr(err, "message", None) or str(err))
            upgrade = started
            state["upgrade"] = started
            if state["closed"]:
                return

            await send({"type": "ready", "shell": session["command"][0] if params.get("cmd") else "sh", "os": "linux"})
            decoder = codecs.getincrementaldecoder("utf-8")("replace")

            async def pump_engine() -> None:
                while True:
                    data = await started.read()
                    if not data:
                        return
                    text = decoder.decode(data)
                    if text:
                        await send({"type": "stdout", "data": text})

            async def pump_client() -> None:
                while True:
                    if state["closed"] and inbox.empty():
                        return
                    message = await inbox.get()
                    if message is None or state["closed"]:
                        return
                    if message.get("type") == "stdin" and isinstance(message.get("data"), str):
                        started.write(message["data"].encode("utf-8"))
                        await started.drain()
                    elif message.get("type") == "resize":
                        await resize(_dimension(message.get("cols"), 80), _dimension(message.get("rows"), 24))

            engine_task = asyncio.ensure_future(pump_engine())
            client_task = asyncio.ensure_future(pump_client())
            try:
                await asyncio.wait({engine_task, client_task}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in (engine_task, client_task):
                    if not task.done():
                        task.cancel()
                started.close()
                await asyncio.gather(engine_task, client_task, return_exceptions=True)
            if not state["closed"]:
                # The exit message carries the exec's real exit code (read once the engine reports it finished)
                await send({"type": "exit", "code": await exit_code()})
                try:
                    await websocket.close(code=1000, reason="exit")
                except Exception:  # noqa: BLE001
                    pass
        finally:
            if upgrade is not None:
                upgrade.close()
            reader.cancel()
            if monitor is not None:
                monitor.cancel()
            await asyncio.gather(reader, *([monitor] if monitor is not None else []), return_exceptions=True)

    return handler
