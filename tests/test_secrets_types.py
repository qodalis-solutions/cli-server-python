"""Secret names as paths, the six types and their fields, canonical JSON, addressing a field (``secret://name#field``) and the update of fields: every
case of the shared fixture sections ``secretPaths`` and ``secretFields``."""

from __future__ import annotations

import base64
import json
import os
import re

import pytest

from qodalis_cli.secrets.secret_types import build_secret_content, canonical_json, read_secret_field, secret_sealed_limit
from qodalis_cli_server_abstractions import (
    CLI_SECRET_RESERVED_NAMES,
    SecretFieldsError,
    SecretTooLargeError,
    is_valid_secret_name,
    parse_secret_reference,
    secret_folder_of,
    secret_leaf_of,
)

with open(os.path.join(os.path.dirname(__file__), "fixtures", "2026-12-28-connections-and-secrets-vectors.json"), encoding="utf-8") as _f:
    FIXTURE = json.load(_f)
PATHS = FIXTURE["secretPaths"]
FIELDS = FIXTURE["secretFields"]


def build(x):
    """Expands the fixture's ``{ repeat, times }``, ``{ join, with }``, ``{ base64Of, times }`` and ``{ generate }`` shorthands."""
    if isinstance(x, list):
        return [build(i) for i in x]
    if isinstance(x, dict):
        if "repeat" in x:
            return str(x["repeat"]) * x["times"]
        if "join" in x:
            return x["with"].join(build(p) for p in x["join"])
        if "base64Of" in x:
            return base64.b64encode((str(x["base64Of"]) * x["times"]).encode()).decode()
        if "generate" in x:
            return {f"{x['generate']['prefix']}{i}": "v" for i in range(x["generate"]["keys"])}
        return {k: build(v) for k, v in x.items()}
    return x


def sealed_of(type_, f):
    """The sealed string of a case the way the vault makes it, for addressing cases (no validation)."""
    return str(f["value"]) if type_ == "text" else canonical_json(f["$"]) if type_ == "json" else canonical_json(f)


@pytest.mark.parametrize("case", PATHS["cases"], ids=lambda c: str(build(c["name"]))[:40])
def test_secret_names_are_paths(case):
    assert is_valid_secret_name(build(case["name"])) is case["valid"], case.get("why") or case.get("note") or ""


def test_anything_that_is_not_a_string_is_refused():
    for v in (None, 5, {}, []):
        assert is_valid_secret_name(v) is False


def test_folder_and_leaf_of_a_name():
    for f in PATHS["folders"]:
        assert secret_folder_of(f["name"]) == f["folder"]
        assert secret_leaf_of(f["name"]) == f["leaf"]


def test_lists_the_names_that_are_routes_of_the_api():
    assert list(CLI_SECRET_RESERVED_NAMES) == PATHS["reservedNames"]


@pytest.mark.parametrize("i", range(len(FIELDS["canonicalJson"]["cases"])))
def test_canonical_json_of_fields(i):
    c = FIELDS["canonicalJson"]["cases"][i]
    assert canonical_json(c["fields"]) == c["canonical"]


@pytest.mark.parametrize("i", range(len(FIELDS["canonicalJson"]["json"])))
def test_canonical_json_of_a_document(i):
    c = FIELDS["canonicalJson"]["json"][i]
    assert canonical_json(c["doc"]) == c["canonical"]


def test_canonical_json_keeps_the_order_of_the_keys_and_never_adds_whitespace():
    assert canonical_json({"b": 1, "a": [1, {"d": 2, "c": 3}]}) == '{"b":1,"a":[1,{"d":2,"c":3}]}'


def test_canonical_json_puts_integer_keys_first_prints_numbers_and_escapes_as_javascript():
    assert canonical_json({"b": 1, "2": 2, "1": 3}) == '{"1":3,"2":2,"b":1}'
    assert canonical_json([1.0, 2.50, 1e21, True, None, "é\u2028\x7f/"]) == '[1,2.5,1e+21,true,null,"é\u2028\x7f/"]'
    assert canonical_json("\x01\n\"\\") == '"\\u0001\\n\\"\\\\"'


def test_knows_the_limits_of_the_fixture():
    for type_, limit in FIELDS["limits"].items():
        assert secret_sealed_limit(type_) == limit


def _label(i, c):
    return f"{c['type']}-{i + 1}"


@pytest.mark.parametrize("i", range(len(FIELDS["types"])), ids=lambda i: _label(i, FIELDS["types"][i]))
def test_the_fields_of_each_type(i):
    c = FIELDS["types"][i]
    given = build(c["fields"])
    if c.get("valid"):
        content = build_secret_content(c["type"], given)
        if "sealed" in c:
            assert content.sealed == build(c["sealed"])
        if c.get("certificate"):
            assert content.certificate == c["certificate"]
        else:
            assert content.certificate is None
        if c.get("file"):
            assert content.file == c["file"]
        return
    if c.get("tooLarge"):
        with pytest.raises(SecretTooLargeError):
            build_secret_content(c["type"], given)
        return
    with pytest.raises(SecretFieldsError) as err:
        build_secret_content(c["type"], given)
    assert sorted(err.value.fields.keys()) == sorted(c["invalidFields"])
    # an error names fields and never repeats a value
    assert not re.search(r"correct-horse|BEGIN (EC |ENCRYPTED )?PRIVATE KEY", json.dumps(err.value.fields))


def test_the_names_of_the_fields_are_what_a_list_shows():
    assert build_secret_content("text", {"value": "x"}).field_names == []
    assert build_secret_content("login", {"username": "a", "password": "b"}).field_names == ["username", "password"]
    assert build_secret_content("json", {"$": {"smtp": {"user": "u"}, "list": [1]}}).field_names == ["smtp", "list"]
    assert build_secret_content("json", {"$": [1]}).field_names == []
    assert build_secret_content("file", {"content": "aGVsbG8="}).field_names == ["content", "fileName", "contentType"]


@pytest.mark.parametrize("i", range(len(FIELDS["merge"])))
def test_updating_the_fields(i):
    c = FIELDS["merge"][i]
    before = build(c["before"])
    if "after" in c:
        content = build_secret_content(c["type"], build(c["patch"]), before)
        assert content.fields == build(c["after"])
        # the order is part of the contract
        assert list(content.fields.keys()) == list(build(c["after"]).keys())
        return
    with pytest.raises(SecretFieldsError) as err:
        build_secret_content(c["type"], build(c["patch"]), before)
    assert sorted(err.value.fields.keys()) == sorted(c["invalidFields"])


@pytest.mark.parametrize("i", range(len(FIELDS["addressing"])))
def test_addressing_a_field(i):
    c = FIELDS["addressing"][i]
    assert read_secret_field(c["type"], sealed_of(c["type"], c["fields"]), c.get("field")) == c["expected"]


@pytest.mark.parametrize("c", FIELDS["references"], ids=lambda c: c["reference"])
def test_references(c):
    got = parse_secret_reference(c["reference"])
    if c.get("notAReference"):
        assert got is None
        return
    assert got == {"name": c["name"], **({"field": c["field"]} if "field" in c else {})}
