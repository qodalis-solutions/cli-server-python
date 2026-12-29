"""Shared fixtures for the qodalis-cli test suite."""

from __future__ import annotations

import asyncio
import faulthandler
import os
import sys
import threading
import traceback
from typing import Any

import tempfile

import pytest

# The demo app opens its SQLite database in the working directory: tests that import it use a temp file instead (no demo.db in the checkout)
os.environ.setdefault("QCLI_DEMO_SQLITE", os.path.join(tempfile.mkdtemp(prefix="qcli-test-demo-"), "demo.db"))

# Starlette's TestClient calls the server as ``testserver``, a domain name: a server without sign-in refuses names it does not know (contract 21.2),
# so the suite lists it; the tests of that rule clear this variable and name their own hosts.
os.environ.setdefault("QCLI_ALLOWED_HOSTS", "testserver,test")

# The secrets backend plugins are not installed in every environment (CI installs them with ``pip install -e``): their folders stand in
for _plugin in ("secrets-hashicorp", "secrets-aws", "secrets-azure"):
    _folder = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "plugins", _plugin)
    if os.path.isdir(_folder) and _folder not in sys.path:
        sys.path.append(_folder)

from qodalis_cli.abstractions import CliProcessCommand, ICliCommandProcessor
from qodalis_cli.services import CliCommandRegistry, CliCommandExecutorService
from qodalis_cli_server_abstractions import ICliStreamCommandProcessor


@pytest.fixture(autouse=True, scope="session")
def _session_data_dir(tmp_path_factory):
    """Servers made by module or class fixtures (set up before the per-test folder below) keep their data in a
    temporary folder too."""
    previous = os.environ.get("QCLI_DATA_DIR")
    os.environ["QCLI_DATA_DIR"] = str(tmp_path_factory.mktemp("qcli-data-session"))
    yield
    if previous is None:
        os.environ.pop("QCLI_DATA_DIR", None)
    else:
        os.environ["QCLI_DATA_DIR"] = previous


@pytest.fixture(autouse=True, scope="session")
def _cached_packages_distributions():
    """``importlib.metadata.packages_distributions()`` reads the file list of every installed distribution (about 0.1 s here,
    and the server asks for it for every module it registers, so a test that builds a server paid it hundreds of times).  The
    answer is kept while ``sys.path`` and the modification times of its folders do not change (a test that installs a
    ``.dist-info`` changes them), so the lookups stay exact."""
    from importlib import metadata

    original = metadata.packages_distributions
    cache: dict[tuple, Any] = {}

    def signature() -> tuple:
        parts = []
        for entry in sys.path:
            try:
                parts.append((entry, os.stat(entry or ".").st_mtime_ns))
            except OSError:
                parts.append((entry, None))
        return tuple(parts)

    def cached():
        key = signature()
        if key not in cache:
            cache.clear()
            cache[key] = original()
        return {name: list(dists) for name, dists in cache[key].items()}

    metadata.packages_distributions = cached
    yield
    metadata.packages_distributions = original


@pytest.fixture(autouse=True)
def _cheap_password_hashing(request, monkeypatch):
    """Passwords are hashed with 1,000 PBKDF2 rounds instead of 100,000 (about 40 ms each, and a test that signs in several
    users hashes dozens).  The format and the stored round count are the product's own: a hash made with any count still
    verifies.  A test that checks the production count is marked ``real_hashing``."""
    if request.node.get_closest_marker("real_hashing") is None:
        from qodalis_cli_users.services import password_hasher

        monkeypatch.setattr(password_hasher, "ITERATIONS", 1_000)


@pytest.fixture(autouse=True)
def _isolated_data_dir(tmp_path_factory, monkeypatch):
    """Every test's server keeps its data (notifications.json, updates.json, plugin data) in a folder of its own,
    never in ``./qcli-data`` of the working directory, unless the test sets ``QCLI_DATA_DIR`` or ``data_dir``."""
    monkeypatch.setenv("QCLI_DATA_DIR", str(tmp_path_factory.mktemp("qcli-data")))


# ---------------------------------------------------------------------------
# Stub processors used across multiple test modules
# ---------------------------------------------------------------------------


class EchoProcessor(ICliCommandProcessor):
    """A trivial processor that echoes back the command value."""

    @property
    def command(self) -> str:
        return "echo"

    @property
    def description(self) -> str:
        return "Echoes input"

    async def handle_async(self, command: CliProcessCommand, cancellation_event: asyncio.Event | None = None) -> str:
        return command.value or ""


class FailingProcessor(ICliCommandProcessor):
    """Processor that always raises."""

    @property
    def command(self) -> str:
        return "fail"

    @property
    def description(self) -> str:
        return "Always fails"

    async def handle_async(self, command: CliProcessCommand, cancellation_event: asyncio.Event | None = None) -> str:
        raise RuntimeError("boom")


class ParentProcessor(ICliCommandProcessor):
    """Processor with nested sub-processors."""

    @property
    def command(self) -> str:
        return "parent"

    @property
    def description(self) -> str:
        return "Parent command"

    @property
    def processors(self) -> list[ICliCommandProcessor] | None:
        return [_ChildProcessor()]

    async def handle_async(self, command: CliProcessCommand, cancellation_event: asyncio.Event | None = None) -> str:
        return "parent result"


class _ChildProcessor(ICliCommandProcessor):
    @property
    def command(self) -> str:
        return "child"

    @property
    def description(self) -> str:
        return "Child command"

    async def handle_async(self, command: CliProcessCommand, cancellation_event: asyncio.Event | None = None) -> str:
        return "child result"


class StreamProcessor(ICliCommandProcessor, ICliStreamCommandProcessor):
    """Processor that emits three streaming output chunks."""

    @property
    def command(self) -> str:
        return "stream-test"

    @property
    def description(self) -> str:
        return "Streaming test processor"

    async def handle_async(self, command: CliProcessCommand, cancellation_event: asyncio.Event | None = None) -> str:
        return "non-streaming fallback"

    async def handle_stream_async(self, command, emit, cancellation_event: asyncio.Event | None = None) -> int:
        emit({"type": "text", "value": "chunk1"})
        emit({"type": "text", "value": "chunk2"})
        emit({"type": "text", "value": "chunk3"})
        return 0


class SlowProcessor(ICliCommandProcessor):
    """Processor that runs until cancelled, recording whether cancellation was observed."""

    # Set by the test to inspect processor behaviour
    cancellation_observed: bool = False

    @property
    def command(self) -> str:
        return "slow"

    @property
    def description(self) -> str:
        return "Runs forever until cancelled"

    async def handle_async(self, command: CliProcessCommand, cancellation_event: asyncio.Event | None = None) -> str:
        SlowProcessor.cancellation_observed = False
        # Poll the cancellation event so the processor can exit early
        for _ in range(1000):
            if cancellation_event is not None and cancellation_event.is_set():
                SlowProcessor.cancellation_observed = True
                return "cancelled"
            await asyncio.sleep(0.01)
        return "finished"


class SlowStreamProcessor(ICliCommandProcessor, ICliStreamCommandProcessor):
    """Stream processor that respects cancellation between chunks."""

    cancellation_observed: bool = False

    @property
    def command(self) -> str:
        return "slow-stream"

    @property
    def description(self) -> str:
        return "Streams chunks until cancelled"

    async def handle_async(self, command: CliProcessCommand, cancellation_event: asyncio.Event | None = None) -> str:
        return "non-streaming fallback"

    async def handle_stream_async(self, command, emit, cancellation_event: asyncio.Event | None = None) -> int:
        SlowStreamProcessor.cancellation_observed = False
        for i in range(1000):
            if cancellation_event is not None and cancellation_event.is_set():
                SlowStreamProcessor.cancellation_observed = True
                return 1
            emit({"type": "text", "value": f"chunk{i}"})
            await asyncio.sleep(0.01)
        return 0


class UnlistedParentProcessor(ICliCommandProcessor):
    """Parent that allows unlisted sub-commands."""

    @property
    def command(self) -> str:
        return "open"

    @property
    def description(self) -> str:
        return "Allows any subcommand"

    @property
    def allow_unlisted_commands(self) -> bool | None:
        return True

    @property
    def processors(self) -> list[ICliCommandProcessor] | None:
        return [_ChildProcessor()]

    async def handle_async(self, command: CliProcessCommand, cancellation_event: asyncio.Event | None = None) -> str:
        return "open result"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def registry() -> CliCommandRegistry:
    return CliCommandRegistry()


@pytest.fixture()
def populated_registry(registry: CliCommandRegistry) -> CliCommandRegistry:
    registry.register(EchoProcessor())
    registry.register(FailingProcessor())
    registry.register(ParentProcessor())
    registry.register(UnlistedParentProcessor())
    return registry


@pytest.fixture()
def executor(populated_registry: CliCommandRegistry) -> CliCommandExecutorService:
    return CliCommandExecutorService(populated_registry)


# ---------------------------------------------------------------------------
# Exit diagnostics: the suite once hung after its summary (CI would wait for
# the job's timeout).  After the session, list the non-daemon threads still
# running (they keep the interpreter alive) with their stacks, and if the
# process has not exited a minute later, dump every thread's stack (repeated)
# so the log shows what holds it.  Diagnostics only: nothing is killed.
# ---------------------------------------------------------------------------


def _idle_executor_worker(frame) -> bool:
    """A ``ThreadPoolExecutor`` worker waiting for work: it exits at interpreter shutdown."""
    stack = traceback.extract_stack(frame)
    return any(f.name == "_worker" and f.filename.endswith("concurrent/futures/thread.py") for f in stack[-3:])


# A database the run was told to use needs its driver: without it the data explorer tests' stand-ins (``dx_driver_stubs``,
# ``test_data_explorer_providers``) take the driver's place in ``sys.modules`` and every real-database test fails later with
# "MagicMock can't be used in 'await' expression" instead of saying what is missing.
_DRIVER_OF_TEST_DATABASE = {"QCLI_TEST_POSTGRES": "asyncpg", "QCLI_TEST_MYSQL": "aiomysql", "QCLI_TEST_MSSQL": "pymssql"}


def pytest_configure(config: pytest.Config) -> None:
    import importlib.util

    for variable, driver in _DRIVER_OF_TEST_DATABASE.items():
        if not os.environ.get(variable):
            continue
        try:
            installed = importlib.util.find_spec(driver) is not None
        except (ImportError, ValueError):
            installed = False
        if not installed:
            raise pytest.UsageError(
                f"{variable} is set but the {driver} driver is not installed (pip install {driver}, "
                f"or pip install -e \"plugins/databases/[postgres,mysql,mssql]\")"
            )


def pytest_unconfigure(config: pytest.Config) -> None:
    frames = sys._current_frames()
    busy = []
    for thread in threading.enumerate():
        if thread is threading.main_thread() or thread.daemon or not thread.is_alive():
            continue
        frame = frames.get(thread.ident)
        if frame is not None and _idle_executor_worker(frame):
            continue
        busy.append((thread, frame))
    if busy:
        out = sys.__stderr__
        out.write(f"\n[qcli tests] {len(busy)} non-daemon thread(s) still running after the session:\n")
        for thread, frame in busy:
            out.write(f"--- {thread.name} (ident {thread.ident})\n")
            if frame is not None:
                out.write("".join(traceback.format_stack(frame)))
        out.flush()
    # Still alive a minute from now: every thread's stack, every minute, until the process exits
    faulthandler.dump_traceback_later(60, repeat=True, file=sys.__stderr__)


@pytest.fixture(autouse=True)
async def _drop_content_test_tables():
    """Tests of the content plugin on a real database (``CONTENT_TEST_PG`` / ``CONTENT_TEST_MYSQL``) drop their tables."""
    yield
    if "content_helpers" in sys.modules or "tests.content_helpers" in sys.modules:
        module = sys.modules.get("tests.content_helpers") or sys.modules.get("content_helpers")
        if module is not None and module._PENDING:
            await module.drop_pending()


@pytest.fixture(autouse=True)
async def _drop_messaging_test_tables():
    """Tests of the messaging store on a real database (``MESSAGING_TEST_PG`` / ``_MYSQL`` / ``_MSSQL``) drop their tables."""
    yield
    module = sys.modules.get("tests.test_messaging_store") or sys.modules.get("test_messaging_store")
    if module is not None and module._PENDING:
        await module.drop_pending()
