"""``bind_named_parameters`` against the shared vectors (``tests/fixtures/reports-param-binding-vectors.json``: the
Node and .NET servers run the same file), plus what a JSON file cannot hold (dates) and the Python driver styles."""

from __future__ import annotations

import datetime
import json
import os

import pytest

from qodalis_cli_server_abstractions import (
    MissingParameterError,
    bind_named_parameters,
    has_parameters,
)

with open(os.path.join(os.path.dirname(__file__), "fixtures", "reports-param-binding-vectors.json"), encoding="utf-8") as f:
    VECTORS = json.load(f)


def test_has_at_least_the_shared_cases() -> None:
    assert len(VECTORS) == 67


@pytest.mark.parametrize("vector", VECTORS, ids=[v["name"] for v in VECTORS])
def test_vector(vector: dict) -> None:
    if "error" in vector:
        with pytest.raises(MissingParameterError) as raised:
            bind_named_parameters(vector["query"], vector["parameters"], vector["style"])
        assert raised.value.code == vector["error"]["code"]
        assert raised.value.parameter == vector["error"]["parameter"]
        assert f"@{vector['error']['parameter']}" in str(raised.value)
        return
    bound = bind_named_parameters(vector["query"], vector["parameters"], vector["style"])
    assert bound.sql == vector["sql"]
    assert bound.values == vector["values"]


class TestValues:
    def test_dates_pass_through(self) -> None:
        d = datetime.datetime(2026, 12, 19, 10, 0, tzinfo=datetime.timezone.utc)
        assert bind_named_parameters("SELECT @d", {"d": d}, "dollar").values[0] is d
        assert bind_named_parameters("SELECT @d", {"d": d}, "question").values[0] is d
        assert bind_named_parameters("SELECT @d", {"d": d}, "named").values["d"] is d

    def test_none_is_a_value_and_an_absent_key_is_missing(self) -> None:
        assert bind_named_parameters("SELECT @a", {"a": None}, "dollar").values == [None]
        with pytest.raises(MissingParameterError):
            bind_named_parameters("SELECT @a", {}, "dollar")

    def test_tuples_expand_like_lists(self) -> None:
        bound = bind_named_parameters("SELECT 1 WHERE a IN (@ids)", {"ids": (1, 2)}, "dollar")
        assert (bound.sql, bound.values) == ("SELECT 1 WHERE a IN ($1, $2)", [1, 2])

    def test_has_parameters_is_false_for_none_and_for_a_positional_list(self) -> None:
        assert has_parameters(None) is False
        assert has_parameters({}) is False
        assert has_parameters([1, 2]) is False
        assert has_parameters({"a": 1}) is True


class TestPythonDriverStyles:
    """aiomysql and pymssql format with ``%``: the same SQL reading, their placeholders, literal ``%`` doubled."""

    def test_format_reads_mysql_and_writes_percent_s(self) -> None:
        bound = bind_named_parameters(
            "SELECT id FROM t WHERE a = @a AND b IN (@ids) OR c = @a AND e = 'x@y.z' AND n LIKE 'a%'", {"a": "x", "ids": [1, 2]}, "format",
        )
        assert bound.sql == "SELECT id FROM t WHERE a = %s AND b IN (%s, %s) OR c = %s AND e = 'x@y.z' AND n LIKE 'a%%'"
        assert bound.values == ["x", 1, 2, "x"]

    def test_format_keeps_mysql_quoting_rules(self) -> None:
        bound = bind_named_parameters(r"""SELECT "a\" @x", @y # @z""", {"y": 1}, "format")
        assert bound.sql == r"""SELECT "a\" @x", %s # @z"""

    def test_pyformat_reads_sql_server_and_writes_named_percent_s(self) -> None:
        bound = bind_named_parameters(
            "SELECT @@ROWCOUNT, [a@b], id FROM t WHERE a = @a AND id IN (@ids) AND n LIKE '%x'", {"a": "x", "ids": [1, 2]}, "pyformat",
        )
        assert bound.sql == "SELECT @@ROWCOUNT, [a@b], id FROM t WHERE a = %(a)s AND id IN (%(ids_0)s, %(ids_1)s) AND n LIKE '%%x'"
        assert bound.values == {"a": "x", "ids_0": 1, "ids_1": 2}

    def test_the_driver_styles_have_the_same_missing_parameter_error(self) -> None:
        for style in ("format", "pyformat"):
            with pytest.raises(MissingParameterError, match="@b"):
                bind_named_parameters("SELECT @a, @b", {"a": 1}, style)  # type: ignore[arg-type]

    def test_an_empty_array_is_null(self) -> None:
        assert bind_named_parameters("SELECT 1 WHERE a IN (@x)", {"x": []}, "format").sql == "SELECT 1 WHERE a IN (NULL)"
        assert bind_named_parameters("SELECT 1 WHERE a IN (@x)", {"x": []}, "pyformat").sql == "SELECT 1 WHERE a IN (NULL)"
