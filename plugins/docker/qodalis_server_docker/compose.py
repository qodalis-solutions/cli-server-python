"""Compose support: where the compose files are (only under ``composeRoots``), and running the ``docker compose`` CLI.
Every path is checked here (real paths, regular files, sizes), the CLI is started without a shell from an argument list
and a minimal environment, and its output is only ever shown, never interpreted."""

from __future__ import annotations

import asyncio
import codecs
import os
import re
import signal
import stat
from dataclasses import dataclass, field
from typing import Callable, Optional

#: Names of stacks: what a folder under a root must be called to be one.
STACK_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}\Z")
#: The files that make a folder a stack, in the order they are looked for.
COMPOSE_FILE_NAMES = ["compose.yaml", "compose.yml", "docker-compose.yml", "docker-compose.yaml"]
COMPOSE_FILE_CAP = 256 * 1024
MAX_FOLDERS_PER_ROOT = 200
_YAML = re.compile(r"\.ya?ml\Z", re.IGNORECASE)


def _real_of(path: str) -> Optional[str]:
    try:
        return os.path.realpath(path, strict=True)
    except (OSError, ValueError):
        return None


def real_roots(roots: list[str]) -> list[str]:
    """The real paths of the roots that exist (absolute paths only)."""
    found: list[str] = []
    for root in roots:
        if isinstance(root, str) and os.path.isabs(root):
            real = _real_of(root)
            if real is not None and os.path.isdir(real):
                found.append(real)
    return found


def is_under_root(real: str, roots: list[str]) -> bool:
    """Whether ``real`` is a root or lies under one (the sibling ``/data-x`` of ``/data`` does not)."""
    return any(real == r or real.startswith(r if r.endswith(os.sep) else r + os.sep) for r in real_roots(roots))


def check_compose_file(path: str, roots: list[str], max_bytes: int = COMPOSE_FILE_CAP) -> Optional[str]:
    """A compose file that may be used: an absolute path ending in .yml/.yaml whose real path lies under the real path of
    one of ``roots``, a regular file of at most ``max_bytes`` bytes.  Its real path, else ``None`` (never an error): the
    label that names a file is written by whoever created the container."""
    if not isinstance(path, str) or not os.path.isabs(path) or not _YAML.search(path):
        return None
    real = _real_of(path)
    if real is None or not _YAML.search(real) or not is_under_root(real, roots):
        return None
    try:
        st = os.stat(real)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
        return None
    # the file's folder is a real directory (not a link) directly under a root, as for ``<root>/<name>``
    folder = os.path.dirname(path)
    try:
        if not stat.S_ISDIR(os.lstat(folder).st_mode):
            return None
    except OSError:
        return None
    real_folder = _real_of(folder)
    if real_folder is None or os.path.dirname(real_folder) not in real_roots(roots) or os.path.dirname(real) != real_folder:
        return None
    return real


def read_compose_file(path: str, roots: list[str], max_bytes: int = COMPOSE_FILE_CAP) -> Optional[str]:
    """The content of a checked compose file, read from the open file (never following a link) for at most ``max_bytes``
    bytes; ``None`` when it fails any check."""
    real = check_compose_file(path, roots, max_bytes)
    if real is None:
        return None
    try:
        fd = os.open(real, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            return None
        data = b""
        while len(data) < max_bytes:
            chunk = os.read(fd, max_bytes - len(data))
            if not chunk:
                break
            data += chunk
        return data.decode("utf-8", errors="replace")
    except OSError:
        return None
    finally:
        os.close(fd)


def is_stack_folder(root: str, name: str) -> Optional[str]:
    """``<root>/<name>`` when it is a real directory (not a link) directly under ``root`` (a root that exists, absolute),
    else ``None``."""
    if not isinstance(root, str) or not os.path.isabs(root) or not STACK_NAME.match(name):
        return None
    folder = os.path.join(root, name)
    try:
        if not stat.S_ISDIR(os.lstat(folder).st_mode):
            return None
    except OSError:
        return None
    real_root = _real_of(root)
    real = _real_of(folder)
    if real_root is None or real is None or os.path.dirname(real) != real_root:
        return None
    return folder


def find_root_compose_file(name: str, roots: list[str]) -> Optional[str]:
    """``<root>/<name>/compose.yaml|compose.yml|docker-compose.yml|docker-compose.yaml``: the first that passes the checks,
    in the order of the roots (the path as the root gives it); the folder must be a real directory directly under the root."""
    if not isinstance(name, str) or not STACK_NAME.match(name):
        return None
    for root in roots:
        folder = is_stack_folder(root, name)
        if folder is None:
            continue
        for file in COMPOSE_FILE_NAMES:
            path = os.path.join(folder, file)
            real = check_compose_file(path, roots)
            if real is not None and os.path.dirname(real) == _real_of(folder):
                return path
    return None


def discover_compose_stacks(roots: list[str]) -> list[tuple[str, str]]:
    """The stacks of the roots' immediate sub-folders (at most 200 per root): a valid name, a real folder and one of the
    four files.  ``[(name, file path)]``."""
    found: dict[str, str] = {}
    for root in roots:
        if not isinstance(root, str) or not os.path.isabs(root):
            continue
        try:
            entries = sorted(os.listdir(root))[:MAX_FOLDERS_PER_ROOT]
        except OSError:
            continue
        for name in entries:
            if name in found or not STACK_NAME.match(name):
                continue
            file = find_root_compose_file(name, [root, *[r for r in roots if r != root]])
            if file:
                found[name] = file
    return list(found.items())


def is_plain_folder_under_root(folder: str, roots: list[str]) -> bool:
    """A folder that is a real directory (not a link) under a root."""
    try:
        if not stat.S_ISDIR(os.lstat(folder).st_mode):
            return False
    except OSError:
        return False
    real = _real_of(folder)
    return real is not None and is_under_root(real, roots)


# ---------------------------------------------------------------------------------------------------------------
# Running the CLI
# ---------------------------------------------------------------------------------------------------------------

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[@-Z\\-_]|\x1b\][^\x07]*\x07")
MAX_LOG_LINES = 200
MAX_STDOUT = 2 * 1024 * 1024
MAX_LINE = 2000
MAX_OUTPUT = 64 * 1024


def strip_ansi(text: str) -> str:
    return _ANSI.sub("", text)


@dataclass
class ComposeRunResult:
    exit_code: Optional[int] = None
    timed_out: bool = False
    #: The CLI could not be started (not found, not executable).
    spawn_error: Optional[BaseException] = None
    #: The last 200 lines of stdout and stderr merged, without ANSI codes, cut at 2000 characters.
    lines: list[str] = field(default_factory=list)
    #: The same output as text, at most 64 KB.
    text: str = ""
    #: Standard output alone (what ``config --format json`` answers), at most 2 MB.
    stdout: str = ""


def _kill_group(proc: "asyncio.subprocess.Process") -> None:
    """Kills the process and its group (a child of the CLI would keep the pipes open)."""
    try:
        if proc.pid and os.name != "nt":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except (ProcessLookupError, PermissionError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass


async def run_compose(
    argv: list[str], cwd: str, env: dict[str, str], timeout: float, on_lines: Optional[Callable[[list[str]], None]] = None,
    registry: Optional[set] = None, secrets: Optional[list[str]] = None,
) -> ComposeRunResult:
    """Runs the compose CLI without a shell; its process group is killed at the time limit or when the task is
    cancelled.  Never raises (a failure to start is ``spawn_error``).  ``registry`` collects the running processes (the
    service kills them when it stops).  ``secrets`` (registry passwords, in clear and encoded) are replaced by ``***`` in every
    line of the output."""
    result = ComposeRunResult()
    blank = sorted({x for x in (secrets or []) if isinstance(x, str) and x}, key=len, reverse=True)
    lines: list[str] = []
    text_parts = {"size": 0, "text": ""}
    partial = {"out": "", "err": ""}
    skipping = {"out": False, "err": False}

    def scrubbed(text: str) -> str:
        text = strip_ansi(text).replace("\r", "")
        for secret in blank:
            text = text.replace(secret, "***")
        return text

    def cut_at(clean: str) -> str:
        """The line cut at the cap; a secret whose tail was cut off (it is still arriving) is blanked by the prefix the cut leaves."""
        if len(clean) <= MAX_LINE:
            return clean
        cut = clean[:MAX_LINE]
        for secret in blank:
            for k in range(min(len(secret) - 1, len(cut)), 0, -1):
                if cut.endswith(secret[:k]):
                    cut = cut[:-k] + "***"
                    break
        return f"{cut}…"

    def push(line: str) -> None:
        clean = scrubbed(line)
        if not clean.strip():
            return
        cut = cut_at(clean)
        lines.append(cut)
        if len(lines) > MAX_LOG_LINES:
            del lines[0]
        if len(text_parts["text"]) < MAX_OUTPUT:
            text_parts["text"] += f"{cut}\n"
        if on_lines is not None:
            on_lines(list(lines))

    def feed(kind: str, chunk: bytes) -> None:
        # a progress display redraws a line with \r: every redraw is a line of its own
        parts = re.split(r"\n|\r(?!\n)", partial[kind] + chunk.decode("utf-8", errors="replace"))
        partial[kind] = parts.pop()
        for part in parts:
            if skipping[kind]:
                skipping[kind] = False  # the rest of a line that was cut
                continue
            push(part)
        # a line that never ends is cut at the line cap; the rest of it is dropped
        if len(partial[kind]) > MAX_LINE and not skipping[kind]:
            push(partial[kind])
            partial[kind] = ""
            skipping[kind] = True
        elif skipping[kind]:
            partial[kind] = ""

    def flush() -> None:
        for kind in ("out", "err"):
            if partial[kind] and not skipping[kind]:
                push(partial[kind])
            partial[kind] = ""

    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=cwd, env=env, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=os.name != "nt",
        )
    except (OSError, ValueError) as err:
        result.spawn_error = err
        return result
    if registry is not None:
        registry.add(proc)

    stdout_parts = [""]
    out_decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    async def pump(stream: "asyncio.StreamReader", kind: str) -> None:
        while True:
            chunk = await stream.read(4096)
            if not chunk:
                return
            if kind == "out" and len(stdout_parts[0]) < MAX_STDOUT:
                stdout_parts[0] += out_decoder.decode(chunk)
            feed(kind, chunk)

    pumps = [asyncio.ensure_future(pump(proc.stdout, "out")), asyncio.ensure_future(pump(proc.stderr, "err"))]  # type: ignore[arg-type]
    try:
        try:
            await asyncio.wait_for(asyncio.gather(*pumps, proc.wait()), timeout)
        except (asyncio.TimeoutError, TimeoutError):
            result.timed_out = True
            _kill_group(proc)
            await asyncio.gather(*pumps, return_exceptions=True)
            await proc.wait()
        except asyncio.CancelledError:
            _kill_group(proc)
            raise
        else:
            result.exit_code = proc.returncode
    finally:
        for p in pumps:
            if not p.done():
                p.cancel()
        if registry is not None:
            registry.discard(proc)
        flush()
        result.lines = lines[-MAX_LOG_LINES:]
        result.text = text_parts["text"]
        result.stdout = stdout_parts[0]
    return result


def is_legacy_compose(argv: list[str]) -> bool:
    """The program name of a compose command (``docker-compose`` behaves differently from ``docker compose``)."""
    return bool(re.match(r"^docker-compose(\.exe)?\Z", os.path.basename(argv[0] if argv else ""), re.IGNORECASE))


def compose_environment(extra_names: list[str], fixed: Optional[dict[str, str]] = None) -> dict[str, str]:
    """The minimal environment of the CLI: ``PATH``, ``HOME``, ``USER``, ``LANG`` and ``TMPDIR`` of the server, the
    variables named in ``extra_names`` (never one starting with ``DOCKER_`` or ``COMPOSE_``), and the three fixed ones."""
    env: dict[str, str] = {}
    for name in ["PATH", "HOME", "USER", "LANG", "TMPDIR", *[n for n in extra_names if isinstance(n, str)]]:
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*\Z", name) or re.match(r"(?i)(DOCKER_|COMPOSE_)", name):
            continue
        value = os.environ.get(name)
        if value is not None:
            env[name] = value
    env.update({"COMPOSE_INTERACTIVE_NO_CLI": "1", "COMPOSE_MENU": "false", "NO_COLOR": "1"})
    if fixed:
        env.update(fixed)
    return env
