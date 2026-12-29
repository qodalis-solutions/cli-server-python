"""The errors of the job definitions API: ``{error, message, field?, ...details}`` with an HTTP status."""

from __future__ import annotations

from typing import Any, Optional


class JobDefinitionError(Exception):
    """``status`` is the HTTP status, ``code`` the ``error`` of the answer, ``details`` the extra members merged into the answer."""

    def __init__(self, status: int, code: str, message: str, field: Optional[str] = None, details: Optional[dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.status, self.code, self.message, self.field, self.details = status, code, message, field, details

    def to_body(self) -> dict[str, Any]:
        body: dict[str, Any] = {"error": self.code, "message": self.message}
        if self.field:
            body["field"] = self.field
        if self.details:
            body.update(self.details)
        return body

    @staticmethod
    def forbidden(permission: str) -> "JobDefinitionError":
        return JobDefinitionError(403, "forbidden", f"requires {permission}", None, {"permission": permission})

    @staticmethod
    def not_found(what: str = "job") -> "JobDefinitionError":
        return JobDefinitionError(404, "not_found", f"{what} not found")

    @staticmethod
    def invalid_field(field: str, message: str) -> "JobDefinitionError":
        return JobDefinitionError(400, "invalid_field", message, field)

    @staticmethod
    def invalid_input(field: str, message: str) -> "JobDefinitionError":
        return JobDefinitionError(400, "invalid_input", message, field or None)

    @staticmethod
    def invalid_definition(issues: list[dict[str, Any]]) -> "JobDefinitionError":
        return JobDefinitionError(400, "invalid_definition", f"the definition has errors: {issues[0]['message']}" if issues else "the definition has errors", None, {"issues": issues})

    @staticmethod
    def flows_required(message: str) -> "JobDefinitionError":
        return JobDefinitionError(400, "flows_required", message)

    @staticmethod
    def invalid_yaml(errors: list[Any]) -> "JobDefinitionError":
        return JobDefinitionError(400, "invalid_yaml", "the YAML has errors", None, {"errors": errors})

    @staticmethod
    def name_taken(name: str) -> "JobDefinitionError":
        return JobDefinitionError(409, "name_taken", f"the job name {name} is taken", "name")

    @staticmethod
    def conflict(revision: int) -> "JobDefinitionError":
        return JobDefinitionError(409, "conflict", "the job was changed by someone else", None, {"revision": revision})

    @staticmethod
    def code_job() -> "JobDefinitionError":
        return JobDefinitionError(409, "code_job", "this job comes from a file or from code: it cannot be changed here")

    @staticmethod
    def runner_escalation(flow: str) -> "JobDefinitionError":
        return JobDefinitionError(403, "permission_escalation", f"you may not start the flow {flow}, so you cannot save a job that starts it", "run.flow", {"flow": flow})

    @staticmethod
    def permission_escalation(permissions: list[str]) -> "JobDefinitionError":
        return JobDefinitionError(403, "permission_escalation", f"the job grants permissions you do not hold: {', '.join(permissions)}", "permissions", {"permissions": permissions})
