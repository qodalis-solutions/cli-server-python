"""Who receives (contract 21.1): the tail's own identity, empty narrowing, types and list output, history rules."""

from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace

from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli.events import EVENTS_CATALOG_SERVICE
from qodalis_cli.services.cli_command_executor_service import executing_as
from qodalis_cli_server_abstractions import CliEventAudience, CliEventDeclaration, CliEventPrincipal, CliProcessCommand, audience_allows, event_fields
from qodalis_cli_server_abstractions.events import resolve_event_audience

from .command_helpers import V1, add_users, protect, run_command

E = f"{V1}/events"


def server():
    cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True))
    cli.builder.plugin_services.get(EVENTS_CATALOG_SERVICE).add("test", [
        CliEventDeclaration("demo:open", "open", "Demo", audience="authenticated", schema=event_fields("n")),
        CliEventDeclaration("demo:secret", "secret", "Demo", audience={"permission": "demo:read"}, schema=event_fields("n")),
        CliEventDeclaration("demo:inner", "inner", "Demo", audience="internal"),
        CliEventDeclaration("demo:local", "local", "Demo", audience="authenticated", local=True, schema=event_fields("n")),
        CliEventDeclaration("demo:nohistory", "no history", "Demo", audience="authenticated", history=False, schema=event_fields("n")),
    ])
    return cli


def as_user(user_id: str, name: str, permissions: list[str]):
    return executing_as(SimpleNamespace(user=SimpleNamespace(id=user_id, name=name), permissions=permissions))


def tail_of(cli):
    return next(p for p in cli.registry.find_processor("events").processors if p.command == "tail")


async def tail_lines(cli, tailer, pattern: str, publish) -> list[str]:
    lines: list[str] = []
    stop = asyncio.Event()
    command = CliProcessCommand(command="events tail", chain_commands=["events", "tail"], raw_command=f"events tail {pattern}".strip(), value=pattern, args={})
    with tailer:
        done = asyncio.ensure_future(tail_of(cli).handle_stream_async(command, lambda o: lines.append(str(o.get("value"))), stop))
    await asyncio.sleep(0.02)
    await publish()
    await asyncio.sleep(0.03)
    stop.set()
    await done
    return lines


async def test_a_user_without_the_types_permission_never_sees_it_whoever_publishes():
    cli = server()
    bus = cli.event_bus

    async def publish() -> None:
        with as_user("a1", "root", ["*"]):
            await bus.publish("demo:secret", {"n": 1})
            await bus.publish("demo:inner", {})
            await bus.publish("free:undeclared", {})
        await bus.publish("demo:secret", {"n": 2})
        await bus.publish("demo:inner", {})
        with as_user("u1", "tess", ["events:read"]):
            await bus.publish("demo:secret", {"n": 3})
        # what the tailer may see is seen, whoever publishes
        with as_user("a1", "root", ["*"]):
            await bus.publish("demo:open", {"n": 4})
        await bus.publish("demo:open", {"n": 5})

    lines = await tail_lines(cli, as_user("u1", "tess", ["events:read"]), "", publish)
    assert [(re.search(r"demo:\w+|free:\w+", line).group(0), (re.search(r'"n": ?(\d)', line) or [None, None])[1]) for line in lines] == [("demo:open", "4"), ("demo:open", "5")]


async def test_an_administrator_tailing_sees_everything_also_when_another_user_publishes():
    cli = server()

    async def publish() -> None:
        with as_user("u1", "tess", []):
            await cli.event_bus.publish("demo:secret", {"n": 1})

    assert len(await tail_lines(cli, as_user("a1", "root", ["*"]), "demo:*", publish)) == 1


def test_user_ids_empty_and_user_id_empty_admit_no_one_for_an_authenticated_type_and_a_permission_type():
    anyone = CliEventPrincipal(can=lambda p: True, user_id="u1")
    for spec in ("authenticated", {"permission": "x:y"}):
        assert audience_allows(resolve_event_audience(spec, CliEventAudience(user_ids=[])), anyone) is False
        assert audience_allows(resolve_event_audience(spec, CliEventAudience(user_id="")), anyone) is False
        assert audience_allows(resolve_event_audience(spec, CliEventAudience(user_ids=["u1"])), anyone) is True
    # a user type with an empty user admits nobody either
    assert audience_allows(resolve_event_audience({"user": True}, CliEventAudience(user_id="")), anyone) is False


async def test_events_list_json_has_no_audience_local_flag_or_other_users_ids():
    cli = server()
    with TestClient(cli.app) as client:
        client.portal.call(lambda: cli.event_bus.publish("demo:open", {"n": 1}, CliEventAudience(user_ids=["u1", "u2"])))
        out = run_command(client, cli, "events list --type demo:open --json").plain
    assert "demo:open" in out and "audience" not in out and "u2" not in out and '"local"' not in out


def test_the_types_route_hides_schema_and_sample_of_a_custom_type_whose_audience_the_caller_is_not_in_the_catalog_does_too_and_events_types():
    cli = create_cli_server()
    protect(cli)
    with TestClient(cli.app) as client:
        tokens = add_users(client, {"reader": ["events:read", "commands:execute"], "boss": ["events:read", "events:admin", "orders:read"]})
        bearer = lambda t: {"Authorization": f"Bearer {t}"}  # noqa: E731
        body = {"type": "app:order.paid", "description": "Paid", "audience": "orders:read", "schema": {"type": "object", "properties": {"email": {"type": "string"}}}, "sample": {"email": "a@b.c"}}
        assert client.post(f"{E}/types", headers=bearer(tokens["boss"]), json=body).status_code == 201
        for_boss = client.get(f"{E}/types", headers=bearer(tokens["boss"])).json()["items"][0]
        assert "schema" in for_boss and "sample" in for_boss
        for_reader = client.get(f"{E}/types", headers=bearer(tokens["reader"])).json()["items"][0]
        assert for_reader["type"] == "app:order.paid" and "schema" not in for_reader and "sample" not in for_reader
        assert "schema" not in client.get(f"{E}/catalog?q=order", headers=bearer(tokens["reader"])).json()["items"][0]
        printed = run_command(client, cli, "events types --json", tokens["reader"]).plain
        assert "app:order.paid" in printed and "a@b.c" not in printed and "email" not in printed


async def test_history_keeps_no_local_event_and_no_type_with_history_false():
    cli = server()
    await cli.event_bus.publish("demo:local", {"n": 1})
    await cli.event_bus.publish("demo:nohistory", {"n": 1})
    await cli.event_bus.publish("demo:open", {"n": 1})
    assert [e.type for e in cli.event_bus.history() if e.type.startswith("demo:")] == ["demo:open"]
