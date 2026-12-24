"""``commands.executor`` for plugins: commands run as a caller, refused without their permissions, never run unchecked."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli.services.cli_plugin_command_executor import parse_raw_command
from qodalis_cli_server_abstractions import (
    COMMANDS_EXECUTOR_SERVICE,
    CliCaller,
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliEvent,
    CliProcessCommand,
    missing_permissions,
)
from qodalis_cli.services import get_cli_caller
from qodalis_cli_server_abstractions.plugin_entry import CliPluginEntryInfo


def caller(permissions: list[str], **extra: Any) -> CliCaller:
    return CliCaller(user_id="u1", user_name="ann", permissions=permissions, **extra)


def Proc(command: str, handler=None, **attrs: Any) -> CliCommandProcessor:  # noqa: N802 - reads as a class in the tests
    """A processor made of a name, an optional handler and the usual attributes."""

    async def handle_async(self, cmd: CliProcessCommand, cancellation_event: asyncio.Event | None = None) -> str:
        return handler(cmd, cancellation_event) if handler is not None else f"{command} ok"

    return type(f"Proc_{command}", (CliCommandProcessor,), {
        "command": command, "description": command, "handle_async": handle_async, **attrs,
    })()


def setup(extra=None):
    ran: list[str] = []

    def who(command, event):
        ran.append("who")
        c = get_cli_caller()
        return c.user_id if c else "nobody"

    def secret(command, event):
        ran.append("secret")
        return "the secret"

    def blocked(command, event):
        ran.append("blocked")
        return "ran"

    def leaf(command, event):
        return f"leaf {command.value or ''} {json.dumps(command.args, separators=(',', ':'))}"

    def configure(b):
        b.add_processor(Proc("who", who))
        b.add_processor(Proc("secret", secret, required_permissions=["secret:read"]))
        b.add_processor(Proc("blocked", blocked))
        b.add_processor(Proc(
            "flags", value_required=False,
            parameters=[
                CliCommandParameterDescriptor("yes", "confirm", False, "boolean", ["-y"]),
                CliCommandParameterDescriptor("n", "count", False, "number"),
                CliCommandParameterDescriptor("name", "name", False, "string"),
            ],
            processors=[Proc("sub", parameters=[CliCommandParameterDescriptor("force", "force", False, "boolean")])],
        ))
        b.add_processor(Proc("tree", processors=[Proc("leaf", leaf, required_permissions=["tree:leaf"], value_required=False, parameters=[])]))
        if extra:
            extra(b)

    cli = create_cli_server(CliServerOptions(configure=configure))
    return cli, cli.builder.plugin_services.get(COMMANDS_EXECUTOR_SERVICE), ran


async def test_is_a_plugin_service_before_any_plugin_mounts():
    _cli, executor, _ran = setup()
    assert callable(executor.execute) and callable(executor.required_permissions) and callable(executor.text)


async def test_runs_a_command_as_the_given_caller():
    _cli, executor, _ran = setup()
    res = await executor.execute("who", caller(["commands:execute"]))
    assert res.exit_code == 0
    assert executor.text(res) == "u1"


async def test_the_command_sees_the_caller_through_get_cli_caller():
    seen: list[Any] = []
    cli, executor, _ran = setup(lambda b: b.add_processor(Proc("peek", lambda c, e: (seen.append(get_cli_caller()), "ok")[1])))
    c = caller(["commands:execute"], session_id="s1")
    await executor.execute("peek", c)
    assert seen == [c]
    assert get_cli_caller() is None


async def test_refuses_a_command_whose_permission_the_caller_lacks_and_does_not_run_it():
    _cli, executor, ran = setup()
    res = await executor.execute("secret", caller(["commands:execute"]))
    assert res.exit_code == 1
    assert executor.text(res) == "permission_denied: secret:read"
    assert ran == []
    none = await executor.execute("who", caller([]))
    assert executor.text(none) == "permission_denied: commands:execute"
    assert ran == []


async def test_names_every_missing_permission_of_the_chain_comma_separated():
    _cli, executor, _ran = setup()
    res = await executor.execute("tree leaf x", caller([]))
    assert executor.text(res) == "permission_denied: commands:execute, tree:leaf"
    assert executor.required_permissions("tree leaf x") == ["commands:execute", "tree:leaf"]


async def test_a_caller_with_a_wildcard_permission_passes():
    _cli, executor, ran = setup()
    assert (await executor.execute("secret", caller(["*"]))).exit_code == 0
    assert (await executor.execute("secret", caller(["commands:execute", "secret:*"]))).exit_code == 0
    assert ran == ["secret", "secret"]
    assert missing_permissions(["a:b", "c:d"], ["a:*"]) == ["c:d"]


async def test_parses_sub_commands_values_and_flags_as_the_terminal_does():
    _cli, executor, _ran = setup()
    res = await executor.execute('tree leaf "hello world" --n 3 --flag --k=v', caller(["*"]))
    assert executor.text(res) == 'leaf hello world {"n":"3","flag":true,"k":"v"}'


async def test_unknown_command_answers_exit_code_1():
    _cli, executor, _ran = setup()
    res = await executor.execute("nope", caller(["*"]))
    assert res.exit_code == 1
    assert "Unknown command" in executor.text(res)
    assert (await executor.execute("", caller(["*"]))).exit_code == 1


async def test_a_blocked_processor_is_refused_as_for_a_request():
    from qodalis_cli_server_abstractions import ICliProcessorFilter

    class Block(ICliProcessorFilter):
        def is_allowed(self, processor):
            return processor.command != "blocked"

    cli, executor, ran = setup()
    cli.executor.add_filter(Block())
    res = await executor.execute("blocked", caller(["*"]))
    assert res.exit_code == 1
    assert "disabled" in executor.text(res)
    assert ran == []


async def test_command_executed_is_published():
    cli, executor, _ran = setup()
    events: list[CliEvent] = []
    cli.event_bus.subscribe("command:executed", lambda e: events.append(e))
    await executor.execute("who", caller(["*"]))
    await executor.execute("secret", caller(["commands:execute"]))
    await executor.execute("nope", caller(["*"]))
    assert [{**e.data, "durationMs": None} for e in events] == [
        {"command": "who", "success": True, "durationMs": None, "userId": "u1"},
    ]
    assert events[0].audience.permission == "audit:read"


async def test_passes_the_cancellation_event_to_the_executor():
    seen: list[Any] = []
    _cli, executor, _ran = setup(lambda b: b.add_processor(Proc("wait", lambda c, e: (seen.append(e), "done")[1])))
    event = asyncio.Event()
    event.set()
    await executor.execute("wait", caller(["*"]), event)
    assert seen == [event] and seen[0].is_set()


async def test_is_in_the_services_a_plugin_gets_at_create_plugin_time():
    got: list[Any] = []

    def entry(context):
        got.append(context.services.get(COMMANDS_EXECUTOR_SERVICE))
        return None

    entry.plugin = CliPluginEntryInfo(id="probe-entry", package="qcli-probe-entry", version="1.0.0")
    cli = create_cli_server(CliServerOptions(configure=lambda b: b.add_plugin(entry, {})))
    from fastapi.testclient import TestClient

    with TestClient(cli.app):
        pass
    assert got and got[0] is cli.builder.plugin_services.get(COMMANDS_EXECUTOR_SERVICE)


# ---------------------------------------------------------------------------
# guarded fetch
# ---------------------------------------------------------------------------


async def test_messaging_still_blocks_a_private_address_through_the_moved_guarded_fetch():
    import pytest

    from qodalis_cli_messaging import builtin_providers
    from qodalis_cli_server_abstractions import GuardedBlockedError, guarded_fetch

    assert builtin_providers.guarded_fetch is guarded_fetch
    with pytest.raises(GuardedBlockedError, match="private or special address"):
        await guarded_fetch("http://127.0.0.1:9/hook")
    with pytest.raises(GuardedBlockedError, match="private or special address"):
        await guarded_fetch("http://169.254.169.254/latest")
    with pytest.raises(GuardedBlockedError, match="http or https"):
        await guarded_fetch("ftp://example.com/x")


# ---------------------------------------------------------------------------
# raw command flags
# ---------------------------------------------------------------------------


def parse(raw: str) -> dict[str, Any]:
    cli, _executor, _ran = setup()
    c = parse_raw_command(cli.registry, raw)
    return {"chain": c.chain_commands, "args": c.args, "positionals": c.positionals, "value": c.value}


def test_a_boolean_flag_does_not_swallow_the_next_positional():
    assert parse("flags --yes nightly") | {} == {"chain": [], "args": {"yes": True}, "positionals": ["nightly"], "value": "nightly"}
    assert parse("flags -y nightly")["args"] == {"yes": True} and parse("flags -y nightly")["positionals"] == ["nightly"]
    sub = parse("flags sub --force nightly")
    assert (sub["chain"], sub["args"], sub["positionals"]) == (["sub"], {"force": True}, ["nightly"])


def test_flag_equals_false_sets_a_boolean_explicitly():
    assert parse("flags --yes=false x")["args"] == {"yes": False}
    assert parse("flags --yes=true x")["args"] == {"yes": True}


def test_a_typed_flag_takes_its_value():
    p = parse("flags --n 5 --name bob rest")
    assert (p["args"], p["positionals"]) == ({"n": "5", "name": "bob"}, ["rest"])
    assert parse("flags --name=bob")["args"] == {"name": "bob"}


def test_a_negative_number_is_a_value():
    assert parse("flags --n -5")["args"] == {"n": "-5"}
    p = parse("flags --n -0.5 x")
    assert (p["args"], p["positionals"]) == ({"n": "-0.5"}, ["x"])


def test_an_undeclared_flag_takes_the_next_word_or_is_true_at_the_end():
    p = parse("flags --other thing rest")
    assert (p["args"], p["positionals"]) == ({"other": "thing"}, ["rest"])
    assert parse("flags --other")["args"] == {"other": True}
    assert parse("flags --other --name x")["args"] == {"other": True, "name": "x"}


def test_double_dash_ends_flags():
    p = parse("flags --yes -- --name x -y")
    assert (p["args"], p["positionals"]) == ({"yes": True}, ["--name", "x", "-y"])


def test_quoted_words_with_spaces_stay_one_word():
    p = parse("""flags --name "big dog" 'a b'""")
    assert (p["args"], p["positionals"], p["value"]) == ({"name": "big dog"}, ["a b"], "a b")


def test_sub_command_words_after_a_flag_are_positionals():
    p = parse("flags --name x sub")
    assert (p["chain"], p["args"], p["positionals"]) == ([], {"name": "x"}, ["sub"])
    p = parse("flags --yes sub")
    assert (p["chain"], p["positionals"]) == ([], ["sub"])
    assert parse("flags sub --force")["chain"] == ["sub"]


# ---------------------------------------------------------------------------
# The execute routes never fire a command's cancellation on their own
# ---------------------------------------------------------------------------


def test_the_execute_routes_do_not_cancel_a_signal_aware_command_while_the_request_is_served():
    from fastapi.testclient import TestClient

    async def slow(command, event):
        await asyncio.sleep(0.1)
        return "cancelled" if event is not None and event.is_set() else "done"

    async def handle_async(self, cmd, cancellation_event=None):
        return await slow(cmd, cancellation_event)

    waiter = type("Waiter", (CliCommandProcessor,), {"command": "waiter", "description": "w", "handle_async": handle_async})()
    cli = create_cli_server(CliServerOptions(configure=lambda b: b.add_processor(waiter)))
    body = {"command": "waiter", "rawCommand": "waiter", "chainCommands": [], "args": {}, "positionals": []}
    with TestClient(cli.app) as client:
        res = client.post("/api/v1/qcli/execute", json=body)
        assert res.json()["outputs"][0]["value"] == "done"
        stream = client.post("/api/v1/qcli/execute/stream", json=body)
        assert '"done"' in stream.text and "cancelled" not in stream.text
