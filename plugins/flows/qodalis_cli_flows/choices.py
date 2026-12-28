"""The lists forms and flow steps pick from: ``flows`` (a flow by name, for ``flows:read``) and ``flows.cache-namespaces`` (the namespaces the
``cache.invalidate`` step may name: ``flows.steps`` and the option ``cacheNamespaces``; for who edits flows)."""

from __future__ import annotations

from typing import Any, Callable

from qodalis_cli_server_abstractions.config import CliChoiceRegistration, CliConfigChoice

from .service import FlowsCaller, FlowsPermissions
from .steps.cache_invalidate import allowed_cache_namespaces


def create_flows_choices(service: Callable[[], Any], cache_namespaces: Callable[[], list[str]]) -> list[CliChoiceRegistration]:
    async def flows(request: Any) -> list[CliConfigChoice]:
        context = request.caller
        who = getattr(context, "caller", None)
        caller = FlowsCaller(can=lambda p: context.has_permission(p) if context is not None else True,
                             user_id=getattr(who, "user_id", None), user_name=getattr(who, "user_name", None))
        q = (request.q or "").strip()
        page = await service().list(caller, {"size": 50, "page": 1, **({"q": q} if q else {})})
        return [
            CliConfigChoice(value=f["name"], label=f.get("title") or f["name"], description=f.get("description") or f["name"], **({"badge": "disabled"} if f.get("enabled") is False else {}))
            for f in page["items"]
        ]

    def namespaces(request: Any) -> list[CliConfigChoice]:
        return [CliConfigChoice(value=n) for n in allowed_cache_namespaces(cache_namespaces())]

    return [
        CliChoiceRegistration(id="flows", permission=FlowsPermissions.read, provider=flows),
        CliChoiceRegistration(id="flows.cache-namespaces", permission=[FlowsPermissions.edit, FlowsPermissions.cache, FlowsPermissions.admin, "config:read"], provider=namespaces),
    ]
