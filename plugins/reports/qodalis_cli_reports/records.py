"""Records, permissions and caller of the reports plugin (the parts of contract sections 6, 9-11 that are not the engine's model)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Union

try:
    from qodalis_cli_server_abstractions import DataExplorerCaller
except ImportError:  # pragma: no cover - older abstractions package
    from types import SimpleNamespace as DataExplorerCaller  # type: ignore[assignment]


class ReportsPermissions:
    READ = "reports:read"
    RUN = "reports:run"
    WRITE = "reports:write"
    SCHEDULE = "reports:schedule"
    ADMIN = "reports:admin"


@dataclass
class ReportsCaller:
    """Who acts: the signed-in user with their permissions, or (a server without sign-in, a job) code that may do everything
    (``can_fn`` is ``None``)."""

    name: Optional[str] = None
    user_id: Optional[str] = None
    signed_in: bool = False
    can_fn: Optional[Callable[[str], bool]] = None
    #: The caller as the data explorer service knows them (``can_query``).
    explorer: Any = field(default_factory=DataExplorerCaller)
    ip: Optional[str] = None

    def can(self, permission: str) -> bool:
        return True if self.can_fn is None else bool(self.can_fn(permission))

    def renamed(self, name: Optional[str]) -> "ReportsCaller":
        return ReportsCaller(name, self.user_id, self.signed_in, self.can_fn, self.explorer, self.ip)


SYSTEM_CALLER = ReportsCaller()

#: ``{ kind: 'hook' } | { kind: 'messaging', channel, to, attach } | None``
ScheduleDelivery = Optional[Dict[str, Any]]


@dataclass
class DeliveredFile:
    """A file made by a scheduled run, as the delivery hook gets it."""

    format: str
    name: str
    size: int
    content_type: str
    bytes: bytes
    #: A signed link to the stored file.
    url: str


class ICliReportDelivery:
    """The host's own delivery of a scheduled run (``delivery: { kind: 'hook' }``): ``deliver(run, files, schedule)``, sync or async."""

    def deliver(self, run: Dict[str, Any], files: List[DeliveredFile], schedule: Dict[str, Any]) -> Union[None, Awaitable[None]]:
        raise NotImplementedError


def to_stored_run(run: Dict[str, Any], keep_rows: bool) -> Dict[str, Any]:
    """A run as stored: ``data`` (rows by dataset) only when it was exported or scheduled (contract section 6)."""
    datasets = {}
    for k, d in run["datasets"].items():
        item = {"columns": d["columns"], "rowCount": d["rowCount"], "truncated": d["truncated"]}
        if d.get("error"):
            item["error"] = d["error"]
        datasets[k] = item
    return {
        "id": run["id"], "reportId": run["reportId"], "reportVersion": run["reportVersion"], "status": run["status"],
        "trigger": run["trigger"], "user": run.get("user"), "params": run["params"], "timeZone": run["timeZone"],
        "startedAt": run["startedAt"], "duration": run["duration"],
        "summary": {"reportTitle": run["reportTitle"], "datasets": datasets, "stats": run["stats"], "charts": run["charts"], "texts": run["texts"]},
        "data": {k: d["rows"] for k, d in run["datasets"].items()} if keep_rows else None,
        "files": run["files"],
    }


def from_stored_run(s: Dict[str, Any]) -> Dict[str, Any]:
    """The run back from its stored form; without rows ``rowsKept`` is false and the datasets have no rows."""
    data = s.get("data")
    run: Dict[str, Any] = {
        "id": s["id"], "reportId": s["reportId"], "reportVersion": s["reportVersion"], "reportTitle": s["summary"]["reportTitle"],
        "params": s["params"], "timeZone": s["timeZone"], "status": s["status"], "startedAt": s["startedAt"], "duration": s["duration"],
    }
    if s.get("user"):
        run["user"] = s["user"]
    run.update({
        "trigger": s["trigger"],
        "datasets": {k: {**d, "rows": (data or {}).get(k, [])} for k, d in s["summary"]["datasets"].items()},
        "charts": s["summary"]["charts"], "stats": s["summary"]["stats"], "texts": s["summary"]["texts"],
        "files": s["files"], "rowsKept": data is not None,
    })
    return run
