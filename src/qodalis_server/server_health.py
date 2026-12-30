"""Server health, core side: the built-in attention contributor for failing outside services and the ``attention``
command.  The shared types are in ``qodalis_server_abstractions`` (``server_health``)."""

from __future__ import annotations

from qodalis_server_abstractions import (
    QdAttentionItem,
    QdAttentionService,
    CliCommandProcessor,
    CliOutput,
    CliProcessCommand,
    QdServiceHealth,
    IQdAttentionProvider,
    col,
)

#: The ``source`` of the outside-services contributor.
SERVICES_SOURCE = "services"


class ServicesAttentionProvider(IQdAttentionProvider):
    """One ``error`` item per failing outside service: "<name> failing", the last error, the last failure's time."""

    source = SERVICES_SOURCE

    def __init__(self, health: QdServiceHealth) -> None:
        self._health = health

    async def get(self) -> list[QdAttentionItem]:
        return [
            QdAttentionItem(
                id=f"service:{s['id']}", level="error", title=f"{s['name']} failing",
                detail=s["lastError"], time=s["lastFailureAt"], source=SERVICES_SOURCE,
            )
            for s in self._health.failing()
        ]


class CliAttentionCommandProcessor(CliCommandProcessor):
    """``attention``: what needs attention (level, title, detail, count), errors first."""

    command = "attention"
    read_only = True
    description = "Lists what needs attention: failing outside services, failing jobs, ..."
    #: As ``admin``: the permission of the Console and its status.
    required_permissions = ["admin:access"]

    def __init__(self, attention: QdAttentionService) -> None:
        self._attention = attention

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> None:
        items = (await self._attention.get())["items"]
        if not items:
            return out.info("Nothing needs attention.")
        out.info(f"{len(items)} item(s) need attention")
        out.table(
            [[i["level"], i["title"], i.get("detail") or "", i.get("count")] for i in items],
            [
                col.status("Level", {"error": "error", "warning": "warning"}),
                col.text("Title"),
                col.text("Detail"),
                col.number("Count"),
            ],
        )
