"""The config schema check (the JSON Schema subset of contract section 7): codes, dotted fields, formats."""

from __future__ import annotations

from qodalis_server_flows.steps.check_config import check_config, check_input, check_rendered_config, cron_problem, is_time_zone

SCHEMA = {
    "type": "object",
    "required": ["name"],
    "properties": {
        "name": {"type": "string"},
        "n": {"type": "integer", "minimum": 1, "maximum": 5},
        "x": {"type": "number"},
        "on": {"type": "boolean"},
        "mode": {"type": "string", "enum": ["a", "b"]},
        "list": {"type": "array", "items": {"type": "string"}},
        "free": {"type": "object"},
        "nested": {"type": "object", "properties": {"inner": {"type": "string"}}, "required": ["inner"]},
        "cond": {"type": "string", "format": "expression"},
        "any": {},
    },
}


def codes(config):
    return [f"{i['code']}:{i['field']}" for i in check_config(SCHEMA, config)]


def test_a_valid_config_has_no_issue():
    assert codes({"name": "x", "n": 3, "x": 1.5, "on": True, "mode": "a", "list": ["a"], "free": {"k": [1, {"z": "ok"}]}, "nested": {"inner": "i"}, "cond": "a > 1", "any": [1, "two"]}) == []


def test_missing_field_a_required_field_absent_null_or_empty_also_nested():
    assert codes({}) == ["missing_field:name"]
    assert codes({"name": None}) == ["missing_field:name"]
    assert codes({"name": ""}) == ["missing_field:name"]
    assert codes({"name": "x", "nested": {}}) == ["missing_field:nested.inner"]


def test_invalid_field_type_enum_range_and_unknown_key_with_dotted_paths():
    assert codes({"name": 5}) == ["invalid_field:name"]
    assert sorted(codes({"name": "x", "n": 6, "x": "a", "on": "true", "mode": "c"})) == ["invalid_field:mode", "invalid_field:n", "invalid_field:on", "invalid_field:x"]
    assert codes({"name": "x", "n": 1.5}) == ["invalid_field:n"]
    assert codes({"name": "x", "n": 2.0}) == []
    assert codes({"name": "x", "list": ["a", 2]}) == []  # a number in a list of strings is accepted (section 7)
    assert codes({"name": "x", "list": ["a", True]}) == ["invalid_field:list.1"]
    assert codes({"name": "x", "free": "no"}) == ["invalid_field:free"]
    assert codes({"name": "x", "extra": 1}) == ["invalid_field:extra"]
    assert codes({"name": "x", "nested": {"inner": "i", "more": 1}}) == ["invalid_field:nested.more"]
    assert check_config({**SCHEMA, "additionalProperties": True}, {"name": "x", "extra": 1}) == []


def test_a_bool_is_not_a_number_or_an_integer_in_a_config():
    assert codes({"name": "x", "n": True}) == ["invalid_field:n"]
    assert codes({"name": "x", "x": False}) == ["invalid_field:x"]


def test_invalid_expression_an_expression_field_and_a_placeholder_in_any_string_with_the_dotted_path():
    assert codes({"name": "x", "cond": "a >"}) == ["invalid_expression:cond"]
    assert sorted(codes({"name": "a {{ b +", "free": {"deep": ["{{ ) }}"]}})) == ["invalid_expression:free.deep.0", "invalid_expression:name"]
    assert codes({"name": "a {{ b }} c"}) == []
    message = check_config(SCHEMA, {"name": "x", "cond": "a >"})[0]["message"]
    assert message.startswith("cond: ") and message.endswith("(position 4)")


def test_cron_time_zone_and_duration_formats():
    formats = {"type": "object", "properties": {"c": {"type": "string", "format": "cron"}, "z": {"type": "string", "format": "time-zone"}, "d": {"type": "string", "format": "duration"}}}

    def bad(config):
        return [i["field"] for i in check_config(formats, config)]

    assert bad({"c": "*/5 0-6 1,15 * 1-5", "z": "Europe/Bucharest", "d": "1.5h"}) == []
    assert bad({"c": "* * * *", "z": "Mars/Base", "d": "5"}) == ["c", "z", "d"]
    # a placeholder is rendered later and checked then
    assert bad({"c": "{{ vars.cron }}", "z": "{{ vars.zone }}", "d": "{{ vars.d }}"}) == []


def test_a_rendered_config_is_data_formats_apply_and_an_expression_field_holds_any_value():
    formats = {"type": "object", "required": ["cond"], "properties": {"cond": {"type": "string", "format": "expression"}, "c": {"type": "string", "format": "cron"}, "t": {"type": "string"}}}
    assert check_rendered_config(formats, {"cond": True, "c": "* * * * *", "t": "{{ not a template"}) == []
    assert [i["field"] for i in check_rendered_config(formats, {"cond": 5, "c": "nope"})] == ["c"]


def test_cron_problem_five_fields_of_digits_and_star_slash_comma_dash_within_range():
    for ok in ["* * * * *", "0 0 * * 0", "*/15 9-17 * * 1-5", "0,30 * 1 1 7", "5/10 * * * *"]:
        assert cron_problem(ok) is None, ok
    for bad in ["* * * *", "* * * * * *", "60 * * * *", "* 24 * * *", "* * 0 * *", "* * * 13 *", "* * * * 8", "5-1 * * * *", "*/0 * * * *", "? * * * *", "@daily", "L * * * *", "* * * JAN *", "* * * * MON", "١ * * * *"]:
        assert cron_problem(bad) is not None, bad


def test_is_time_zone_iana_names_only():
    assert is_time_zone("UTC") is True
    assert is_time_zone("America/New_York") is True
    assert is_time_zone("Nowhere/City") is False
    assert is_time_zone("") is False
    assert is_time_zone("../etc/passwd") is False
    assert is_time_zone("America") is False


def test_check_input_first_problem_with_its_field():
    schema = {"type": "object", "required": ["a"], "properties": {"a": {"type": "integer", "minimum": 1}, "t": {"type": "string"}}, "additionalProperties": False}
    assert check_input(schema, {"a": 2, "t": "{{ x }}"}) is None
    assert check_input(schema, {}) == {"field": "a", "message": "a is required"}
    assert check_input(schema, {"a": 0}) == {"field": "a", "message": "a must be at least 1"}
    assert check_input(schema, {"a": 1, "z": 1})["field"] == "z"
    assert check_input(schema, [])["message"] == "the input must be an object"
