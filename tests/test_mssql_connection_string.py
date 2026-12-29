"""The mssql explorer reads the ADO.NET strings the connections service composes: ``{...}`` values (a ``;`` or a leading space in a password) survive."""

from __future__ import annotations

from qodalis_server_data_explorer_mssql.mssql_provider import _parse_connection_string
from qodalis_server.connections import builtin_connection_types, compose_connection_string, with_field_defaults


def test_plain_values_are_trimmed_and_keys_lower_cased():
    assert _parse_connection_string("Server=h,1433; Database = d ;User Id=u;Password=p") == {
        "server": "h,1433", "database": "d", "userid": "u", "password": "p",
    }


def test_braced_values_are_taken_as_written_with_doubled_braces_unescaped():
    parsed = _parse_connection_string("Server=h,1433;Database=d;User Id=u;Password={p;w}}d };Encrypt=true")
    assert parsed["password"] == "p;w}d "
    assert parsed["encrypt"] == "true" and parsed["userid"] == "u"


def test_what_the_service_composes_round_trips():
    d = next(t for t in builtin_connection_types() if t.id == "mssql")
    settings = with_field_defaults(d, {"host": "h", "database": "d", "username": "sa", "password": " a;b}c "})
    parsed = _parse_connection_string(compose_connection_string(d, settings))
    assert parsed["password"] == " a;b}c " and parsed["database"] == "d" and parsed["server"] == "h,1433"
