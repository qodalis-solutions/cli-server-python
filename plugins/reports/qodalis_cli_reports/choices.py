"""``reports`` (the reports the caller may see, by id, the title as label) and ``reports.formats`` (the formats the server makes: csv, xlsx, pdf...), for
``reports:read``."""

from __future__ import annotations

from typing import Any, Callable

from qodalis_cli_server_abstractions.config import CliChoiceRegistration, CliConfigChoice

from .records import ReportsCaller


def create_reports_choices(service: Callable[[], Any]) -> list[CliChoiceRegistration]:
    async def reports(request: Any) -> list[CliConfigChoice]:
        context = request.caller
        who = getattr(context, "caller", None)
        caller = ReportsCaller(name=getattr(who, "user_name", None), user_id=getattr(who, "user_id", None), signed_in=who is not None,
                               can_fn=(lambda p: context.has_permission(p)) if context is not None else None)
        q = (request.q or "").strip()
        page = await service().list_reports({"size": 50, "page": 1, **({"q": q} if q else {})}, caller)
        return [CliConfigChoice(value=r["id"], label=r.get("title") or r["id"], description=r["id"], **({"group": r["category"]} if r.get("category") else {})) for r in page["items"]]

    def formats(request: Any) -> list[CliConfigChoice]:
        caps = service().capabilities()["reports"]
        return [
            *[CliConfigChoice(value=f["format"], label=f.get("title") or f["format"]) for f in caps["formats"]],
            *[CliConfigChoice(value=f, label=f, badge="worker") for f in caps["queuedFormats"]],
        ]

    return [
        CliChoiceRegistration(id="reports", permission="reports:read", provider=reports),
        CliChoiceRegistration(id="reports.formats", permission="reports:read", provider=formats),
    ]
