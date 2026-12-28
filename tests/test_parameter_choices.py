"""A ``select`` parameter takes ``choices`` (a provider of the server) instead of ``options``.

Ported from the parameter part of cli-server-node ``8d084657`` (``definitions/parameters.ts``)."""

from __future__ import annotations

from qodalis_cli_server_abstractions.definitions.parameters import check_parameter_values, parameters_to_schema, validate_parameters


def test_a_select_with_choices_validates_canonicalizes_and_passes_through_to_the_schema():
    params = [{"name": "project", "type": "select", "choices": {"provider": "tasks.projects", "allowCustom": True}}]
    assert validate_parameters(params) == []
    schema = parameters_to_schema(params)
    assert schema["properties"]["project"] == {"type": "string", "choices": {"provider": "tasks.projects", "allowCustom": True}, "title": "project"}
    assert check_parameter_values(params, {"project": "{{ trigger.data.p }}"}) == {"project": "{{ trigger.data.p }}"}


def test_options_and_choices_together_or_choices_on_another_type_are_refused():
    assert validate_parameters([{"name": "a", "type": "select", "options": ["x"], "choices": {"provider": "p"}}])
    assert validate_parameters([{"name": "a", "type": "string", "choices": {"provider": "p"}}])
    assert validate_parameters([{"name": "a", "type": "select", "choices": {"provider": "Bad Id"}}])
