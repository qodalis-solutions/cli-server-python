"""The events the flows plugin publishes (its event catalog entries; source ``flows``)."""

from __future__ import annotations

from qodalis_cli_server_abstractions import CliEventDeclaration

_RUN = {"flowId": "f1", "name": "big-orders", "runId": "r1", "status": "completed"}
_FLOW = {"flowId": "f1", "name": "big-orders"}


def _event(type_: str, description: str, sample: dict, permission: str = "flows:read") -> CliEventDeclaration:
    return CliEventDeclaration(type_, description, "Flows", permission, sample=sample)


FLOWS_EVENTS: list[CliEventDeclaration] = [
    _event("flow:created", "A flow was created or duplicated", _FLOW),
    _event("flow:updated", "A flow draft was saved or restored", _FLOW),
    _event("flow:deleted", "A flow was deleted", _FLOW),
    _event("flow:published", "A version of a flow was published", {**_FLOW, "version": 2}),
    _event("flow:enabled", "A flow was enabled: its automatic triggers act", _FLOW),
    _event("flow:disabled", "A flow was disabled", _FLOW),
    _event("flow:run-started", "A run of a flow started", {**_RUN, "status": "running"}),
    _event("flow:run-waiting", "A run is waiting (a wait step or a retry)", {**_RUN, "status": "waiting"}),
    _event("flow:run-completed", "A run completed", _RUN),
    _event("flow:run-failed", "A run failed or timed out (status failed or timed_out)",
           {**_RUN, "status": "failed", "error": {"code": "command_failed", "message": "exit 1", "nodeId": "notify"}}),
    _event("flow:run-cancelled", "A run was cancelled", {**_RUN, "status": "cancelled"}),
    _event("flow:source-error", "A flow definition source failed to load",
           {"source": "files", "detail": "flows/a.flow.yaml", "message": "line 3, column 1: bad key"}, "flows:admin"),
]
