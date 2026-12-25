"""``demo output [--prompt]``: one of every output v2 block with fixed data, the same in the Node, Python and .NET
servers, so their streams can be compared byte for byte (``tests/fixtures/output-v2.expected.jsonl`` and
``output-v1.expected.jsonl``, copied from cli-server-node's demo). ``--prompt`` asks one confirm before the actions
(flag ``yes``)."""

from __future__ import annotations

import time

from qodalis_cli import (
    CliCommandExample,
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliOutput,
    CliProcessCommand,
    ICliCommandParameterDescriptor,
    ICliCommandProcessor,
    col,
    span,
)


class CliDemoOutputCommandProcessor(CliCommandProcessor):
    @property
    def command(self) -> str:
        return "output"

    @property
    def description(self) -> str:
        return "Writes one of every output v2 block with fixed data; --prompt also asks one confirm"

    @property
    def parameters(self) -> list[ICliCommandParameterDescriptor]:
        return [
            CliCommandParameterDescriptor("prompt", "Ask one confirm (Continue?) before the actions", False, "boolean"),
            CliCommandParameterDescriptor("yes", "Answer the confirm with yes", False, "boolean"),
        ]

    @property
    def examples(self) -> list[CliCommandExample]:
        return [
            CliCommandExample("demo output", "Every block"),
            CliCommandExample("demo output --prompt", "Every block and one confirm"),
        ]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int | None:
        out.heading("Output v2", level=1, icon="star")
        out.rich([span("2", bold=True), span(" jobs failed", tone="error")])
        out.table(
            [
                ["backup", "running", 1048576, 1500, "2026-12-03T10:15:00Z", True, ["db", "nightly"]],
                ["prune", "failed", None, 303000, None, False, []],
            ],
            [
                col.text("Name"),
                col.status("State", {"running": "success", "failed": "error"}),
                col.bytes("Size"),
                col.duration("Took"),
                col.datetime("Last run"),
                col.bool("On"),
                col.tags("Tags"),
            ],
            page={"skip": 0, "take": 2},
            total=5,
            has_more=True,
            row_command=["server jobs show backup", "server jobs show prune"],
        )
        out.key_value([
            {"key": "Uptime", "value": 7500000, "type": "duration"},
            {"key": "Memory", "value": 1610612736, "type": "bytes"},
            {"key": "State", "value": "running", "type": "status", "tones": {"running": "success"}},
            {"key": "Version", "value": "1.0.0"},
        ])

        def server_panel(inner: CliOutput) -> None:
            inner.key_value([{"key": "Uptime", "value": 250, "type": "duration"}])
            inner.badges([{"label": "node", "tone": "accent"}, {"label": "beta"}])

        out.panel("Server", server_panel, tone="info")
        out.tree([
            {"label": "src", "icon": "folder", "children": [
                {"label": "index.ts", "icon": "file"},
                {"label": "lib", "children": [{"label": "a.ts"}]},
            ]},
            {"label": "README.md"},
        ])
        out.code("SELECT 1;", language="sql", title="Query")
        out.diff("-a\n+b")
        out.sparkline([1, 2.5, 3], title="CPU", unit="%")
        out.bar([{"label": "data", "value": 12, "tone": "warning"}, {"label": "logs", "value": 1.5}],
                title="Disk", unit=" GB")
        out.callout("warning", "2 jobs failed", title="Heads up")
        out.link("https://cli.qodalis.com/docs", "Docs")
        progress = out.progress("Working", id="g1", total=2, value=1)
        progress.done("Finished")
        prompt = (command.args or {}).get("prompt")
        if prompt is True or prompt == "true":
            yes = await out.confirm("Continue?", default=True, flag="yes")
            out.text(f"Answer: {'yes' if yes else 'no'}")
        out.actions([
            {"label": "Restart", "command": "admin restart"},
            {"label": "Logs", "command": "server logs", "tone": "muted"},
        ])
        return 0


#: The bus the demo's commands publish on (set once the server is created).
demo_event_bus: dict = {"current": None}


class CliDemoFailEventProcessor(CliCommandProcessor):
    """``demo fail-event``: publishes ``demo:fail``; the group ``demo.always-fails`` always fails on it, so after its attempts it is a dead letter."""

    @property
    def command(self) -> str:
        return "fail-event"

    @property
    def description(self) -> str:
        return "Publishes demo:fail; the group demo.always-fails fails on it until it is a dead letter"

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int | None:
        bus = demo_event_bus["current"]
        if bus is None:
            return 1
        await bus.publish("demo:fail", {"n": int(time.time() * 1000) % 1000})
        out.success("Published demo:fail. The group demo.always-fails fails on it three times (5 s and 30 s apart), then it is a dead letter: events dead-letters --group demo.always-fails")
        return 0


class CliDemoOrderProcessor(CliCommandProcessor):
    """``demo order``: publishes ``demo:order-placed``, which only holders of ``demo:read`` receive."""

    @property
    def command(self) -> str:
        return "order"

    @property
    def description(self) -> str:
        return "Publishes demo:order-placed (only holders of demo:read receive it)"

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int | None:
        bus = demo_event_bus["current"]
        if bus is None:
            return 1
        await bus.publish("demo:order-placed", {"orderId": f"o-{int(time.time() * 1000) % 10000}", "total": 42})
        out.success("Published demo:order-placed.")
        return 0


class CliDemoCommandProcessor(CliCommandProcessor):
    """``demo``: examples of what a server command can write (``demo output``), and of events (``demo fail-event``, ``demo order``)."""

    @property
    def command(self) -> str:
        return "demo"

    @property
    def description(self) -> str:
        return "Examples of server command output: demo output writes one of every output v2 block"

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return [CliDemoOutputCommandProcessor(), CliDemoFailEventProcessor(), CliDemoOrderProcessor()]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int | None:
        out.text("Usage: demo output [--prompt] | demo fail-event | demo order")
        return None
