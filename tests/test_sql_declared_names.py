"""Names a SQL statement declares or assigns itself (``DECLARE @x``, ``SET @x = 1``, ``@x := 1``, ``SELECT @x = 1``,
``INTO @x``) are its own variables, not parameters: no value is needed, a supplied value is not used and is reported in the
answer's ``messages``.  The cases are shared (``2026-12-27-sql-declared-names-vectors.json``: the Node and .NET servers run
the same file); the rule is in ``declared_names``'s docstring and in the report of task P4."""

from __future__ import annotations

import json
import os
from typing import Any

import pytest

from qodalis_server_abstractions import (
    DataExplorerCaller,
    MissingParameterError,
    bind_named_parameters,
    declared_names,
    ignored_parameter_messages,
)

with open(os.path.join(os.path.dirname(__file__), "fixtures", "2026-12-27-sql-declared-names-vectors.json"), encoding="utf-8") as f:
    VECTORS = json.load(f)


def test_has_the_shared_cases() -> None:
    assert (len(VECTORS["declared"]), len(VECTORS["bind"])) == (38, 10)


@pytest.mark.parametrize("vector", VECTORS["declared"], ids=[v["name"] for v in VECTORS["declared"]])
def test_declared_names(vector: dict[str, Any]) -> None:
    assert declared_names(vector["query"], vector["style"]) == vector["declared"]


@pytest.mark.parametrize("vector", VECTORS["bind"], ids=[v["name"] for v in VECTORS["bind"]])
def test_bind(vector: dict[str, Any]) -> None:
    if "error" in vector:
        with pytest.raises(MissingParameterError) as raised:
            bind_named_parameters(vector["query"], vector["parameters"], vector["style"], vector.get("scriptDeclared"))
        assert raised.value.code == vector["error"]["code"] and raised.value.parameter == vector["error"]["parameter"]
        return
    bound = bind_named_parameters(vector["query"], vector["parameters"], vector["style"], vector.get("scriptDeclared"))
    assert bound.sql == vector["sql"]
    assert bound.values == vector["values"]
    assert bound.declared == vector["declared"]
    assert bound.ignored == vector["ignored"]


class TestMessages:
    def test_one_message_per_supplied_name_in_the_order_the_statement_writes_them(self) -> None:
        messages = ignored_parameter_messages("DECLARE @b int; DECLARE @a int; SELECT @p", {"a": 1, "b": 2, "p": 3}, "named")
        assert messages == [
            "The value given for @b is not used: the statement declares or assigns @b itself.",
            "The value given for @a is not used: the statement declares or assigns @a itself.",
        ]

    def test_names_the_supplied_spelling_and_the_statements(self) -> None:
        assert ignored_parameter_messages("SET @Total = 1", {"TOTAL": 1}, "question") == [
            "The value given for @TOTAL is not used: the statement declares or assigns @Total itself."
        ]

    def test_nothing_without_parameters_or_a_declared_name(self) -> None:
        assert ignored_parameter_messages("DECLARE @x int", None, "named") == []
        assert ignored_parameter_messages("DECLARE @x int", {}, "named") == []
        assert ignored_parameter_messages("SELECT @p", {"p": 1}, "named") == []
        assert ignored_parameter_messages("SET @x = 1", {"x": 1}, "dollar") == []


class TestThroughTheExecutor:
    """A statement that declares its own variable runs when other parameters are given, and the answer says which value was not used."""

    @staticmethod
    def harness(dialect: str) -> Any:
        from .data_explorer_fakes import Harness, ok_result, FullProvider  # noqa: F401

        calls: list[dict[str, Any]] = []
        h = Harness(FullProvider(calls), dialect=dialect, read_only=False)
        return h, calls

    async def test_a_t_sql_statement_with_its_own_variable_and_a_supplied_value_for_it(self) -> None:
        from qodalis_server_data_explorer import DataExplorerRunOptions  # noqa: F401
        from qodalis_server_abstractions import DataExplorerExecuteRequest

        h, _calls = self.harness("mssql")
        result = await h.executor.execute_async(
            DataExplorerExecuteRequest(source="db", query="DECLARE @x int = 1; SELECT @x, @p", parameters={"x": 5, "p": 7}), DataExplorerCaller(user_id="a", user_name="A"),
        )
        # a script of two statements runs through the batch; the unused value is reported once
        assert result.success is True, result.error
        assert "The value given for @x is not used: the statement declares or assigns @x itself." in (result.messages or [])

    async def test_a_single_statement_and_postgres_and_no_declared_name(self) -> None:
        from qodalis_server_abstractions import DataExplorerExecuteRequest

        h, _ = self.harness("mysql")
        single = await h.executor.execute_async(DataExplorerExecuteRequest(source="db", query="SET @x := 1", parameters={"x": 5, "p": 7}), DataExplorerCaller(user_id="a", user_name="A"))
        assert single.success is True, single.error
        assert [m for m in single.messages or [] if "not used" in m] == ["The value given for @x is not used: the statement declares or assigns @x itself."]
        pg, _ = self.harness("postgres")
        postgres = await pg.executor.execute_async(DataExplorerExecuteRequest(source="db", query="SELECT 1", parameters={"x": 5}), DataExplorerCaller(user_id="a", user_name="A"))
        assert not [m for m in postgres.messages or [] if "not used" in m]


class TestScriptDeclaredNamesInProviders:
    """A name one statement of a script declares is not bound as a parameter in a later statement of the script."""

    def test_mssql(self) -> None:
        from qodalis_server_data_explorer_mssql.mssql_provider import prepare

        assert prepare("SELECT @x, @p", {"p": 7}, ["x"]).values == {"p": 7}
        with pytest.raises(Exception):
            prepare("SELECT @x, @p", {"p": 7})

    def test_mysql(self) -> None:
        from qodalis_server_data_explorer_mysql.mysql_provider import prepare

        assert prepare("SELECT @x, @p", {"p": 7}, ["x"]).args == [7]
        with pytest.raises(Exception):
            prepare("SELECT @x, @p", {"p": 7})

    def test_sqlite(self) -> None:
        from qodalis_server_data_explorer_sql.sql_provider import prepare

        assert prepare("SELECT @x, @p", {"p": 7}, ["x"]).text.count("@x") == 1
        with pytest.raises(Exception):
            prepare("SELECT @x, @p", {"p": 7})

    async def test_the_batch_passes_the_names_of_the_whole_script(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from qodalis_server_data_explorer_mssql import mssql_provider as m

        def no_server(*args: Any, **kwargs: Any) -> Any:
            raise OSError("no server")

        monkeypatch.setattr(m.pymssql, "connect", no_server, raising=False)  # also where the driver is a stand-in

        seen: list[Any] = []
        real = m.prepare

        def spy(query: str, parameters: Any, script_declared: Any = None) -> Any:
            seen.append(script_declared)
            return real(query, parameters, script_declared)

        m.prepare = spy  # type: ignore[assignment]
        try:
            ctx = type("C", (), {"parameters": {"p": 7}, "options": None, "signal": None, "max_rows": None})()
            try:
                await m.MssqlDataExplorerProvider("Server=h;Database=d;User Id=u;Password=p").execute_batch_async(ctx, ["DECLARE @x int = 1", "SELECT @x, @p"])
            except Exception:  # noqa: BLE001  (no server: only the binding matters)
                pass
        finally:
            m.prepare = real  # type: ignore[assignment]
        assert seen and all("x" in [n.lower() for n in (d or [])] for d in seen)
