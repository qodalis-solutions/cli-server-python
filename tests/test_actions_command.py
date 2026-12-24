"""The shared command action: ordered commands, stop at the first failure, refusals as exit code 1."""

from __future__ import annotations

import asyncio
from typing import Any

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_server_abstractions import (
    COMMANDS_EXECUTOR_SERVICE,
    CliCaller,
    CliCommandProcessor,
    CommandActionDeps,
    CommandActionInput,
    run_command_action,
)

CALLER = CliCaller(user_id="u1", user_name="ann", permissions=["commands:execute"])


class Fake:
    """An executor answering from a table: ``ok:<text>`` exits 0, ``fail:<n>:<text>`` exits n."""

    def __init__(self) -> None:
        self.ran: list[str] = []

    def required_permissions(self, raw_command: str) -> list[str]:
        return []

    def text(self, response: dict[str, Any]) -> str:
        return "".join(o["value"] for o in response["outputs"])

    async def execute(self, raw_command: str, caller: CliCaller, cancellation_event: asyncio.Event | None = None) -> dict[str, Any]:
        self.ran.append(raw_command)
        kind, a, *rest = raw_command.split(":")
        exit_code = int(a) if kind == "fail" else 0
        return {"exitCode": exit_code, "outputs": [{"type": "text", "value": rest[0] if kind == "fail" else a}]}


async def test_runs_the_commands_in_order_and_joins_the_texts_with_a_newline():
    fake = Fake()
    res = await run_command_action(CommandActionDeps(fake), CommandActionInput(["ok:one", "ok:two"]), CALLER)
    assert fake.ran == ["ok:one", "ok:two"]
    assert res.exit_code == 0
    assert res.text == "one\ntwo"
    assert res.outputs == [{"type": "text", "value": "one"}, {"type": "text", "value": "two"}]


async def test_command_action_stops_at_the_first_failing_command_unless_continue_on_error():
    fake = Fake()
    res = await run_command_action(CommandActionDeps(fake), CommandActionInput(["ok:a", "fail:3:bad", "ok:c"]), CALLER)
    assert fake.ran == ["ok:a", "fail:3:bad"]
    assert res.exit_code == 3
    assert res.text == "a\nbad"


async def test_continue_on_error_runs_all_and_reports_the_first_non_zero_exit_code():
    fake = Fake()
    res = await run_command_action(
        CommandActionDeps(fake), CommandActionInput(["fail:2:x", "ok:b", "fail:5:y"], continue_on_error=True), CALLER,
    )
    assert len(fake.ran) == 3
    assert res.exit_code == 2
    assert res.text == "x\nb\ny"


async def test_stops_when_the_cancellation_event_is_set():
    fake = Fake()
    event = asyncio.Event()
    event.set()
    res = await run_command_action(CommandActionDeps(fake), CommandActionInput(["ok:a"]), CALLER, event)
    assert fake.ran == []
    assert (res.exit_code, res.outputs, res.text) == (0, [], "")


async def test_a_permission_refusal_surfaces_as_exit_code_1_with_the_permission_denied_text():
    class Secret(CliCommandProcessor):
        command = "secret"
        description = "s"
        required_permissions = ["secret:read"]

        async def handle_async(self, command, cancellation_event=None):
            return "x"

    cli = create_cli_server(CliServerOptions(configure=lambda b: b.add_processor(Secret())))
    executor = cli.builder.plugin_services.get(COMMANDS_EXECUTOR_SERVICE)
    res = await run_command_action(CommandActionDeps(executor), CommandActionInput(["secret", "secret"]), CALLER)
    assert res.exit_code == 1
    assert res.text == "permission_denied: secret:read"
