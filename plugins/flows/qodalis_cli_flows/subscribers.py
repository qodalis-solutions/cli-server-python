"""What the groups ``flows.triggers`` and ``flows.waits`` do (contract 26.1), for ``GET /events/subscribers``: one ``flow`` per enabled, published flow
with an event trigger, one ``flow-wait`` per flow and awaited type that has waiting runs.  Read on every request; a caller without ``flows:read``
sees the entries without the flow's id, title and link."""

from __future__ import annotations

from typing import Any, Callable
from urllib.parse import quote

from qodalis_cli_server_abstractions.events import CliEventSubscriberDraft

#: The most ``flow-wait`` entries one answer holds (contract 26.1).
MAX_WAIT_SUBSCRIBERS = 200
READ = "flows:read"


def register_flow_subscribers(registrar: Any, store: Callable[[], Any], plugin_triggers: Callable[[], list] = lambda: []) -> Callable[[], None]:
    async def triggers() -> list:
        return [*[
            CliEventSubscriberDraft("flow", row["trigger"]["event"], id=row["id"], title=row["name"], link=f"/flows/{quote(str(row['id']), safe='')}", read_permission=READ)
            for row in await store().list_trigger_flows()
            if row["trigger"].get("type") == "trigger.event" and row["trigger"].get("event")
        ],
            # The flows with a trigger type another plugin adds (``trigger.task``) listen to the events that trigger names
            *[CliEventSubscriberDraft("flow", pattern, id=flow["id"], title=flow["name"], link=f"/flows/{quote(str(flow['id']), safe='')}", read_permission=READ)
              for flow in plugin_triggers() for pattern in flow["patterns"]]]

    async def waits() -> list:
        return [
            CliEventSubscriberDraft("flow-wait", w["type"], id=w["flowId"], title=w["flowName"], link=f"/flows/{quote(str(w['flowId']), safe='')}", count=w["count"], read_permission=READ)
            for w in await store().event_wait_counts(MAX_WAIT_SUBSCRIBERS)
        ]

    off_triggers = registrar.register("flows.triggers", triggers)
    off_waits = registrar.register("flows.waits", waits)

    def unregister() -> None:
        off_triggers()
        off_waits()

    return unregister
