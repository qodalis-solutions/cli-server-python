"""The built-in connection types: the form of each and how its connection string is composed for the Python drivers.

The strings are Node's (spec 2026-12-28, the shared vectors): ``asyncpg``, the ``databases`` plugin's MySQL pool, ``redis``, ``aio-pika`` and ``sqlite3`` take
the URL and path forms as they are; the ``data-explorer-mssql`` plugin reads the ADO.NET form (``{...}`` values included)."""

from __future__ import annotations

import os
import re
from typing import Any, Optional
from urllib.parse import quote, unquote

from qodalis_cli_server_abstractions.config import CliConfigSettingDefinition, CliConfigValidation
from qodalis_cli_server_abstractions.connections import CliConnectionTypeDescriptor


def _field(key: str, label: str, type: str, **extra: Any) -> CliConfigSettingDefinition:  # noqa: A002
    # Where the credentials go: a change of it asks for them again (see ``secrets_to_enter_again``)
    extra.setdefault("endpoint", key in ("host", "node"))
    return CliConfigSettingDefinition(key=key, label=label, type=type, **extra)


_REQUIRED = CliConfigValidation(required=True)


def _port(value: int) -> CliConfigSettingDefinition:
    return _field("port", "Port", "number", default=value, validation=CliConfigValidation(min=1, max=65535), endpoint=True)


def _override(placeholder: str) -> CliConfigSettingDefinition:
    return _field(
        "connectionString", "Connection string", "secret", placeholder=placeholder, advanced=True,
        description="Overrides the other fields: handed to the driver as written. For options the form does not cover.",
    )


def _text(value: Any) -> str:
    """JavaScript's ``String(value)`` for what a field holds (``''`` for none)."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def enc(value: str) -> str:
    """``encodeURIComponent``: everything but ``A-Z a-z 0-9 - _ . ! ~ * ' ( )`` as UTF-8 percent bytes."""
    return quote(value, safe="!~*'()-_.")


def _url_host(host: str) -> str:
    """An IPv6 host (it holds a colon) goes in brackets in URL forms."""
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def _user_info(user: str, password: str) -> str:
    if not user and not password:
        return ""
    return f"{enc(user)}{':' + enc(password) if password else ''}@"


def _ado_value(value: str) -> str:
    """A value in an ADO.NET style string: wrapped in ``{}`` (with ``}`` doubled) when it holds ``;`` or starts or ends with a space."""
    return "{" + value.replace("}", "}}") + "}" if ";" in value or value != value.strip() else value


def _host_port(s: dict[str, Any]) -> str:
    return f"{_url_host(_text(s.get('host')))}:{_text(s.get('port'))}"


def _postgres(s: dict[str, Any], data_dir: Optional[str] = None) -> str:
    ssl = f"?sslmode={s['ssl']}" if s.get("ssl") in ("require", "verify-full") else ""
    return f"postgres://{_user_info(_text(s.get('username')), _text(s.get('password')))}{_host_port(s)}/{enc(_text(s.get('database')))}{ssl}"


def _mysql(s: dict[str, Any], data_dir: Optional[str] = None) -> str:
    ssl = "?ssl=true" if s.get("ssl") == "require" else ""
    return f"mysql://{_user_info(_text(s.get('username')), _text(s.get('password')))}{_host_port(s)}/{enc(_text(s.get('database')))}{ssl}"


def _mssql(s: dict[str, Any], data_dir: Optional[str] = None) -> str:
    user, password = _text(s.get("username")), _text(s.get("password"))
    return (
        f"Server={_text(s.get('host'))},{_text(s.get('port'))};Database={_ado_value(_text(s.get('database')))};"
        f"{'User Id=' + _ado_value(user) + ';' if user else ''}{'Password=' + _ado_value(password) + ';' if password else ''}"
        f"Encrypt={'false' if s.get('encrypt') is False else 'true'};TrustServerCertificate={'true' if s.get('trustServerCertificate') is True else 'false'}"
    )


def _sqlite(s: dict[str, Any], data_dir: Optional[str] = None) -> Optional[str]:
    file = _text(s.get("file"))
    if not file:
        return None
    return file if os.path.isabs(file) or not data_dir else os.path.join(data_dir, "connections", file)


def _redis(s: dict[str, Any], data_dir: Optional[str] = None) -> str:
    scheme = "rediss" if s.get("tls") is True else "redis"
    return f"{scheme}://{_user_info(_text(s.get('username')), _text(s.get('password')))}{_host_port(s)}/{_text(s.get('database'))}"


def _elasticsearch(s: dict[str, Any], data_dir: Optional[str] = None) -> Optional[str]:
    return _text(s.get("node")) or None


_URL_CREDENTIALS = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*://)([^/?#]*)(.*)$", re.DOTALL)


def split_url_credentials(url: str) -> dict[str, str]:
    """A URL split into the user name and password of its ``user:password@`` and the URL without them (text is cut, nothing else of the URL is touched):
    ``{"url", "username"?, "password"?}``."""
    match = _URL_CREDENTIALS.match(url)
    if match is None:
        return {"url": url}
    at = match.group(2).rfind("@")
    if at < 0:
        return {"url": url}
    info = match.group(2)[:at]

    def decode(value: str) -> str:
        try:
            return unquote(value, errors="strict")
        except UnicodeDecodeError:
            return value

    colon = info.find(":")
    username = decode(info if colon < 0 else info[:colon])
    password = "" if colon < 0 else decode(info[colon + 1:])
    out = {"url": f"{match.group(1)}{match.group(2)[at + 1:]}{match.group(3)}"}
    if username:
        out["username"] = username
    if password:
        out["password"] = password
    return out


def _elasticsearch_normalize(patch: dict[str, Any]) -> dict[str, Any]:
    """``https://user:password@host`` in the node: the credentials go to the fields (the password is kept in the vault), the node keeps no secret."""
    node = patch.get("node")
    if not isinstance(node, str):
        return patch
    split = split_url_credentials(node)
    if split["url"] == node:
        return patch
    out = {**patch, "node": split["url"]}
    if "username" in split and patch.get("username") in (None, ""):
        out["username"] = split["username"]
    if "password" in split and patch.get("password") in (None, ""):
        out["password"] = split["password"]
    return out


def _rabbitmq(s: dict[str, Any], data_dir: Optional[str] = None) -> str:
    scheme = "amqps" if s.get("tls") is True else "amqp"
    return f"{scheme}://{_user_info(_text(s.get('username')), _text(s.get('password')))}{_host_port(s)}/{enc(_text(s.get('vhost')) or '/')}"


def builtin_connection_types() -> list[CliConnectionTypeDescriptor]:
    """The built-in types (new descriptors on every call: a service owns its copies)."""
    return [
        CliConnectionTypeDescriptor(
            id="postgres", title="PostgreSQL", kind="sql", dialect="postgres", default_port=5432, compose=_postgres,
            fields=[
                _field("host", "Host", "string", validation=CliConfigValidation(required=True), placeholder="db.example.com"),
                _port(5432),
                _field("database", "Database", "string", validation=CliConfigValidation(required=True)),
                _field("username", "User name", "string"),
                _field("password", "Password", "secret"),
                _field("ssl", "SSL", "enum", default="off", endpoint=True, validation=CliConfigValidation(options=["off", "require", "verify-full"])),
                _override("postgres://user:password@host:5432/database?application_name=qcli"),
            ],
        ),
        CliConnectionTypeDescriptor(
            id="mysql", title="MySQL", kind="sql", dialect="mysql", default_port=3306, compose=_mysql,
            fields=[
                _field("host", "Host", "string", validation=CliConfigValidation(required=True), placeholder="db.example.com"),
                _port(3306),
                _field("database", "Database", "string", validation=CliConfigValidation(required=True)),
                _field("username", "User name", "string"),
                _field("password", "Password", "secret"),
                _field("ssl", "SSL", "enum", default="off", endpoint=True, validation=CliConfigValidation(options=["off", "require"])),
                _override("mysql://user:password@host:3306/database"),
            ],
        ),
        CliConnectionTypeDescriptor(
            id="mssql", title="SQL Server", kind="sql", dialect="mssql", default_port=1433, compose=_mssql,
            fields=[
                _field("host", "Host", "string", validation=CliConfigValidation(required=True), placeholder="sql.example.com"),
                _port(1433),
                _field("database", "Database", "string", validation=CliConfigValidation(required=True)),
                _field("username", "User name", "string"),
                _field("password", "Password", "secret"),
                _field("encrypt", "Encrypt", "boolean", default=True, endpoint=True),
                _field("trustServerCertificate", "Trust the server certificate", "boolean", default=False, endpoint=True),
                _override("Server=host,1433;Database=database;User Id=user;Password=password"),
            ],
        ),
        CliConnectionTypeDescriptor(
            id="sqlite", title="SQLite", kind="sql", dialect="sqlite", compose=_sqlite,
            fields=[_field(
                "file", "File", "string", validation=CliConfigValidation(required=True), placeholder="app.db",
                description="A relative file is kept under the connections folder of the data folder.",
            )],
        ),
        CliConnectionTypeDescriptor(
            id="mongodb", title="MongoDB", kind="mongodb", default_port=27017,
            fields=[
                _field("connectionString", "Connection string", "secret", validation=CliConfigValidation(required=True, pattern="^mongodb(\\+srv)?://"), placeholder="mongodb://user:password@host:27017"),
                _field("database", "Database", "string", validation=CliConfigValidation(required=True)),
            ],
        ),
        CliConnectionTypeDescriptor(
            id="redis", title="Redis", kind="redis", default_port=6379, compose=_redis,
            fields=[
                _field("host", "Host", "string", validation=CliConfigValidation(required=True), placeholder="cache.example.com"),
                _port(6379),
                _field("username", "User name", "string"),
                _field("password", "Password", "secret"),
                _field("database", "Database", "number", default=0, validation=CliConfigValidation(min=0)),
                _field("tls", "TLS", "boolean", default=False, endpoint=True),
                _override("redis://user:password@host:6379/0"),
            ],
        ),
        CliConnectionTypeDescriptor(
            id="elasticsearch", title="Elasticsearch", kind="elasticsearch", default_port=9200, compose=_elasticsearch, normalize=_elasticsearch_normalize,
            fields=[
                _field("node", "Node", "url", validation=CliConfigValidation(required=True), placeholder="https://es.example.com:9200"),
                _field("username", "User name", "string"),
                _field("password", "Password", "secret"),
                _field("apiKey", "API key", "secret"),
            ],
        ),
        CliConnectionTypeDescriptor(
            id="rabbitmq", title="RabbitMQ", kind="rabbitmq", default_port=5672, compose=_rabbitmq,
            fields=[
                _field("host", "Host", "string", validation=CliConfigValidation(required=True), placeholder="mq.example.com"),
                _port(5672),
                _field("vhost", "Virtual host", "string", default="/"),
                _field("username", "User name", "string"),
                _field("password", "Password", "secret"),
                _field("tls", "TLS", "boolean", default=False, endpoint=True),
                _override("amqp://user:password@host:5672/%2F"),
            ],
        ),
    ]


def with_field_defaults(descriptor: CliConnectionTypeDescriptor, settings: dict[str, Any]) -> dict[str, Any]:
    """The settings with the type's defaults filled in for the fields left out (or ``None``)."""
    out: dict[str, Any] = {}
    for f in descriptor.fields:
        if f.default is not None:
            out[f.key] = f.default
    for key, value in settings.items():
        if value is not None:
            out[key] = value
    return out


def compose_connection_string(descriptor: CliConnectionTypeDescriptor, settings: dict[str, Any], data_dir: Optional[str] = None) -> Optional[str]:
    """The connection string for the server's own drivers: the ``connectionString`` field when the type has one and it is set (it is handed over as
    written), else the type's composition from the settings (defaults and secrets resolved).  ``None`` when none can be built."""
    given = _text(settings.get("connectionString"))
    if given and any(f.key == "connectionString" for f in descriptor.fields):
        return given
    return descriptor.compose(settings, data_dir) if descriptor.compose is not None else None
