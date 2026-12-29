"""The environment variables the 3.0.0 server read and what they are called now.  A 3.1.0 server refuses to start while one of them is set
(``qd_upgrade.refuse_old_configuration``): it never falls back to a default while an old variable is present.

The list is the shared fixture ``fixtures/upgrade/old-variables.json`` (the same bytes in the three server repositories; a test compares them).
The prefixes are the variables read by prefix, which the list cannot name one by one.  The variables the server sets for
its own child processes (``QD_SHELL_ID``, ``QD_SHELL_TOKEN``) and the test variables are not on it, and neither is an unrelated ``QCLI_URL`` left
for an old mcp-cli."""

from __future__ import annotations

from collections.abc import Mapping

__all__ = ["OLD_VARIABLES", "OLD_VARIABLE_PREFIXES", "old_variables"]

#: Old name -> new name.
OLD_VARIABLES: dict[str, str] = {
    "QCLI_ADMIN_USERNAME": "QD_ADMIN_USERNAME",
    "QCLI_ADMIN_PASSWORD": "QD_ADMIN_PASSWORD",
    "QCLI_ADMIN_JWT_SECRET": "QD_ADMIN_JWT_SECRET",
    "QCLI_ALLOWED_HOSTS": "QD_ALLOWED_HOSTS",
    "QCLI_ALLOWED_ORIGINS": "QD_ALLOWED_ORIGINS",
    "QCLI_APP_VERSION": "QD_APP_VERSION",
    "QCLI_APP_BUILT_AT": "QD_APP_BUILT_AT",
    "QCLI_CACHE_BACKEND": "QD_CACHE_BACKEND",
    "QCLI_CACHE_REDIS_URL": "QD_CACHE_REDIS_URL",
    "QCLI_CACHE_MAX_ENTRIES": "QD_CACHE_MAX_ENTRIES",
    "QCLI_CACHE_MAX_BYTES": "QD_CACHE_MAX_BYTES",
    "QCLI_CACHE_DEFAULT_TTL": "QD_CACHE_DEFAULT_TTL",
    "QCLI_CONNECTIONS_FILE": "QD_CONNECTIONS_FILE",
    "QCLI_DATA_DIR": "QD_DATA_DIR",
    "QCLI_DEPLOYMENT_ID": "QD_DEPLOYMENT_ID",
    "QCLI_ENVIRONMENT": "QD_ENVIRONMENT",
    "QCLI_ENV": "QD_ENV",
    "QCLI_INSTANCE_ID": "QD_INSTANCE_ID",
    "QCLI_READ_ONLY": "QD_READ_ONLY",
    "QCLI_DOCKER_ENDPOINT": "QD_DOCKER_ENDPOINT",
    "QCLI_DOCKER_ALLOW_UNPROTECTED": "QD_DOCKER_ALLOW_UNPROTECTED",
    "QCLI_DOCKER_COMPOSE_ROOTS": "QD_DOCKER_COMPOSE_ROOTS",
    "QCLI_EVENT_STATS": "QD_EVENT_STATS",
    "QCLI_EVENTS_SECRET": "QD_EVENTS_SECRET",
    "QCLI_EVENTS_TRANSPORT": "QD_EVENTS_TRANSPORT",
    "QCLI_RABBITMQ_URL": "QD_RABBITMQ_URL",
    "QCLI_IDENTITY_PUBLIC_URL": "QD_IDENTITY_PUBLIC_URL",
    "QCLI_IDENTITY_SECRET": "QD_IDENTITY_SECRET",
    "QCLI_IDENTITY_RETURN_ORIGINS": "QD_IDENTITY_RETURN_ORIGINS",
    "QCLI_SECRETS_KEY": "QD_SECRETS_KEY",
    "QCLI_SECRETS_KEY_PREVIOUS": "QD_SECRETS_KEY_PREVIOUS",
    "QCLI_SECRETS_KEY_FILE": "QD_SECRETS_KEY_FILE",
    "QCLI_SECRETS_FILE": "QD_SECRETS_FILE",
    "QCLI_CONTENT_SALT": "QD_CONTENT_SALT",
}

#: Variables read by prefix (``prefixes`` of the shared fixture; a test compares them): ``QCLI_FLOW_SECRET_<NAME>`` is ``QD_FLOW_SECRET_<NAME>``.
OLD_VARIABLE_PREFIXES: dict[str, str] = {"QCLI_FLOW_SECRET_": "QD_FLOW_SECRET_"}


def old_variables(env: Mapping[str, str] | None = None) -> list[tuple[str, str]]:
    """``(old, new)`` for every old variable set in ``env`` (default ``os.environ``), in name order."""
    import os

    env = os.environ if env is None else env
    found = {name: new for name, new in OLD_VARIABLES.items() if name in env}
    for name in env:
        for old, new in OLD_VARIABLE_PREFIXES.items():
            if name.startswith(old) and len(name) > len(old):
                found[name] = new + name[len(old):]
    return sorted(found.items())
