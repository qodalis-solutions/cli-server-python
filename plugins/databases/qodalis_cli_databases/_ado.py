"""The connection strings the databases plugin opens a SQL Server connection from: the ADO.NET form the connections service composes
(``Server=h,1433;Database=d;User Id=u;Password=p;...``, a value that holds ``;`` or edge spaces in ``{...}``) and the older ``mssql://user:password@host:1433/db``.

The ADO parser is the one of the ``data-explorer-mssql`` plugin, kept small here so this plugin needs no other plugin installed."""

from __future__ import annotations

from typing import Any
from urllib.parse import unquote, urlparse


def parse_ado_string(connection_string: str) -> dict[str, str]:
    """A lower-cased key dict from an ADO.NET connection string (spaces in keys dropped).  A value in ``{...}`` is taken as written (``}}`` is one ``}``)."""
    result: dict[str, str] = {}
    text, i, n = connection_string, 0, len(connection_string)
    while i < n:
        eq = text.find("=", i)
        if eq < 0:
            break
        semi = text.find(";", i)
        if 0 <= semi < eq:  # a segment without "=": skipped
            i = semi + 1
            continue
        key = text[i:eq].strip().lower().replace(" ", "")
        j = eq + 1
        while j < n and text[j] in " \t":
            j += 1
        if j < n and text[j] == "{":
            value, j = [], j + 1
            while j < n:
                if text[j] == "}":
                    if j + 1 < n and text[j + 1] == "}":
                        value.append("}")
                        j += 2
                        continue
                    j += 1
                    break
                value.append(text[j])
                j += 1
            end = text.find(";", j)
            i = n if end < 0 else end + 1
            result[key] = "".join(value)
        else:
            end = text.find(";", eq + 1)
            result[key] = text[eq + 1:(n if end < 0 else end)].strip()
            i = n if end < 0 else end + 1
    return result


def mssql_connect_args(connection: str) -> dict[str, Any]:
    """``pymssql.connect`` keywords (``server``, ``port``, ``user``, ``password``, ``database``) from either form of a SQL Server connection string."""
    if "://" in connection:
        url = urlparse(connection)
        return {
            "server": url.hostname or "localhost", "port": url.port or 1433, "user": unquote(url.username or ""),
            "password": unquote(url.password or ""), "database": unquote(url.path.lstrip("/")) or "",
        }
    params = parse_ado_string(connection)
    server = params.get("server") or params.get("datasource") or params.get("address") or "localhost"
    if server.lower().startswith("tcp:"):
        server = server[4:]
    host, port = server, 1433
    if "," in server:
        host, _, raw = server.partition(",")
        try:
            port = int(raw.strip())
        except ValueError:
            port = 1433
    return {
        "server": host.strip(), "port": port, "user": params.get("userid") or params.get("uid") or params.get("user") or "",
        "password": params.get("password") or params.get("pwd") or "", "database": params.get("database") or params.get("initialcatalog") or "",
    }
