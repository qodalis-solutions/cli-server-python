"""The settings of the plugin (config provider ``docker``, section ``settings``), read on every call."""

from __future__ import annotations

import json
import math
from typing import Any, Callable, Optional

from qodalis_cli_server_abstractions.config import CliConfigSettingDefinition, CliConfigValidation, add_config_hints

from .engine import DockerHostConfig


#: The TLS files and the verification matter only to a ``tcp://`` or ``https://`` endpoint (older Consoles show them whenever the endpoint is set).
_TLS_ENDPOINT = {"key": "endpoint", "notEmpty": True, "startsWith": ["tcp://", "https://"]}


def _docker_settings() -> list[CliConfigSettingDefinition]:
    """The settings of the contract (code options of the same keys are their defaults)."""
    return [
        CliConfigSettingDefinition(
            key="endpoint", label="Endpoint", type="string", required=True,
            description="The default host: unix:///var/run/docker.sock, tcp://host:2375, tcp://host:2376 (TLS) or "
                        "https://host:2376. The socket is root-equivalent, so there is no default.",
            validation=CliConfigValidation(max=500),
        ),
        CliConfigSettingDefinition(key="tlsCa", label="TLS CA file", description="Path of the PEM file of the CA of the default host",
                                   type="string", validation=CliConfigValidation(max=500)),
        CliConfigSettingDefinition(key="tlsCert", label="TLS certificate file", description="Path of the PEM client certificate of the default host",
                                   type="string", validation=CliConfigValidation(max=500)),
        CliConfigSettingDefinition(key="tlsKey", label="TLS key file", description="Path of the PEM client key of the default host",
                                   type="string", validation=CliConfigValidation(max=500)),
        CliConfigSettingDefinition(key="tlsVerify", label="Verify the certificate", description="Verify the certificate of the engine",
                                   type="boolean", default=True),
        CliConfigSettingDefinition(
            key="hosts", label="More hosts", type="json", default={},
            description='Other hosts as JSON: { "<name>": { "endpoint": "...", "tlsCa": "...", "tlsCert": "...", "tlsKey": "...", '
                        '"tlsVerify": true } }; names are a-z, 0-9 and -, up to 32 characters, and local is the default host',
        ),
        CliConfigSettingDefinition(key="readOnly", label="Read only", description="Refuse every change (actions, pulls, exec, removals)",
                                   type="boolean", default=False),
        CliConfigSettingDefinition(
            key="hide", label="Hidden containers", type="string[]", default=[],
            description="Containers nobody sees: names with * wildcards (postgres*) or label:<key>[=<value>]",
        ),
        CliConfigSettingDefinition(
            key="protect", label="Protected containers", type="string[]", default=[],
            description="Containers that can be read but not changed: names with * wildcards or label:<key>[=<value>]",
        ),
        CliConfigSettingDefinition(
            key="composeRoots", label="Compose folders", type="string[]", default=[],
            description="Folders whose compose files may be shown on a stack (absolute paths); empty: no compose file is ever read",
        ),
        CliConfigSettingDefinition(
            key="allowUnprotected", label="Allow unprotected callers", type="boolean", default=False,
            description="Serve callers that are not signed in (a server without the users plugin). The Docker socket is "
                        "root-equivalent: leave it off unless the server is not reachable by anyone else",
        ),
        CliConfigSettingDefinition(
            key="bindMounts", label="Bind-mountable folders", type="string[]", default=[],
            description="Host folders a created or edited container may bind-mount (absolute paths); a bind source must be one of them or "
                        "lie under one. The folders are on the engine's machine, so list only folders whose content the admins control. "
                        "Empty: bind mounts are refused",
        ),
        CliConfigSettingDefinition(
            key="allowPrivileged", label="Allow privileged containers", type="boolean", default=False,
            description="Allow a created or edited container to ask for power over the host: privileged, capAdd, devices, securityOpt and the "
                        "host network, pid, ipc, userns and cgroupns modes. An edit keeps what the container already has",
        ),
        CliConfigSettingDefinition(
            key="composeCommand", label="Compose command", type="string", default="docker compose", validation=CliConfigValidation(max=500),
            description="The compose CLI, words split like a shell line and run without a shell: docker compose (default) or "
                        "docker-compose. It must be installed on the machine the server runs on",
        ),
        CliConfigSettingDefinition(
            key="composeHosts", label="Compose hosts", type="string[]", default=["local"],
            description="The hosts compose may change (default: local only). Compose reads env_file, build contexts, file secrets and includes from "
                        "the server's disk and sends them to the engine, so other hosts are off unless listed",
        ),
        CliConfigSettingDefinition(
            key="composeEnv", label="Compose environment", type="string[]", default=[],
            description="Names of the server's environment variables the compose CLI may see (for ${VAR} in compose files); "
                        "nothing else of the server's environment is passed, and names starting with DOCKER_ or COMPOSE_ are ignored",
        ),
        CliConfigSettingDefinition(
            key="composeTimeoutSeconds", label="Compose time limit (seconds)", type="number", default=900,
            description="Time limit of one compose up (down has 120 s)", validation=CliConfigValidation(min=10, max=3600),
        ),
        CliConfigSettingDefinition(
            key="statsIntervalSeconds", label="Stats sampling interval (seconds)", type="number", default=30,
            description="Seconds between two samples of the running containers (the Overview charts); 0 turns the sampler off, 1-4 are used as 5",
            validation=CliConfigValidation(min=0, max=3600),
        ),
        CliConfigSettingDefinition(
            key="statsHistoryHours", label="Stats history (hours)", type="number", default=24,
            description="How long samples and event counts are kept in memory", validation=CliConfigValidation(min=1, max=168),
        ),
        CliConfigSettingDefinition(
            key="timeoutSeconds", label="Timeout (seconds)", type="number", default=15,
            description="Timeout of one Engine API call (not of streams, pulls or exec)",
            validation=CliConfigValidation(min=1, max=120),
        ),
    ]


def docker_settings() -> list[CliConfigSettingDefinition]:
    """The settings with the hints of the form: groups, units, placeholders, visibility and choices (keys, defaults and stored values unchanged)."""
    return add_config_hints(_docker_settings(), {
        "endpoint": {"group": "Engine", "placeholder": "unix:///var/run/docker.sock"},
        "timeoutSeconds": {"group": "Engine", "unit": "seconds"},
        "hosts": {
            "group": "Engine",
            "items": {
                "keyField": "name",
                "fields": [
                    CliConfigSettingDefinition(key="name", label="Name", type="string", required=True, validation=CliConfigValidation(pattern="^[a-z0-9][a-z0-9-]{0,31}$"), placeholder="staging"),
                    CliConfigSettingDefinition(key="endpoint", label="Endpoint", type="string", required=True, validation=CliConfigValidation(max=500), placeholder="tcp://10.0.0.5:2376"),
                    CliConfigSettingDefinition(key="tlsCa", label="TLS CA file", type="string", validation=CliConfigValidation(max=500), placeholder="/etc/docker/certs/ca.pem"),
                    CliConfigSettingDefinition(key="tlsCert", label="TLS certificate file", type="string", validation=CliConfigValidation(max=500), placeholder="/etc/docker/certs/cert.pem"),
                    CliConfigSettingDefinition(key="tlsKey", label="TLS key file", type="string", validation=CliConfigValidation(max=500), placeholder="/etc/docker/certs/key.pem"),
                    CliConfigSettingDefinition(key="tlsVerify", label="Verify the certificate", type="boolean", default=True),
                ],
            },
        },
        "tlsCa": {"group": "TLS", "visible_when": _TLS_ENDPOINT, "placeholder": "/etc/docker/certs/ca.pem"},
        "tlsCert": {"group": "TLS", "visible_when": _TLS_ENDPOINT, "placeholder": "/etc/docker/certs/cert.pem"},
        "tlsKey": {"group": "TLS", "visible_when": _TLS_ENDPOINT, "placeholder": "/etc/docker/certs/key.pem"},
        "tlsVerify": {"group": "TLS", "visible_when": _TLS_ENDPOINT},
        "composeRoots": {"group": "Compose", "placeholder": "/srv/stacks"},
        "composeCommand": {"group": "Compose", "placeholder": "docker compose"},
        "composeHosts": {"group": "Compose", "choices": {"provider": "docker.hosts"}},
        "composeEnv": {"group": "Compose", "placeholder": "TZ"},
        "composeTimeoutSeconds": {"group": "Compose", "unit": "seconds"},
        "readOnly": {"group": "Safety"},
        "hide": {"group": "Safety", "choices": {"provider": "docker.containers", "allowCustom": True}, "placeholder": "postgres*"},
        "protect": {"group": "Safety", "choices": {"provider": "docker.containers", "allowCustom": True}, "placeholder": "label:protected"},
        "allowUnprotected": {"group": "Safety"},
        "bindMounts": {"group": "Safety", "placeholder": "/srv/data"},
        "allowPrivileged": {"group": "Safety"},
        "statsIntervalSeconds": {"group": "Stats", "advanced": True, "unit": "seconds"},
        "statsHistoryHours": {"group": "Stats", "advanced": True, "unit": "hours"},
    })


class DockerSettings:
    """The settings of the plugin, read on every call (tests change the attributes of one)."""

    def __init__(
        self, endpoint: str = "", tls_ca: Optional[str] = None, tls_cert: Optional[str] = None, tls_key: Optional[str] = None,
        tls_verify: bool = True, hosts: Optional[dict[str, Any]] = None, read_only: bool = False,
        hide: Optional[list[str]] = None, protect: Optional[list[str]] = None, timeout_seconds: float = 15,
        compose_roots: Optional[list[str]] = None, allow_unprotected: bool = False, compose_command: str = "docker compose",
        compose_timeout_seconds: float = 900, compose_hosts: Optional[list[str]] = None, compose_env: Optional[list[str]] = None,
        bind_mounts: Optional[list[str]] = None, allow_privileged: bool = False, stats_interval_seconds: float = 30,
        stats_history_hours: float = 24,
    ) -> None:
        self.endpoint = endpoint
        self.tls_ca = tls_ca
        self.tls_cert = tls_cert
        self.tls_key = tls_key
        self.tls_verify = tls_verify
        #: ``{ "<name>": { "endpoint": ..., "tlsCa": ..., "tlsCert": ..., "tlsKey": ..., "tlsVerify": ... } }``.
        self.hosts: dict[str, Any] = hosts if hosts is not None else {}
        self.read_only = read_only
        self.hide: list[str] = hide if hide is not None else []
        self.protect: list[str] = protect if protect is not None else []
        self.timeout_seconds = timeout_seconds
        #: Folders whose compose files may be shown (empty: no compose file is ever read).
        self.compose_roots: list[str] = compose_roots if compose_roots is not None else []
        #: Serve callers that are not signed in.
        self.allow_unprotected = allow_unprotected
        #: The compose CLI (words split like a shell line, run without a shell).
        self.compose_command = compose_command
        #: Time limit of one ``up`` in seconds (10-3600).
        self.compose_timeout_seconds = compose_timeout_seconds
        #: The hosts compose may change.
        self.compose_hosts: list[str] = compose_hosts if compose_hosts is not None else ["local"]
        #: Names of the server's environment variables the compose CLI may see.
        self.compose_env: list[str] = compose_env if compose_env is not None else []
        #: Host folders a created or edited container may bind-mount (absolute paths; empty: no bind mounts).
        self.bind_mounts: list[str] = bind_mounts if bind_mounts is not None else []
        #: Allow the settings that give a container power over the host (privileged, capAdd, devices, host namespaces, ...).
        self.allow_privileged = allow_privileged
        #: Seconds between two samples of the running containers (0 is off, 1-4 are used as 5).
        self.stats_interval_seconds = stats_interval_seconds
        #: Hours of samples and event counts kept in memory (1-168).
        self.stats_history_hours = stats_history_hours

    def __repr__(self) -> str:  # never shows key paths
        return f"DockerSettings(endpoint={self.endpoint!r}, read_only={self.read_only!r})"

    def host_config(self) -> DockerHostConfig:
        return DockerHostConfig(
            endpoint=self.endpoint.strip(), tls_ca=self.tls_ca or None, tls_cert=self.tls_cert or None,
            tls_key=self.tls_key or None, tls_verify=self.tls_verify is not False,
        )


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _list(value: Any) -> list[str]:
    return [s for s in (str(v).strip() for v in value) if s] if isinstance(value, (list, tuple)) else []


def _bounded(raw: Any, fallback: int, low: int, high: int) -> int:
    """A whole number within ``low`` and ``high`` (0 is a value); empty or not a number: ``fallback``."""
    if raw is None or raw == "" or isinstance(raw, bool):
        return fallback
    try:
        n = float(raw)
    except (TypeError, ValueError):
        return fallback
    if n != n or n in (float("inf"), float("-inf")):
        return fallback
    return int(min(high, max(low, math.floor(n))))


def read_docker_settings(value: Callable[[str], Any]) -> DockerSettings:
    """The plugin's settings from a provider's ``value("settings", key)``, read on every call."""
    hosts = value("hosts")
    parsed: Any = hosts
    if isinstance(hosts, str):
        try:
            parsed = json.loads(hosts)
        except ValueError:
            parsed = {}
    try:
        timeout = float(value("timeoutSeconds"))
    except (TypeError, ValueError):
        timeout = 15.0
    if timeout != timeout or timeout < 1:
        timeout = 15.0
    timeout = min(120.0, timeout)
    try:
        compose_timeout = float(value("composeTimeoutSeconds"))
    except (TypeError, ValueError):
        compose_timeout = 900.0
    compose_timeout = min(3600.0, compose_timeout) if compose_timeout == compose_timeout and compose_timeout >= 10 else 900.0
    raw_hosts = value("composeHosts")
    return DockerSettings(
        endpoint=_text(value("endpoint")),
        tls_ca=_text(value("tlsCa")) or None,
        tls_cert=_text(value("tlsCert")) or None,
        tls_key=_text(value("tlsKey")) or None,
        tls_verify=value("tlsVerify") is not False,
        hosts=parsed if isinstance(parsed, dict) else {},
        read_only=value("readOnly") is True,
        hide=_list(value("hide")),
        protect=_list(value("protect")),
        compose_roots=_list(value("composeRoots")),
        allow_unprotected=value("allowUnprotected") is True,
        compose_command=_text(value("composeCommand")) or "docker compose",
        compose_timeout_seconds=int(compose_timeout) if compose_timeout.is_integer() else compose_timeout,
        compose_hosts=_list(raw_hosts) if raw_hosts is not None else ["local"],
        compose_env=_list(value("composeEnv")),
        bind_mounts=_list(value("bindMounts")),
        allow_privileged=value("allowPrivileged") is True,
        stats_interval_seconds=_bounded(value("statsIntervalSeconds"), 30, 0, 3600),
        stats_history_hours=_bounded(value("statsHistoryHours"), 24, 1, 168),
        timeout_seconds=int(timeout) if timeout.is_integer() else timeout,
    )
