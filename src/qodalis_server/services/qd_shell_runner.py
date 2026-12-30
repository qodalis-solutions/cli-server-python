"""``QdShellRunner``: runs one shell command without a terminal, for the tools ``shell_run``, ``shell_start``, ``shell_read`` and ``shell_stop``.

``asyncio.create_subprocess_exec`` of the configured shell with ``-c`` (no PTY), the minimal environment of the shell options, stdout and stderr
in one ring, the whole process tree killed on timeout, abort, stop or shutdown.  It takes a caller, not a request, so it exists only in the shell's
``users`` mode (the caller needs ``shell:execute``) and ``anonymous`` mode.  A running command counts against ``max_sessions_per_user`` and
``max_sessions`` together with the interactive sessions.  Ported from the Node ``qd-shell-runner.ts``.
"""

from __future__ import annotations

import asyncio
import codecs
import logging
import os
import re
import secrets
import signal
from dataclasses import dataclass, field
from typing import Any, Callable

from qodalis_server_abstractions.config import has_qd_permission
from qodalis_server_abstractions.qd_caller import QdCaller, QdToolOrigin, get_qd_tool_origin, qd_tool_origin

from ..shell_security import MODE_ANONYMOUS, MODE_USERS, SHELL_PERMISSION, QdShellOptions
from .qd_shell_session_manager import (
    QdShellSessionManager,
    _collect_targets,
    _marked_pids,
    _signal_group,
    _signal_pid,
)

logger = logging.getLogger(__name__)

#: What the runner returns and keeps of one command's output: the first and the last part, 256 KiB at most.
SHELL_OUTPUT_LIMIT = 256 * 1024
#: Longest the omission marker can be; kept out of the budget so the whole output stays within :data:`SHELL_OUTPUT_LIMIT`.
_MARKER_RESERVE = 128
_PART_LIMIT = (SHELL_OUTPUT_LIMIT - _MARKER_RESERVE) // 2
#: A command run without a timeout ends after this long (seconds).
SHELL_DEFAULT_TIMEOUT = 60.0
#: A background command ends after this long when the shell has no ``max_duration`` (seconds).
SHELL_BACKGROUND_DEFAULT = 60.0 * 60
#: A finished background command can be read this long after it ended (seconds).
SHELL_FINISHED_KEEP = 10.0 * 60
#: At most this many finished background commands are kept; the oldest go first.
SHELL_FINISHED_KEEP_COUNT = 50
#: After the shell exits, wait this long for the pipes to close (a child it left running may hold them).
_PIPE_CLOSE_WAIT = 0.2

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

AuditFn = Callable[[], Any]


class QdShellRunError(Exception):
    """A refused or failed shell request; ``code`` is stable (``unavailable``, ``permission_denied``, ``too_many_sessions``, ``invalid_cwd``,
    ``not_found``, ``spawn_failed``), the message says why."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class ShellRunRequest:
    command: str
    #: Relative to the shell's working directory; must be an existing directory.
    cwd: str | None = None
    #: Seconds; default 60, capped by the shell's ``max_duration``.
    timeout: float | None = None


@dataclass
class ShellRunResult:
    #: ``None`` when the command was killed (timeout, abort, shutdown) or did not start.
    exit_code: int | None
    #: stdout and stderr in the order they arrived: UTF-8, no control characters, at most 256 KiB (the first and last parts).
    output: str
    truncated: bool
    timed_out: bool


# ------------------------------------------------------------------ output


def sanitize(text: str) -> str:
    """Text that is safe in JSON, a database and a prompt: ANSI sequences gone, other control characters replaced."""
    return _CONTROL.sub("\ufffd", _ANSI.sub("", text))


def _trim_incomplete_end(buf: bytes) -> bytes:
    """Drops an incomplete UTF-8 character at the end of ``buf``."""
    for back in range(1, min(3, len(buf)) + 1):
        byte = buf[len(buf) - back]
        if (byte & 0xC0) == 0x80:
            continue  # a continuation byte: look further back
        need = 4 if byte >= 0xF0 else 3 if byte >= 0xE0 else 2 if byte >= 0xC0 else 1
        return buf[: len(buf) - back] if need > back else buf
    return buf


def _trim_leading_continuation(buf: bytes) -> bytes:
    """Drops continuation bytes at the start of ``buf`` (the rest of a character cut off before it)."""
    i = 0
    while i < len(buf) and i < 3 and (buf[i] & 0xC0) == 0x80:
        i += 1
    return buf[i:]


class OutputRing:
    """The output of one command: the first and the last ``_PART_LIMIT`` bytes of the sanitized stream, the middle dropped.  Offsets count bytes of
    the sanitized stream, so a reader can ask for what is new since the last ``next``."""

    def __init__(self) -> None:
        self._head = bytearray()
        self._tail: list[bytes] = []
        self._tail_length = 0
        self._total = 0
        # Each stream has its own decoder, so a character split across two chunks is kept whole
        self._decoders = [codecs.getincrementaldecoder("utf-8")("replace"), codecs.getincrementaldecoder("utf-8")("replace")]

    def write(self, chunk: bytes, source: int) -> None:
        """``source`` 0 is stdout, 1 stderr."""
        text = sanitize(self._decoders[source].decode(chunk))
        if text:
            self._push(text.encode("utf-8"))

    def end(self) -> None:
        """Flushes what the decoders hold back (an incomplete character at the end of a stream)."""
        for decoder in self._decoders:
            text = sanitize(decoder.decode(b"", final=True))
            if text:
                self._push(text.encode("utf-8"))

    @property
    def length(self) -> int:
        return self._total

    @property
    def omitted(self) -> int:
        return self._total - len(self._head) - self._tail_length

    def _push(self, buf: bytes) -> None:
        self._total += len(buf)
        rest = buf
        if len(self._head) < _PART_LIMIT:
            n = min(_PART_LIMIT - len(self._head), len(rest))
            self._head += rest[:n]
            rest = rest[n:]
        if rest:
            self._tail.append(rest)
            self._tail_length += len(rest)
            if self._tail_length > _PART_LIMIT * 2:
                self._compact()

    def _compact(self) -> None:
        if self._tail_length <= _PART_LIMIT:
            return
        kept = b"".join(self._tail)[-_PART_LIMIT:]
        self._tail = [kept]
        self._tail_length = len(kept)

    def read(self, after: int = 0) -> tuple[str, int, bool]:
        """``(output, next, truncated)``: the text from byte offset ``after`` of the stream on, and the offset to ask for next time."""
        self._compact()
        start = int(after) if isinstance(after, (int, float)) and after > 0 else 0
        tail = b"".join(self._tail)
        tail_start = self._total - len(tail)
        head_length = len(self._head)
        parts: list[str] = []
        gapped = self.omitted > 0
        if start < head_length:
            piece = bytes(self._head[start:head_length])
            if start > 0:
                piece = _trim_leading_continuation(piece)
            if gapped:
                piece = _trim_incomplete_end(piece)
            parts.append(piece.decode("utf-8", "replace"))
        if gapped and start < tail_start:
            parts.append(f"\n[... {tail_start - max(start, head_length)} bytes omitted ...]\n")
        if start < self._total and tail:
            piece = tail[max(0, start - tail_start):]
            if start > tail_start or gapped:
                piece = _trim_leading_continuation(piece)
            parts.append(piece.decode("utf-8", "replace"))
        return "".join(parts), self._total, gapped


# -------------------------------------------------------------------- jobs


@dataclass
class _Job:
    id: str
    owner_key: str
    owner: QdCaller
    #: The origin of the tool call that started it, for the audit entries written later.
    origin: QdToolOrigin | None
    command: str
    cwd: str
    background: bool
    started: float
    shell_id: str
    ring: OutputRing = field(default_factory=OutputRing)
    process: asyncio.subprocess.Process | None = None
    running: bool = True
    exit_code: int | None = None
    timed_out: bool = False
    #: Ended by ``stop``, the abort signal or the shutdown (not by itself or by its timeout).
    killed: bool = False
    finished_at: float | None = None
    done: asyncio.Future | None = None
    exited: asyncio.Future | None = None
    tasks: list[asyncio.Task] = field(default_factory=list)
    handle: asyncio.TimerHandle | None = None


class QdShellRunner:
    """Runs shell commands for tools (see the module doc)."""

    def __init__(self, manager: QdShellSessionManager, audit: AuditFn | None = None, server_access: Callable[[], Any] | None = None) -> None:
        self._manager = manager
        #: Returns the server access check (``check(caller) -> bool``, the users plugin's ``server_access_permission``), or ``None`` without one.
        self._server_access = server_access
        #: Returns the audit sink (an async function taking an ``AuditEntry``), or ``None``.
        self._audit = audit
        self._jobs: dict[str, _Job] = {}
        self._next_id = 1
        # The server stops (or restarts): nothing the runner started outlives it
        manager.on_dispose(self._kill_all)
        # A terminal that opens counts the running commands too
        manager.set_usage(self._usage)

    def _usage(self, limit_key: str) -> tuple[int, int]:
        for_key = total = 0
        for job in self._jobs.values():
            if not job.running:
                continue
            total += 1
            if self._manager.access_mode == MODE_USERS and limit_key == job.owner_key:
                for_key += 1
        return for_key, total

    def available(self) -> bool:
        """True when the shell is enabled and decides by the caller alone: ``users`` mode (and no ``token`` or ``authorize`` check on top, which
        need a request) or ``anonymous`` mode.  Never in ``token``, ``custom`` and ``locked`` mode."""
        if not self._manager.enabled or os.name != "posix":
            return False
        if self._manager.access_mode not in (MODE_USERS, MODE_ANONYMOUS):
            return False
        options: QdShellOptions = self._manager.options
        return not options.token and options.authorize is None

    # ------------------------------------------------------------ public API

    async def run(self, request: ShellRunRequest, caller: QdCaller, signal_event: asyncio.Event | None = None) -> ShellRunResult:
        """Runs a command to its end (or to the timeout, the abort, the shutdown) and returns what it printed."""
        if signal_event is not None and signal_event.is_set():
            self._assert_allowed(caller)
            return ShellRunResult(exit_code=None, output="", truncated=False, timed_out=False)
        job = await self._launch(request, caller, background=False)
        aborter: asyncio.Task | None = None
        if signal_event is not None:
            async def watch() -> None:
                await signal_event.wait()
                job.killed = True
                self._kill(job)

            aborter = asyncio.ensure_future(watch())
        try:
            assert job.done is not None
            await asyncio.shield(job.done)
        except asyncio.CancelledError:
            # The request went away: nothing it started stays behind
            job.killed = True
            self._kill_now(job)
            raise
        finally:
            if aborter is not None:
                aborter.cancel()
        self._jobs.pop(job.id, None)
        output, _, truncated = job.ring.read(0)
        return ShellRunResult(exit_code=job.exit_code, output=output, truncated=truncated, timed_out=job.timed_out)

    async def start(self, request: ShellRunRequest, caller: QdCaller) -> dict[str, str]:
        """Starts a command in the background; it ends by itself, at ``max_duration`` (default an hour), by :meth:`stop` or at shutdown."""
        job = await self._launch(request, caller, background=True)
        return {"id": job.id}

    def read(self, job_id: str, caller: QdCaller, after: int = 0) -> dict[str, Any]:
        """The output since byte offset ``after`` of a background command, the offset to continue from, and its state."""
        job = self._owned(job_id, caller)
        output, next_offset, _ = job.ring.read(after or 0)
        return {"output": output, "next": next_offset, "running": job.running, "exit_code": job.exit_code}

    async def stop(self, job_id: str, caller: QdCaller) -> None:
        """Kills a background command (its whole process tree) and waits until it has ended."""
        job = self._owned(job_id, caller)
        if not job.running:
            return
        await self._write("shell.stop", job, {"id": job.id, "command": job.command, "cwd": job.cwd})
        job.killed = True
        self._kill(job)
        assert job.done is not None
        await asyncio.shield(job.done)

    async def stop_started_by(self, origin: QdToolOrigin) -> int:
        """Kills the running background commands that tool calls with this origin started; the number of commands stopped."""
        jobs = [j for j in self._jobs.values() if j.running and j.background and j.origin == origin]
        for job in jobs:
            await self._write("shell.stop", job, {"id": job.id, "command": job.command, "cwd": job.cwd})
            job.killed = True
            self._kill(job)
        for job in jobs:
            assert job.done is not None
            await asyncio.shield(job.done)
        return len(jobs)

    def finished_count(self) -> int:
        """How many finished background commands are still readable."""
        return sum(1 for j in self._jobs.values() if not j.running)

    # ----------------------------------------------------------------- checks

    def _owner_key(self, caller: QdCaller) -> str:
        return f"user:{caller.user_id}" if self._manager.access_mode == MODE_USERS else "anonymous"

    def _assert_allowed(self, caller: QdCaller) -> None:
        """Raises unless the shell can run commands for this caller."""
        if not self.available():
            raise QdShellRunError("unavailable", "The shell is not available to tools on this server")
        if self._manager.access_mode != MODE_USERS:
            return
        check = self._server_access() if self._server_access is not None else None
        if (check is not None and not check(caller)) or not has_qd_permission(caller.permissions, SHELL_PERMISSION):
            raise QdShellRunError("permission_denied", f"Permission denied: {SHELL_PERMISSION} is required")

    def _assert_room(self, caller: QdCaller, owner_key: str) -> None:
        options: QdShellOptions = self._manager.options
        per_user = options.max_sessions_per_user
        total = options.max_sessions
        running = mine = 0
        for job in self._jobs.values():
            if not job.running:
                continue
            running += 1
            if job.owner_key == owner_key:
                mine += 1
        terminals = self._manager.active_sessions
        if self._manager.access_mode == MODE_USERS:
            mine += self._manager.count_for(owner_key)
        if (per_user and mine >= per_user) or (total and running + terminals >= total):
            raise QdShellRunError("too_many_sessions", "Too many shell sessions are running")

    def _resolve_cwd(self, requested: str | None) -> str:
        base = self._manager.options.cwd or os.path.expanduser("~")
        cwd = os.path.normpath(os.path.join(base, requested)) if requested else base
        if not os.path.isdir(cwd):
            raise QdShellRunError("invalid_cwd", f"The working directory does not exist: {cwd}")
        return cwd

    def _owned(self, job_id: str, caller: QdCaller) -> _Job:
        """The job of this id when the caller owns it; one that is not theirs answers like one that does not exist."""
        self._assert_allowed(caller)
        job = self._jobs.get(job_id)
        if job is None or not job.background or job.owner_key != self._owner_key(caller):
            raise QdShellRunError("not_found", f"No such background command: {job_id}")
        return job

    # ----------------------------------------------------------------- launch

    async def _launch(self, request: ShellRunRequest, caller: QdCaller, *, background: bool) -> _Job:
        self._assert_allowed(caller)
        command = request.command if isinstance(request.command, str) else ""
        if not command.strip():
            raise QdShellRunError("spawn_failed", "The command is empty")
        owner_key = self._owner_key(caller)
        self._assert_room(caller, owner_key)
        cwd = self._resolve_cwd(request.cwd)

        options: QdShellOptions = self._manager.options
        shell, args = self._manager._get_shell_info(command, options.shell)
        shell_id = secrets.token_hex(16)
        env = self._manager.build_env(shell, 80, 24, shell_id=shell_id)
        max_duration = options.max_duration if options.max_duration and options.max_duration > 0 else None
        if background:
            limit = max_duration or SHELL_BACKGROUND_DEFAULT
        else:
            asked = request.timeout if request.timeout and request.timeout > 0 else SHELL_DEFAULT_TIMEOUT
            limit = min(asked, max_duration) if max_duration else asked

        loop = asyncio.get_running_loop()
        job = _Job(
            id=f"cmd-{self._next_id}", owner_key=owner_key, owner=caller, origin=get_qd_tool_origin(), command=command, cwd=cwd,
            background=background, started=loop.time(), shell_id=shell_id,
        )
        self._next_id += 1
        try:
            process = await asyncio.create_subprocess_exec(
                shell, *args, cwd=cwd, env=env, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, start_new_session=True,
            )
        except (OSError, ValueError) as exc:
            logger.error("Shell command spawn failed: %s", exc)
            raise QdShellRunError("spawn_failed", "Failed to start the shell") from None
        job.process = process
        job.done = loop.create_future()
        job.exited = asyncio.ensure_future(process.wait())
        self._jobs[job.id] = job
        if background:
            await self._write("shell.start", job, {"id": job.id, "command": command, "cwd": cwd})
        job.tasks.append(asyncio.ensure_future(self._supervise(job, process)))
        job.handle = loop.call_later(limit, self._timed_out, job)
        return job

    def _timed_out(self, job: _Job) -> None:
        if job.running:
            job.timed_out = True
            self._kill(job)

    async def _drain(self, stream: asyncio.StreamReader | None, job: _Job, source: int) -> None:
        if stream is None:
            return
        try:
            while True:
                chunk = await stream.read(65536)
                if not chunk:
                    return
                job.ring.write(chunk, source)
        except (ConnectionError, OSError):
            return

    async def _supervise(self, job: _Job, process: asyncio.subprocess.Process) -> None:
        """Reads the pipes until the shell and its pipes are done, then settles the job (never raises)."""
        readers = [asyncio.ensure_future(self._drain(process.stdout, job, 0)), asyncio.ensure_future(self._drain(process.stderr, job, 1))]
        try:
            assert job.exited is not None
            code = await job.exited
            job.exit_code = code if code is not None and code >= 0 else None
            # The shell is gone: give the pipes a moment to close (a child it left running may hold them)
            _, pending = await asyncio.wait(readers, timeout=_PIPE_CLOSE_WAIT)
            closed = not pending
            for reader in pending:
                reader.cancel()
            if process.pid is not None:
                try:
                    # Whatever the shell left behind (a background job of its own, a daemon) dies with it: pipes still open mean something lives
                    if not closed or _marked_pids(job.shell_id):
                        await self._manager._terminate(process.pid, job.exited, job.shell_id)
                except Exception:  # noqa: BLE001 - best effort
                    logger.debug("Shell cleanup failed", exc_info=True)
        except asyncio.CancelledError:
            for reader in readers:
                reader.cancel()
            raise
        finally:
            job.ring.end()
            job.running = False
            job.finished_at = asyncio.get_running_loop().time()
            if job.handle is not None:
                job.handle.cancel()
            await self._write("shell.run", job, {
                "command": job.command, "cwd": job.cwd, "exitCode": job.exit_code, "timedOut": job.timed_out, "background": job.background,
                **({"killed": True} if job.killed else {}), "durationMs": int((job.finished_at - job.started) * 1000),
            })
            if job.background:
                self._retire(job)
            assert job.done is not None
            if not job.done.done():
                job.done.set_result(None)

    # ------------------------------------------------------------------- kill

    def _kill(self, job: _Job) -> None:
        """Terminates the command's whole tree (hang-up, terminate, then kill after a grace period)."""
        process = job.process
        if not job.running or process is None or process.pid is None:
            return
        task = asyncio.ensure_future(self._manager._terminate(process.pid, job.exited, job.shell_id))
        job.tasks.append(task)

    def _kill_now(self, job: _Job) -> None:
        """Kills the command's whole tree at once, without a grace period and without waiting (the server is going away)."""
        process = job.process
        if process is None or process.pid is None:
            return
        pid = process.pid
        try:
            targets = _collect_targets(pid, job.shell_id, include_tree=True)
        except Exception:  # noqa: BLE001 - the group still goes
            targets = set()
        _signal_group(pid, signal.SIGKILL)
        for target in targets:
            _signal_pid(target, signal.SIGKILL)

    def _kill_all(self) -> None:
        for job in list(self._jobs.values()):
            if job.running:
                job.killed = True
                self._kill_now(job)

    def _retire(self, job: _Job) -> None:
        """Keeps a finished background command readable for a while, and no more than a fixed number of them."""
        loop = asyncio.get_running_loop()
        loop.call_later(SHELL_FINISHED_KEEP, self._jobs.pop, job.id, None)
        finished = sorted((j for j in self._jobs.values() if not j.running and j.background), key=lambda j: j.finished_at or 0)
        for old in finished[: max(0, len(finished) - SHELL_FINISHED_KEEP_COUNT)]:
            self._jobs.pop(old.id, None)

    # ------------------------------------------------------------------ audit

    async def _write(self, event: str, job: _Job, metadata: dict[str, Any]) -> None:
        """Writes an audit entry as the caller of the command, inside the tool call's origin, so it is stamped even when a later event writes it."""
        sink = self._audit() if self._audit is not None else None
        if sink is None:
            return
        from qodalis_server_abstractions.audit import AuditEntry

        caller = job.owner
        entry = AuditEntry(
            event=event, username=caller.user_name, user_id=caller.user_id, actor=caller.user_name, actor_id=caller.user_id,
            details=job.command if len(job.command) <= 200 else f"{job.command[:200]}…", metadata=metadata,
        )
        try:
            with qd_tool_origin(job.origin):
                await sink(entry)
        except Exception:  # noqa: BLE001 - an audit failure never stops a command
            logger.exception("Shell audit failed")
