"""The lists the tasks steps and filters pick from, each limited to what the caller may see (the service's own access rules): ``tasks.projects`` (the key),
``tasks.statuses``, ``tasks.people`` (the account id), ``tasks.labels`` and ``tasks.tasks`` (the ref, ``RB-42``) take the project's key as the param
``project``."""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Optional

from qodalis_cli_server_abstractions.config import CliChoiceRegistration, CliConfigChoice

from .service import TasksCaller


def _caller_of(request: Any) -> TasksCaller:
    context = request.caller
    who = getattr(context, "caller", None)
    return TasksCaller(can=lambda p: context.has_permission(p) if context is not None else True,
                       user_id=getattr(who, "user_id", None), user_name=getattr(who, "user_name", None))


async def _safely(listing: Callable[[], Awaitable[list[CliConfigChoice]]]) -> list[CliConfigChoice]:
    """What the service refuses the caller (no ``tasks:use``, a project they cannot see, no such project) is an empty list, so a picker degrades to text."""
    try:
        return await listing()
    except Exception:  # noqa: BLE001
        return []


def create_tasks_choices(service: Callable[[], Any]) -> list[CliChoiceRegistration]:
    permission = ["tasks:use", "tasks:admin"]

    def project(request: Any) -> Optional[str]:
        key = (request.params.get("project") or "").strip().upper()
        return key or None

    def query(request: Any) -> dict[str, Any]:
        q = (request.q or "").strip()
        return {"q": q} if q else {}

    async def projects(request: Any) -> list[CliConfigChoice]:
        async def run() -> list[CliConfigChoice]:
            page = await service().list_projects(_caller_of(request), {"page": 1, "size": 50, **query(request)})
            return [CliConfigChoice(value=p["key"], label=f"{p['key']} · {p['name']}", **({"badge": "archived"} if p.get("archivedAt") else {})) for p in page["items"]]

        return await _safely(run)

    async def statuses(request: Any) -> list[CliConfigChoice]:
        async def run() -> list[CliConfigChoice]:
            key = project(request)
            if not key:
                return []
            return [CliConfigChoice(value=s["name"], description=s.get("category")) for s in (await service().list_statuses(_caller_of(request), key))["items"]]

        return await _safely(run)

    async def people(request: Any) -> list[CliConfigChoice]:
        async def run() -> list[CliConfigChoice]:
            key = project(request)
            if not key:
                return []
            page = await service().people_list(_caller_of(request), {"project": key, "page": 1, "size": 50, **query(request)})
            return [CliConfigChoice(value=u["id"], label=u["name"], description=u["id"]) for u in page["items"]]

        return await _safely(run)

    async def labels(request: Any) -> list[CliConfigChoice]:
        async def run() -> list[CliConfigChoice]:
            key = project(request)
            if not key:
                return []
            return [CliConfigChoice(value=x["name"]) for x in (await service().list_labels(_caller_of(request), key))["items"]]

        return await _safely(run)

    async def tasks(request: Any) -> list[CliConfigChoice]:
        async def run() -> list[CliConfigChoice]:
            key = project(request)
            page = await service().list_tasks(_caller_of(request), {"page": 1, "size": 50, **({"project": key} if key else {}), **query(request)})
            return [
                CliConfigChoice(value=t["ref"], label=f"{t['ref']} · {t['title']}", **({"description": t["status"]["name"]} if t.get("status") else {}))
                for t in page["items"]
            ]

        return await _safely(run)

    return [
        CliChoiceRegistration(id="tasks.projects", permission=permission, provider=projects),
        CliChoiceRegistration(id="tasks.statuses", permission=permission, provider=statuses),
        CliChoiceRegistration(id="tasks.people", permission=permission, provider=people),
        CliChoiceRegistration(id="tasks.labels", permission=permission, provider=labels),
        CliChoiceRegistration(id="tasks.tasks", permission=permission, provider=tasks),
    ]
