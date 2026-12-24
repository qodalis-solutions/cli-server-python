"""The errors of the flows API: ``{error, message, field?, ...details}`` with an HTTP status."""

from __future__ import annotations

from typing import Any, Optional

__all__ = ["FlowsError"]


class FlowsError(Exception):
    """``status`` is the HTTP status, ``code`` the ``error`` of the answer, ``details`` the extra members the code carries
    (``issues``, ``draftRevision``, ...), merged into the answer."""

    def __init__(self, status: int, code: str, message: str, field: Optional[str] = None, details: Optional[dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.field = field
        self.details = details

    def to_body(self) -> dict[str, Any]:
        """The JSON body of the answer."""
        body: dict[str, Any] = {"error": self.code, "message": self.message}
        if self.field:
            body["field"] = self.field
        if self.details:
            body.update(self.details)
        return body

    @staticmethod
    def forbidden(permission: str) -> "FlowsError":
        return FlowsError(403, "forbidden", f"requires {permission}", None, {"permission": permission})

    @staticmethod
    def not_found(what: str) -> "FlowsError":
        return FlowsError(404, "not_found", f"{what} not found")

    @staticmethod
    def invalid_field(field: str, message: str) -> "FlowsError":
        return FlowsError(400, "invalid_field", message, field)

    @staticmethod
    def name_taken(name: str) -> "FlowsError":
        return FlowsError(409, "name_taken", f"the flow name {name} is taken", "name")

    @staticmethod
    def conflict(draft_revision: int) -> "FlowsError":
        return FlowsError(409, "conflict", "the draft was changed by someone else", None, {"draftRevision": draft_revision})

    @staticmethod
    def code_flow() -> "FlowsError":
        return FlowsError(409, "code_flow", "this flow comes from code or a file: it cannot be changed here (duplicate it for an editable copy)")

    @staticmethod
    def has_active_runs(runs: int) -> "FlowsError":
        return FlowsError(409, "has_active_runs", f"the flow has {runs} unfinished run(s): use force to cancel them and delete it", None, {"runs": runs})

    @staticmethod
    def invalid_definition(issues: list[dict[str, Any]]) -> "FlowsError":
        return FlowsError(400, "invalid_definition", "the definition has errors", None, {"issues": issues})

    @staticmethod
    def permission_escalation(permissions: list[str]) -> "FlowsError":
        return FlowsError(403, "permission_escalation", f"the flow grants permissions you do not hold: {', '.join(permissions)}", "permissions", {"permissions": permissions})

    @staticmethod
    def nothing_to_publish() -> "FlowsError":
        return FlowsError(400, "nothing_to_publish", "the draft is the published definition")

    @staticmethod
    def not_published() -> "FlowsError":
        return FlowsError(400, "not_published", "the flow has no published version")

    @staticmethod
    def invalid_input(field: Optional[str], message: str) -> "FlowsError":
        return FlowsError(400, "invalid_input", message, field)

    @staticmethod
    def flow_busy(message: str) -> "FlowsError":
        return FlowsError(409, "flow_busy", message)

    @staticmethod
    def not_cancellable() -> "FlowsError":
        return FlowsError(400, "not_cancellable", "the run is finished")

    @staticmethod
    def not_retryable() -> "FlowsError":
        return FlowsError(400, "not_retryable", "only a failed or timed out run can be retried")

    @staticmethod
    def invalid_yaml(errors: list[Any]) -> "FlowsError":
        return FlowsError(400, "invalid_yaml", f"the YAML has {len(errors)} problem(s); nothing was imported", None, {"errors": errors})
