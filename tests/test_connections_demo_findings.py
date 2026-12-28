"""Findings from running the demo against the Console: the sqlite folder, readable test messages, implicit uses that do not block a delete.

Ported from cli-server-node ``src/__tests__/connections-demo-findings.test.ts``."""

from __future__ import annotations

import asyncio
import errno
import os
import socket
import stat
import tempfile
from types import SimpleNamespace as NS

import pytest

from qodalis_cli.connections import CliConnections, JsonFileConnectionStore
from qodalis_cli.connections.connection_probe import check_reachable
from qodalis_cli.connections.connection_settings import settings_using_connection
from qodalis_cli.secrets.cli_secrets import CliSecrets
from qodalis_cli.secrets.secret_key import load_secret_keys
from qodalis_cli.secrets.secret_stores import JsonFileSecretStore
from qodalis_cli_databases.plugin import sql_connection_tester
from qodalis_cli_server_abstractions.config import CliConfigConnectionDeclaration
from qodalis_cli_server_abstractions.connection_errors import ConnectionTarget, describe_connection_error
from qodalis_cli_server_abstractions.connections import CliConnectionInput, CliConnectionUse, CliResolvedConnection
from qodalis_cli_server_abstractions.data_explorer_sources import data_explorer_connection_tester


class Log:
    def debug(self, *a) -> None: ...
    def info(self, *a) -> None: ...
    def warning(self, *a) -> None: ...
    def error(self, *a) -> None: ...


@pytest.fixture
async def service(tmp_path):
    d = str(tmp_path)
    secrets = CliSecrets(
        store=JsonFileSecretStore(os.path.join(d, "secrets.json")),
        keys=load_secret_keys({"QCLI_SECRETS_KEY": (bytes([3]) * 32).hex()}, d, allow_generated=False), logger=Log(),
    )
    await secrets.start()
    connections = CliConnections(store=JsonFileConnectionStore(os.path.join(d, "connections.json")), secrets=secrets, logger=Log(), data_dir=d)
    await connections.start()
    yield connections, d
    connections.stop()
    secrets.stop()


def closed_port() -> int:
    """A port nothing listens on."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TestASqliteConnectionWithARelativeFile:
    async def test_creates_data_dir_connections_0700_on_save_and_again_before_it_is_opened(self, service):
        connections, d = service
        folder = os.path.join(d, "connections")
        assert not os.path.exists(folder)
        await connections.create(CliConnectionInput(name="demo", type="sqlite", settings={"file": "demo.db"}))
        assert stat.S_IMODE(os.stat(folder).st_mode) == 0o700
        os.rmdir(folder)
        # resolved (about to be opened): the folder is back
        assert connections.resolve("demo").connection_string == os.path.join(folder, "demo.db")
        assert os.path.isdir(folder)

    async def test_an_update_to_another_relative_file_makes_its_folder_an_absolute_file_makes_none(self, service):
        connections, d = service
        await connections.create(CliConnectionInput(name="demo", type="sqlite", settings={"file": "a.db"}))
        record, _ = await connections.update("demo", {"file": "nested/b.db"}, 1)
        assert record.version == 2
        assert os.path.isdir(os.path.join(d, "connections", "nested"))
        absolute = os.path.join(d, "elsewhere", "x.db")
        await connections.create(CliConnectionInput(name="abs", type="sqlite", settings={"file": absolute}))
        assert not os.path.exists(os.path.dirname(absolute))


class TestDescribeConnectionError:
    target = ConnectionTarget(host="localhost", port=5432, user="alice")

    def test_names_what_happened_in_words_for_the_errors_python_gives_a_group_and_a_multi_address_error_have_no_useful_message(self):
        refused = ConnectionRefusedError(errno.ECONNREFUSED, "Connect call failed ('::1', 5432, 0, 0)")
        assert describe_connection_error(refused, self.target) == "connection refused (localhost:5432)"
        assert describe_connection_error(ExceptionGroup("", [ConnectionRefusedError()]), self.target) == "connection refused (localhost:5432)"
        multiple = OSError("Multiple exceptions: [Errno 61] Connect call failed ('::1', 5432, 0, 0), [Errno 61] Connect call failed ('127.0.0.1', 5432)")
        assert describe_connection_error(multiple, self.target) == "connection refused (localhost:5432)"
        assert describe_connection_error(socket.gaierror(socket.EAI_NONAME, "Name or service not known"), ConnectionTarget("db.example.com", 5432)) == "host not found (db.example.com)"
        assert describe_connection_error(OSError(errno.ETIMEDOUT, "x"), self.target, 10) == "timed out after 10 s"
        assert describe_connection_error(asyncio.TimeoutError(), self.target, 10) == "timed out after 10 s"
        assert describe_connection_error(Exception("Connection terminated due to connection timeout"), self.target, 5) == "timed out after 5 s"
        assert describe_connection_error(OSError(errno.EHOSTUNREACH, "No route to host"), self.target) == "host unreachable (localhost:5432)"
        assert describe_connection_error(ConnectionResetError(), self.target) == "connection closed by the server (localhost:5432)"
        assert describe_connection_error(ConnectionRefusedError()) == "connection refused"

    def test_authentication_failures_of_every_driver_become_one_sentence_naming_the_user_never_the_password(self):
        for message in (
            'password authentication failed for user "alice"', "Access denied for user 'alice'@'10.0.0.1' (using password: YES)", "Login failed for user 'alice'.",
            "Authentication failed.", "WRONGPASS invalid username-password pair", "ACCESS_REFUSED - Login was refused using authentication mechanism PLAIN",
            "Request failed with status code 401",
        ):
            assert describe_connection_error(Exception(message), self.target) == "authentication failed for user alice", message
        assert describe_connection_error(Exception("Authentication failed."), ConnectionTarget("h", 1)) == "authentication failed"

    def test_any_other_message_stays_an_empty_one_says_the_connection_could_not_be_opened(self):
        assert describe_connection_error(Exception('database "x" does not exist'), self.target) == 'database "x" does not exist'
        assert describe_connection_error(Exception(""), self.target) == "the connection could not be opened"
        assert describe_connection_error("plain text", self.target) == "plain text"


class TestWhatTheTestsAnswerWhenTheServerIsDown:
    async def test_the_tcp_fallback_says_connection_refused_with_the_host_and_port(self):
        port = closed_port()
        resolved = CliResolvedConnection(name="x", type="weird", kind="weird", settings={"host": "127.0.0.1", "port": port})
        result = await check_reachable(resolved, None, 2000)
        assert (result.ok, result.message) == (False, f"connection refused (127.0.0.1:{port})")

    async def test_the_sql_tester_answers_the_same_for_a_postgres_connection_to_a_closed_port_without_the_password_or_the_connection_string(self):
        port = closed_port()
        resolved = CliResolvedConnection(
            name="pg", type="postgres", kind="sql", settings={"host": "localhost", "port": port, "username": "alice", "password": "hunter2hunter2"},
            connection_string=f"postgres://alice:hunter2hunter2@localhost:{port}/db",
        )
        result = await sql_connection_tester("postgres", tempfile.gettempdir())(resolved)
        assert result.ok is False
        assert result.message == f"connection refused (localhost:{port})"
        assert "hunter2" not in repr(result) and "postgres://" not in repr(result)


class TestTheDataExplorerTester:
    async def test_a_refused_connection_is_connection_refused_host_port_even_when_the_provider_would_fail_with_an_empty_message(self):
        port = closed_port()

        def create(connection, probe):
            raise Exception("")

        tester = data_explorer_connection_tester(NS(type="x", create=create, check=None))
        result = await tester(CliResolvedConnection(name="m", type="mongodb", kind="mongodb", settings={"host": "localhost", "port": port}, connection_string=f"mongodb://localhost:{port}"))
        assert (result.ok, result.message) == (False, f"connection refused (localhost:{port})")

    async def test_an_empty_provider_error_becomes_the_generic_sentence_an_authentication_error_names_the_user(self):
        server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
        try:
            port = server.sockets[0].getsockname()[1]
            connection = CliResolvedConnection(name="m", type="redis", kind="redis", settings={"host": "127.0.0.1", "port": port, "username": "bob"})

            def failing(message):
                def create(c, probe):
                    raise Exception(message)

                return data_explorer_connection_tester(NS(type="x", create=create, check=None))

            assert (await failing("")(connection)).message == "the connection could not be opened"
            assert (await failing("WRONGPASS invalid username-password pair")(connection)).message == "authentication failed for user bob"
        finally:
            server.close()
            await server.wait_closed()


class TestImplicitUsesDoNotBlockDeletingTheDefault:
    async def test_only_explicit_uses_block_a_delete_that_has_only_implicit_ones_goes_through_and_the_next_connection_becomes_the_default(self, service):
        connections, _ = service
        await connections.create(CliConnectionInput(name="one", type="sqlite", settings={"file": "a.db"}))
        await connections.create(CliConnectionInput(name="two", type="sqlite", settings={"file": "b.db"}))
        assert connections.get("one").is_default is True
        implicit = CliConnectionUse(kind="setting", provider="data-explorer", section="settings", key="database", implicit=True)
        connections.add_usage_provider(lambda n: [implicit] if n == "one" else [])
        assert await connections.delete("one") is True
        assert connections.get("two").is_default is True

    async def test_an_explicit_use_still_blocks_next_to_implicit_ones(self, service):
        from qodalis_cli_server_abstractions.connections import CliConnectionError

        connections, _ = service
        await connections.create(CliConnectionInput(name="one", type="sqlite", settings={"file": "a.db"}))
        connections.add_usage_provider(lambda n: [CliConnectionUse(kind="setting", provider="a", section="s", key="k", implicit=True), CliConnectionUse(kind="source", source="orders")])
        with pytest.raises(CliConnectionError) as err:
            await connections.delete("one")
        assert err.value.code == "in_use"

    async def test_a_setting_with_an_empty_value_that_falls_back_to_the_default_is_implicit_one_that_names_the_connection_is_not(self, service):
        connections, _ = service
        await connections.create(CliConnectionInput(name="one", type="sqlite", settings={"file": "a.db"}))
        declared = CliConfigConnectionDeclaration(kind="sql", optional=True)
        provider = NS(id="p", connection_settings=lambda: [
            {"section": "s", "key": "empty", "value": "", "connection": declared, "requiresRestart": False},
            {"section": "s", "key": "named", "value": "one", "connection": declared, "requiresRestart": True},
        ])
        uses = settings_using_connection(NS(providers=[provider]), connections, "one")
        assert [u.to_json() for u in uses] == [
            {"kind": "setting", "provider": "p", "section": "s", "key": "empty", "implicit": True},
            {"kind": "setting", "provider": "p", "section": "s", "key": "named", "requiresRestart": True},
        ]
