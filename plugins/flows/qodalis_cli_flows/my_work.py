"""The flows plugin's My work provider (spec section 19): kind ``approval``, one item per open task for people the person may act on, linking to its
page in Approvals.  A person without ``flows:tasks`` has none.  Acting on an item happens in flows' own page and routes."""

from __future__ import annotations

from typing import Any

from qodalis_cli_server_abstractions import MyWorkProvider

__all__ = ["APPROVAL_EVENTS", "approval_url", "approvals_provider"]

#: The event types that open or close a flow task (a person's Approvals): the tasks plugin drops its cached My work counts when one is published.
APPROVAL_EVENTS = ["flow:task-created", "flow:task-completed", "flow:task-cancelled", "flow:task-expired", "flow:task-claimed"]


def approval_url(task_id: str) -> str:
    """Where a task for people is shown in the Console (a link in a notification, a My work item)."""
    return f"/x/flows/tasks/{task_id}"


def approvals_provider(tasks: Any) -> MyWorkProvider:
    async def list_(user: Any, query: dict[str, Any]) -> list[dict[str, Any]]:
        if "approval" not in query["kinds"] or not user.can("flows:tasks"):
            return []
        page = await tasks.list(user, {"status": "open", "page": 1, "size": max(1, min(100, query["limit"]))})
        # A task someone else claimed is not one this person may act on: it is theirs to answer
        return [
            {"kind": "approval", "id": t["id"], "title": t["title"], "subtitle": t["flowName"], "url": approval_url(t["id"]), "dueAt": t.get("dueAt"), "priority": None,
             "state": "claimed" if t.get("claimedBy") else "open", "source": "flows", "createdAt": t["createdAt"]}
            for t in page["items"] if not t.get("claimedBy") or t["claimedBy"]["id"] == user.user_id
        ]

    async def count(user: Any) -> dict[str, int]:
        if not user.can("flows:tasks"):
            return {"approval": 0}
        return {"approval": await tasks.count_actable(user)}

    return MyWorkProvider(source="flows", kinds=["approval"], list=list_, count=count, invalidate_on=list(APPROVAL_EVENTS))
