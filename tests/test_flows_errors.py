"""The error bodies of the flows API."""

from qodalis_server_flows.errors import FlowsError
from qodalis_server_flows.model import RESERVED_FLOW_NAMES


def test_the_body_is_error_message_field_and_the_details():
    err = FlowsError.permission_escalation(["a:b", "c:d"])
    assert (err.status, err.to_body()) == (403, {"error": "permission_escalation", "message": "the flow grants permissions you do not hold: a:b, c:d", "field": "permissions", "permissions": ["a:b", "c:d"]})
    assert FlowsError.conflict(4).to_body() == {"error": "conflict", "message": "the draft was changed by someone else", "draftRevision": 4}
    assert FlowsError.name_taken("x").to_body()["field"] == "name"
    assert FlowsError.not_found("flow").status == 404
    assert FlowsError.invalid_definition([{"code": "no_trigger"}]).to_body()["issues"] == [{"code": "no_trigger"}]
    assert FlowsError.has_active_runs(2).to_body()["runs"] == 2
    assert FlowsError.invalid_yaml([1, 2]).to_body()["errors"] == [1, 2]
    assert "field" not in FlowsError.not_published().to_body()


def test_reserved_flow_names_are_the_routes_below_flows():
    assert RESERVED_FLOW_NAMES == ("steps", "runs", "schema", "yaml", "import", "sources", "stats", "actions", "tasks", "hooks", "validate")
