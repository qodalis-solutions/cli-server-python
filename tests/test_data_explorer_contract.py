"""The data explorer workbench contract: the Mongo query reader and value normalisation (shared vectors)."""

from __future__ import annotations

import base64
import datetime
import decimal
import json
from pathlib import Path
from typing import Any

import pytest
from qodalis_cli_server_abstractions import (
    MONGO_READ_OPERATIONS,
    MONGO_WRITE_OPERATIONS,
    DataExplorerBrowseResult,
    DataExplorerObject,
    DataExplorerResult,
    IDataExplorerProvider,
    RelaxedJsonSyntaxError,
    normalize_value,
    parse_mongo_query,
    parse_relaxed_json,
    provider_implements,
    to_wire,
)

from .data_explorer_vector_helpers import VECTORS_NAME, VECTORS_PATH, load_vectors, same

VECTORS = load_vectors()


def test_the_vectors_file_has_every_section_and_the_expected_size() -> None:
    sizes = {k: len(v) for k, v in VECTORS.items()}
    assert sizes == {
        "mongoQueries": 40,
        "relaxedJson": 33,
        "values": 23,
        "sqlStatements": 88,
        "writeKinds": 643,
        "confirmationEstimates": 270,
        "policyRegressions": 7421,
        "redisCommands": 6,
        "canonicalJson": 5,
        "redisQuoting": 21,
    }
    assert sum(sizes.values()) == 8550


def test_the_fixture_is_the_spec_file_when_the_spec_is_reachable() -> None:
    root = Path(__file__).resolve().parents[2]
    candidates = [
        root / folder / "docs" / "superpowers" / "specs" / VECTORS_NAME for folder in ("web-cli", "wt-dx-web-cli")
    ]
    spec = next((c for c in candidates if c.is_file()), None)
    if spec is None:
        pytest.skip("the spec file is not reachable from here")
    assert VECTORS_PATH.read_bytes() == spec.read_bytes()


def realise(value: Any) -> Any:
    """Builds the Python value a ``{"$js": ...}`` vector input stands for."""
    if isinstance(value, list):
        return [realise(v) for v in value]
    if isinstance(value, dict) and "$js" not in value:
        return {k: realise(v) for k, v in value.items()}
    if not isinstance(value, dict):
        return value
    kind = value["$js"]
    if kind == "bigint":
        return int(value["value"])
    if kind == "number":
        return float(value["value"])
    if kind == "date":
        return datetime.datetime.fromisoformat(value["value"].replace("Z", "+00:00"))
    if kind == "bytes":
        if "base64" in value:
            return base64.b64decode(value["base64"])
        return bytes([value.get("fill", 0)]) * value["length"]
    if kind == "nan":
        return float("nan")
    if kind == "infinity":
        return float("inf")
    if kind == "-infinity":
        return float("-inf")
    if kind == "decimal":
        return decimal.Decimal(value["value"])
    raise AssertionError(f"unknown vector input {kind}")


def expand_expected(value: Any) -> Any:
    """``{"$repeatBase64Of": byte, "length": n}`` stands for the base64 of n copies of the byte."""
    if isinstance(value, list):
        return [expand_expected(v) for v in value]
    if isinstance(value, dict):
        if "$repeatBase64Of" in value:
            return base64.b64encode(bytes([value["$repeatBase64Of"]]) * value["length"]).decode("ascii")
        return {k: expand_expected(v) for k, v in value.items()}
    return value


@pytest.mark.parametrize("vector", VECTORS["mongoQueries"], ids=lambda v: v["name"])
def test_parse_mongo_query_vectors(vector: dict[str, Any]) -> None:
    result = parse_mongo_query(vector["input"])
    if vector.get("error"):
        assert isinstance(result.get("error"), str)
    else:
        assert same(result, vector["expected"])


def test_parse_mongo_query_names_the_supported_operations_when_one_is_unknown() -> None:
    result = parse_mongo_query("db.users.drop()")
    for operation in (*MONGO_READ_OPERATIONS, *MONGO_WRITE_OPERATIONS):
        assert operation in result["error"]


@pytest.mark.parametrize("vector", VECTORS["relaxedJson"], ids=lambda v: v["name"])
def test_parse_relaxed_json_vectors(vector: dict[str, Any]) -> None:
    if vector.get("error"):
        with pytest.raises(RelaxedJsonSyntaxError):
            parse_relaxed_json(vector["input"])
    else:
        assert same(parse_relaxed_json(vector["input"]), vector["expected"])


def test_relaxed_json_reports_the_position_of_the_error() -> None:
    with pytest.raises(RelaxedJsonSyntaxError, match="position 10"):
        parse_relaxed_json("{a: 1, b: @}")


def test_relaxed_json_counts_positions_in_utf16_units_like_the_node_reader() -> None:
    # The emoji is two UTF-16 code units
    with pytest.raises(RelaxedJsonSyntaxError, match="position 7"):
        parse_relaxed_json("['\U0001f600', @]")


def test_relaxed_json_joins_a_surrogate_pair_written_as_two_escapes() -> None:
    assert parse_relaxed_json("'\\ud83d\\ude00'") == "\U0001f600"


def test_relaxed_json_keeps_a_proto_key_an_ordinary_key() -> None:
    value = parse_relaxed_json('{"__proto__": {"polluted": true}}')
    assert list(value) == ["__proto__"]
    assert value["__proto__"] == {"polluted": True}


def test_relaxed_json_refuses_nesting_deeper_than_the_limit_instead_of_overflowing_the_stack() -> None:
    with pytest.raises(RelaxedJsonSyntaxError):
        parse_relaxed_json("[" * 5000 + "]" * 5000)


def test_relaxed_json_reads_numbers_the_way_javascript_does() -> None:
    assert parse_relaxed_json("[1.0, -0, 1e21, 9007199254740993]") == [1, 0, 1e21, 9007199254740992]
    assert [type(v) for v in parse_relaxed_json("[1.0, -0, 1e21, 1.5]")] == [int, int, float, float]
    assert parse_mongo_query("db.u.find({}).limit(5.0)")["limit"] == 5
    assert parse_relaxed_json("NumberLong(1e21)") == {"$numberLong": "1e+21"}
    assert parse_relaxed_json("NumberLong(1.5e-7)") == {"$numberLong": "1.5e-7"}


def test_mongo_chain_directions_are_numbers_not_booleans() -> None:
    assert "error" in parse_mongo_query("db.u.find({}).sort({a: true})")
    assert "error" in parse_mongo_query("db.u.find({}).limit(true)")


@pytest.mark.parametrize("vector", VECTORS["values"], ids=lambda v: v["name"])
def test_normalize_value_vectors(vector: dict[str, Any]) -> None:
    result = normalize_value(realise(vector["input"]))
    expected = expand_expected(vector["expected"])
    assert same(result.value, expected["value"])
    assert result.type == expected["type"]


def test_normalize_value_does_not_change_its_input() -> None:
    inner = {"b": b"x"}
    data = {"a": 10**20, "list": [datetime.datetime(1970, 1, 1), inner]}
    out = normalize_value(data).value
    assert out is not data
    assert data["a"] == 10**20 and inner == {"b": b"x"} and isinstance(data["list"][0], datetime.datetime)
    json.dumps(out)


def test_normalize_value_returns_values_deeper_than_32_levels_as_they_are() -> None:
    deep: Any = {"v": 10**20}
    for _ in range(40):
        deep = {"n": deep}
    out = normalize_value(deep).value
    # past the depth limit the value is left as it is (the big integer is not turned into text there)
    node = out
    for _ in range(40):
        node = node["n"]
    assert node == {"v": 10**20}
    # and the levels above it are walked: the same value built shallow is converted
    assert normalize_value({"v": 10**20}).value == {"v": str(10**20)}


def test_normalize_value_turns_a_value_that_holds_itself_into_none_where_it_repeats() -> None:
    node: dict[str, Any] = {"name": "a", "list": []}
    node["self"] = node
    node["list"].extend([node, {"inner": node}])
    out = normalize_value(node).value
    assert out["name"] == "a" and out["self"] is None
    assert out["list"] == [None, {"inner": None}]
    json.dumps(out)
    array: list[Any] = [1]
    array.append(array)
    assert normalize_value(array).value == [1, None]


def test_normalize_value_keeps_a_part_shared_by_two_places_in_both_of_them() -> None:
    shared = {"n": 10**20}
    assert normalize_value({"a": shared, "b": [shared]}).value == {"a": {"n": "100000000000000000000"}, "b": [{"n": "100000000000000000000"}]}


def test_normalize_value_does_not_slow_down_on_parts_that_are_shared_many_times() -> None:
    import time

    from .data_explorer_timing import TIMING_ASSERTED

    # Each level holds the level below twice: 2^22 paths to the bottom
    level: Any = {"leaf": 10**20}
    for _ in range(22):
        level = {"a": level, "b": level}
    # The fastest of three runs under a generous bound: a load spike cannot fail it, the 2^22 paths of a walk that does not share can
    best = float("inf")
    for _ in range(3):
        start = time.perf_counter()
        out = normalize_value(level)
        best = min(best, time.perf_counter() - start)
    assert best < (5 if TIMING_ASSERTED else 60)  # where CI is set only a hang fails
    assert out.type == "object"


def test_normalize_value_stops_after_100000_visited_values_and_returns_the_rest_as_it_is() -> None:
    raw = {"n": 10**20}
    items = [*([1] * 100_000), raw, {"later": raw}]
    out = normalize_value(items).value
    assert len(out) == 100_002
    # The list itself is the first visit: the 100,000 numbers use the rest of the budget, what follows stays as it was
    assert out[100_000] is raw
    assert out[100_001] == {"later": raw}


def test_normalize_value_maps_the_odd_values() -> None:
    assert normalize_value(None) == (None, "null")
    assert normalize_value(True) == (True, "boolean")
    assert normalize_value(1.0) == (1, "number") and type(normalize_value(1.0).value) is int
    assert normalize_value(-0.0).value == 0
    assert normalize_value(2.0**60).type == "bigint"
    assert normalize_value(datetime.datetime(2024, 1, 2, 3, 4, 5, 678000)) == ("2024-01-02T03:04:05.678Z", "date")
    assert normalize_value(datetime.datetime(2024, 1, 2, 3, 4, 5, tzinfo=datetime.timezone(datetime.timedelta(hours=2)))).value == "2024-01-02T01:04:05.000Z"
    assert normalize_value(datetime.date(2024, 1, 2)) == ("2024-01-02", "date")
    import uuid

    assert normalize_value(uuid.UUID(int=1)).type == "string"


def test_operation_lists_are_the_lists_the_mongo_provider_supports() -> None:
    assert list(MONGO_READ_OPERATIONS) == ["find", "findOne", "aggregate", "countDocuments", "estimatedDocumentCount", "distinct"]
    assert list(MONGO_WRITE_OPERATIONS) == ["insertOne", "insertMany", "updateOne", "updateMany", "deleteOne", "deleteMany"]


def test_a_provider_that_implements_none_of_the_new_members_keeps_working() -> None:
    class Plain(IDataExplorerProvider):
        async def execute_async(self, context: Any) -> Any:  # pragma: no cover - never run
            raise NotImplementedError

    class Rich(Plain):
        async def count_object_async(self, obj: Any, context: Any) -> tuple[int, bool]:  # pragma: no cover
            return 1, False

    for member in ("list_objects_async", "describe_object_async", "browse_object_async", "count_object_async",
                   "explain_async", "execute_batch_async", "export_rows_async", "resolve_object_async"):
        assert not provider_implements(Plain(), member)
    assert provider_implements(Rich(), "count_object_async")
    assert not provider_implements(Rich(), "explain_async")


def test_to_wire_names_the_contract_in_camel_case() -> None:
    wire = to_wire(DataExplorerObject(name="a", label="a", type="table", namespace="public"))
    assert wire == {"name": "a", "label": "a", "type": "table", "namespace": "public"}
    result = to_wire(DataExplorerBrowseResult(columns=None, rows=[{"a": 1}], row_count=1, truncated=False, execution_time=3, size=10, next_cursor="c"))
    assert result["rowCount"] == 1 and result["executionTime"] == 3 and result["nextCursor"] == "c" and result["columns"] is None
    assert "total" not in result and result["rows"] == [{"a": 1}]
