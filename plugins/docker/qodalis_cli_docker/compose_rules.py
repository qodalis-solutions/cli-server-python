"""The compose allow-lists (third review): a list of forbidden compose fields never ends, so a file is checked against the keys
that are allowed; anything else needs ``allowPrivileged``.  These checks read the JSON ``compose config --format json`` printed and
need no engine; the rules that need the engine (container modes, volumes, names) stay in the service."""

from __future__ import annotations

import re
from typing import Any, NoReturn, Optional

from .engine import DockerError

TOP_LEVEL_KEYS = {"name", "services", "networks", "volumes", "secrets", "configs"}

SERVICE_KEYS = {
    "annotations", "attach", "build", "blkio_config", "cap_drop", "command", "configs", "container_name", "cpu_count", "cpu_percent", "cpu_period", "cpu_quota",
    "cpu_rt_period", "cpu_rt_runtime", "cpu_shares", "cpus", "cpuset", "depends_on", "deploy", "dns", "dns_opt", "dns_search", "domainname", "entrypoint",
    "environment", "expose", "external_links", "extra_hosts", "healthcheck", "hostname", "image", "init", "ipc", "labels", "links", "logging",
    "mac_address", "mem_limit", "mem_reservation", "mem_swappiness", "memswap_limit", "network_mode", "networks", "oom_score_adj", "pid", "pids_limit", "platform",
    "ports", "post_start", "pre_stop", "pull_policy", "read_only", "restart", "scale", "secrets", "shm_size", "stdin_open", "stop_grace_period", "stop_signal",
    "sysctls", "tmpfs", "tty", "ulimits", "user", "volumes", "volumes_from", "working_dir", "profiles", "env_file", "label_file",
}

DEPLOY_KEYS = {"resources", "replicas", "restart_policy", "labels", "mode", "update_config", "rollback_config", "placement"}

BUILD_KEYS = {"context", "dockerfile", "dockerfile_inline", "args", "target", "labels", "tags", "shm_size", "extra_hosts", "platforms", "pull", "no_cache", "additional_contexts"}

#: The log drivers that are free: their options are free too.
LOG_DRIVERS = {"json-file", "local", "journald", "none"}

_NETWORK_KEYS = {"name", "external", "labels", "attachable", "internal", "enable_ipv6", "ipam", "driver"}
_IPAM_CONFIG_KEYS = {"subnet", "gateway", "ip_range"}
_VOLUME_KEYS = {"name", "external", "labels", "driver"}


def _extension(key: str) -> bool:
    """``x-…`` entries are compose's own extension fields: they are inert, so they are not checked."""
    return key.startswith("x-")


def _absent(value: Any) -> bool:
    """An absent value: compose prints ``null`` for fields it has no value for."""
    return value is None


def _entries(value: Any) -> list[tuple[str, Any]]:
    return list(value.items()) if isinstance(value, dict) else []


def first_line(text: str, max_length: int = 300) -> str:
    """The first line of a compose message, at most 300 characters (a parse error quotes as little of a file as possible)."""
    for line in re.split(r"\r?\n", text):
        if line.strip():
            return line.strip()[:max_length]
    return ""


def compose_version_of(text: Optional[str]) -> Optional[tuple[int, int]]:
    """``2.23.3`` / ``v5.7.1`` / ``Docker Compose version v2.24.0`` -> (major, minor); None when it has no version."""
    m = re.search(r"(\d+)\.(\d+)", text or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def compose_too_old(text: Optional[str]) -> bool:
    """Whether a compose version is older than 2.24 (the first with ``config --no-env-resolution``); an unknown version is not."""
    v = compose_version_of(text)
    return v is not None and (v[0] < 2 or (v[0] == 2 and v[1] < 24))


def _needs(at: str, key: str) -> NoReturn:
    raise DockerError(400, f"{at}{key} needs the allowPrivileged setting")


def check_top_level_keys(config: Any, allow_privileged: bool) -> None:
    """The top-level keys of the file: anything but name, services, networks, volumes, secrets and configs is 400 ``<key> is not supported``."""
    if allow_privileged:
        return
    for key in (config if isinstance(config, dict) else {}):
        if key not in TOP_LEVEL_KEYS and not _extension(key):
            raise DockerError(400, f"{key} is not supported")


def check_service_keys(service: str, d: Any, allow_privileged: bool) -> None:
    """The keys of one service (and of its ``deploy`` and hooks): every key outside the allowed ones is 400
    ``service <s>: <key> needs the allowPrivileged setting``."""
    if allow_privileged:
        return
    at = f"service {service}: "
    for key, value in _entries(d):
        if _extension(key):
            continue
        if key not in SERVICE_KEYS:
            if _absent(value):
                continue
            _needs(at, key)
    deploy = d.get("deploy") if isinstance(d, dict) else None
    if isinstance(deploy, dict):
        for key, value in deploy.items():
            if key not in DEPLOY_KEYS and not _absent(value) and not _extension(key):
                _needs(at, f"deploy.{key}")
        mode = deploy.get("mode")
        if mode is not None and mode not in ("replicated", "global"):
            _needs(at, "deploy.mode")
        resources = deploy.get("resources")
        if isinstance(resources, dict):
            for key, value in resources.items():
                if key not in ("limits", "reservations") and not _absent(value):
                    _needs(at, f"deploy.resources.{key}")
            reservations = resources.get("reservations")
            devices = reservations.get("devices") if isinstance(reservations, dict) else None
            if isinstance(devices, list) and devices:
                _needs(at, "deploy.resources.reservations.devices")
    logging_def = d.get("logging") if isinstance(d, dict) else None
    driver = logging_def.get("driver") if isinstance(logging_def, dict) else None
    if isinstance(driver, str) and driver and driver not in LOG_DRIVERS:
        raise DockerError(400, f"{at}logging driver {driver} needs the allowPrivileged setting")
    annotations = d.get("annotations") if isinstance(d, dict) else None
    if isinstance(annotations, list):
        keys = [str(a).split("=")[0] for a in annotations]
    elif isinstance(annotations, dict):
        keys = list(annotations.keys())
    else:
        keys = []
    risky = next((k for k in keys if k.startswith("run.oci.") or k.startswith("io.containerd.")), None)
    if risky is not None:
        raise DockerError(400, f"{at}annotation {risky} needs the allowPrivileged setting")
    for hook in ("post_start", "pre_stop"):
        items = d.get(hook) if isinstance(d, dict) else None
        if isinstance(items, list) and any(isinstance(x, dict) and x.get("privileged") is True for x in items):
            _needs(at, hook)


def _registry_cache(entry: Any) -> bool:
    if isinstance(entry, str):
        m = re.search(r"(?:^|,)type=([^,]+)", entry)
        return m is None or m.group(1) == "registry"
    if isinstance(entry, dict):
        return entry.get("type") is None or entry.get("type") == "registry"
    return False


def check_build_keys(service: str, build: Any) -> None:
    """``build``: only the allowed keys (``cache_from`` and ``cache_to`` only of the registry type); the rest is 400
    ``service <s>: build.<key> is not allowed``."""
    if not isinstance(build, dict):
        return
    at = f"service {service}: "

    def refuse(key: str) -> NoReturn:
        raise DockerError(400, f"{at}build.{key} is not allowed")

    for key, value in build.items():
        if key in ("cache_from", "cache_to"):
            entries = value if isinstance(value, list) else [] if value is None else [value]
            if not all(_registry_cache(e) for e in entries):
                refuse(key)
            continue
        if key not in BUILD_KEYS and not _absent(value) and not _extension(key):
            refuse(key)


def check_network_entries(networks: Any, allow_privileged: bool) -> None:
    """Top-level ``networks``: the allowed keys; ``driver_opts`` or a driver other than ``bridge`` is 400
    ``network <name>: driver options need the allowPrivileged setting``."""
    if allow_privileged or not isinstance(networks, dict):
        return
    for name, d in networks.items():
        if not isinstance(d, dict):
            continue

        def drivers() -> NoReturn:
            raise DockerError(400, f"network {name}: driver options need the allowPrivileged setting")

        if d.get("driver_opts") is not None and isinstance(d["driver_opts"], dict) and len(d["driver_opts"]):
            drivers()
        if isinstance(d.get("driver"), str) and d["driver"] and d["driver"] != "bridge":
            drivers()
        for key, value in d.items():
            if key == "driver_opts" or key in _NETWORK_KEYS or _absent(value) or _extension(key):
                continue
            raise DockerError(400, f"network {name}: {key} needs the allowPrivileged setting")
        ipam = d.get("ipam")
        if isinstance(ipam, dict):
            for key, value in ipam.items():
                if key == "config" or _absent(value) or (isinstance(value, (dict, list)) and not len(value)):
                    continue
                raise DockerError(400, f"network {name}: ipam needs the allowPrivileged setting")
            for entry in ipam.get("config") if isinstance(ipam.get("config"), list) else []:
                for key, value in _entries(entry):
                    if key not in _IPAM_CONFIG_KEYS and not _absent(value):
                        raise DockerError(400, f"network {name}: ipam needs the allowPrivileged setting")


def check_volume_entries(volumes: Any, allow_privileged: bool) -> None:
    """Top-level ``volumes``: ``name``, ``external``, ``labels`` and ``driver`` local without ``driver_opts`` (anything else needs
    ``allowPrivileged``)."""
    if allow_privileged or not isinstance(volumes, dict):
        return
    for name, d in volumes.items():
        if not isinstance(d, dict):
            continue
        opts = d.get("driver_opts")
        if (isinstance(opts, dict) and len(opts)) or (isinstance(d.get("driver"), str) and d["driver"] and d["driver"] != "local"):
            raise DockerError(400, f"volume {name}: driver options need the allowPrivileged setting")
        for key, value in d.items():
            if key == "driver_opts" or key in _VOLUME_KEYS or _absent(value) or _extension(key):
                continue
            raise DockerError(400, f"volume {name}: {key} needs the allowPrivileged setting")
