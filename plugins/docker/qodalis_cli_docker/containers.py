"""Creating and editing containers (section 13 of the contract): the ContainerSpec a person writes, its validation, the rules of
the ``bindMounts`` and ``allowPrivileged`` settings, the mapping to the Engine API's create body, the spec of an existing
container (image defaults left out, secrets masked) and the comparison that tells an edit the engine can do in place from one
that recreates the container.  Pure functions (a spec is a plain dict with the contract's field names): the service does the
engine calls.  The rules are those of the Node plugin (``plugins/docker/containers.ts``)."""

from __future__ import annotations

import ipaddress
import json
import math
import os
import re
from functools import cmp_to_key
from typing import Any, Callable, NoReturn, Optional

from .compose_rules import LOG_DRIVERS
from .engine import DockerError
from .shapes import MASK, mask_env, normalize_image_ref

ContainerSpec = dict[str, Any]

#: The fields an edit can apply in place with the engine's update call (everything else recreates the container).
IN_PLACE_FIELDS = frozenset({"restartPolicy", "maxRetries", "memoryBytes", "memoryReservationBytes", "memorySwapBytes", "cpus", "cpuShares", "cpusetCpus", "pidsLimit"})

MIN_MEMORY_BYTES = 6291456
MAX_SAFE_INTEGER = 9007199254740991
COMPOSE_LABEL_PREFIX = "com.docker.compose."
#: Dropped when a stack's container is recreated by hand: the next ``docker compose up`` then recreates it from its file.
COMPOSE_CONFIG_HASH = "com.docker.compose.config-hash"
DEFAULT_SHM = 67108864
_SPEC_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")
_NETWORK_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}")
_VOLUME_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*")
_WHITESPACE = re.compile(r"\s")


def bad(text: str) -> NoReturn:
    raise DockerError(400, text)


def _is_object(v: Any) -> bool:
    return isinstance(v, dict)


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def clean(v: Any) -> Any:
    """A whole float as an int (``30.0`` is ``30`` in JSON, as in JavaScript)."""
    if isinstance(v, float) and math.isfinite(v) and v.is_integer():
        return int(v)
    return v


def js_round(x: float) -> int:
    """``Math.round``: halves go up."""
    return math.floor(x + 0.5)


def _text(v: Any, field: str, max_: int = 4096) -> str:
    if not isinstance(v, str):
        bad(f"{field} must be a string")
    if len(v) > max_:
        bad(f"{field} is too long ({max_} characters at most)")
    return v


def _flag(v: Any, field: str) -> bool:
    if not isinstance(v, bool):
        bad(f"{field} must be true or false")
    return v


def _whole(v: Any, field: str, min_: int, max_: int) -> int:
    if not _is_number(v) or (isinstance(v, float) and not (math.isfinite(v) and v.is_integer())) or v < min_ or v > max_:
        bad(f"{field} must be a whole number from {min_} to {max_}")
    return int(v)


def _list(v: Any, field: str, max_: int, item: Optional[Callable[[Any, str], str]] = None) -> list[str]:
    if not isinstance(v, list):
        bad(f"{field} must be an array of strings")
    if len(v) > max_:
        bad(f"{field} has too many entries ({max_} at most)")
    pick = item or (lambda x, at: _text(x, at, 4096))
    return [pick(x, f"{field}[{i}]") for i, x in enumerate(v)]


def _objects(v: Any, field: str, max_: int) -> list[dict[str, Any]]:
    if not isinstance(v, list):
        bad(f"{field} must be an array")
    if len(v) > max_:
        bad(f"{field} has too many entries ({max_} at most)")
    out: list[dict[str, Any]] = []
    for i, x in enumerate(v):
        if not _is_object(x):
            bad(f"{field}[{i}] must be an object")
        out.append(x)
    return out


def _only(o: dict[str, Any], allowed: list[str], at: str) -> None:
    for k in o:
        if k not in allowed:
            bad(f"unknown field {at}.{k}")


def _string_map(v: Any, field: str, max_: int) -> dict[str, str]:
    if not _is_object(v):
        bad(f"{field} must be an object of strings")
    if len(v) > max_:
        bad(f"{field} has too many entries ({max_} at most)")
    out: dict[str, str] = {}
    for k, value in v.items():
        if not k or len(k) > 255:
            bad(f"{field} has an invalid key")
        if not isinstance(value, str):
            bad(f"{field} must be an object of strings")
        out[k] = _text(value, f"{field}.{k}", 4096)
    return out


def _is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


def _is_ipv4(value: str) -> bool:
    try:
        ipaddress.IPv4Address(value)
        return True
    except ValueError:
        return False


def _is_ipv6(value: str) -> bool:
    try:
        ipaddress.IPv6Address(value)
        return True
    except ValueError:
        return False


def _ip(v: Any, field: str) -> str:
    value = _text(v, field, 64)
    return value if _is_ip(value) else bad(f"{field} must be an IP address")


NETWORK_BUILTIN_MODES = ["bridge", "default", "none", "host"]


def is_special_mode(mode: Optional[str]) -> bool:
    """Whether a network mode names no network the container is attached to (``host``, ``none``, ``container:<x>``)."""
    return mode == "host" or mode == "none" or (mode is not None and mode.startswith("container:"))


def _present(o: dict[str, Any], key: str) -> bool:
    return o.get(key) is not None


# ------------------------------------------------------------------------------------------------------------------
# The fields, in the order of the contract: the order of the spec read and of the checks
# ------------------------------------------------------------------------------------------------------------------


def _f_name(v: Any) -> Any:
    return v if isinstance(v, str) and _SPEC_NAME.fullmatch(v) else bad("name must start with a letter or digit and contain only letters, digits, _ . - (128 characters at most)")


def _f_image(v: Any) -> Any:
    return v if isinstance(v, str) and 1 <= len(v) <= 255 and not _WHITESPACE.search(v) else bad("image must be an image name without spaces (1 to 255 characters), for example nginx:1.27")


def _f_command(v: Any) -> Any:
    return _list(v, "command", 256, lambda x, at: _text(x, at, 65536))


def _f_entrypoint(v: Any) -> Any:
    return _list(v, "entrypoint", 256, lambda x, at: _text(x, at, 65536))


def _f_workdir(v: Any) -> Any:
    value = _text(v, "workdir")
    return value if value.startswith("/") else bad("workdir must be an absolute path")


def _f_user(v: Any) -> Any:
    return v if isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9_.$-]+(:[A-Za-z0-9_.$-]+)?", v) and len(v) <= 128 else bad("user must be user or user:group")


def _f_hostname(v: Any) -> Any:
    return v if isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,254}", v) else bad("hostname must be a host name")


def _f_domainname(v: Any) -> Any:
    return v if isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,254}", v) else bad("domainname must be a domain name")


def _env_item(x: Any, at: str) -> str:
    entry = _text(x, at, 65536)
    eq = entry.find("=")
    if eq < 1:
        bad(f"{at} must be NAME=value")
    if not _ENV_NAME.fullmatch(entry[:eq]):
        bad(f"env name {entry[:eq]} is invalid")
    return entry


def _f_env(v: Any) -> Any:
    return _list(v, "env", 200, _env_item)


def _f_labels(v: Any) -> Any:
    labels = _string_map(v, "labels", 100)
    if any(k.startswith(COMPOSE_LABEL_PREFIX) for k in labels):
        bad("labels com.docker.compose.* are reserved")
    return labels


def _f_tty(v: Any) -> Any:
    return _flag(v, "tty")


def _f_open_stdin(v: Any) -> Any:
    return _flag(v, "openStdin")


def _f_ports(v: Any) -> Any:
    out_ports: list[dict[str, Any]] = []
    for i, p in enumerate(_objects(v, "ports", 100)):
        at = f"ports[{i}]"
        _only(p, ["private", "public", "ip", "type"], at)
        if "private" not in p:
            bad(f"{at}.private is required")
        out: dict[str, Any] = {"private": _whole(p["private"], f"{at}.private", 1, 65535)}
        if _present(p, "public"):
            out["public"] = _whole(p["public"], f"{at}.public", 0, 65535)
        if _present(p, "ip"):
            out["ip"] = _ip(p["ip"], f"{at}.ip")
        if _present(p, "type"):
            out["type"] = p["type"] if p["type"] in ("tcp", "udp", "sctp") else bad(f"{at}.type must be tcp, udp or sctp")
        out_ports.append(out)
    return out_ports


def _f_publish_all(v: Any) -> Any:
    return _flag(v, "publishAll")


def _f_mounts(v: Any) -> Any:
    mounts: list[dict[str, Any]] = []
    for i, m in enumerate(_objects(v, "mounts", 50)):
        at = f"mounts[{i}]"
        _only(m, ["type", "source", "destination", "readOnly", "tmpfsSizeBytes"], at)
        if m.get("type") not in ("volume", "bind", "tmpfs"):
            bad(f"{at}.type must be volume, bind or tmpfs")
        out: dict[str, Any] = {"type": m["type"], "destination": _text(m.get("destination"), f"{at}.destination")}
        if not out["destination"].startswith("/"):
            bad(f"{at}.destination must be an absolute path")
        has_source = _present(m, "source")
        if out["type"] == "tmpfs" and has_source:
            bad(f"{at}: tmpfs mounts take no source")
        if out["type"] == "bind":
            if not has_source:
                bad(f"{at}.source is required for a bind mount")
            out["source"] = _text(m["source"], f"{at}.source")
            if not out["source"].startswith("/"):
                bad(f"{at}.source must be an absolute path")
        if out["type"] == "volume" and has_source:
            out["source"] = _text(m["source"], f"{at}.source", 255)
            if not _VOLUME_NAME.fullmatch(out["source"]):
                bad(f"{at}.source must be a volume name")
        if _present(m, "readOnly"):
            out["readOnly"] = _flag(m["readOnly"], f"{at}.readOnly")
        if _present(m, "tmpfsSizeBytes"):
            if out["type"] != "tmpfs":
                bad(f"{at}.tmpfsSizeBytes only applies to tmpfs mounts")
            out["tmpfsSizeBytes"] = _whole(m["tmpfsSizeBytes"], f"{at}.tmpfsSizeBytes", 0, MAX_SAFE_INTEGER)
        mounts.append(out)
    seen: set[str] = set()
    for m in mounts:
        if m["destination"] in seen:
            bad(f"more than one mount has destination {m['destination']}")
        seen.add(m["destination"])
    return mounts


def _f_network_mode(v: Any) -> Any:
    mode = _text(v, "networkMode", 300)
    if mode in NETWORK_BUILTIN_MODES or _NETWORK_NAME.fullmatch(mode) or re.fullmatch(r"container:[A-Za-z0-9][A-Za-z0-9_.-]*", mode):
        return mode
    return bad("networkMode must be bridge, none, host, container:<container> or a network name")


def _alias(x: Any, a: str) -> str:
    return x if isinstance(x, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}", x) else bad(f"{a} must be a network alias")


def _f_networks(v: Any) -> Any:
    networks: list[dict[str, Any]] = []
    for i, n in enumerate(_objects(v, "networks", 20)):
        at = f"networks[{i}]"
        _only(n, ["name", "aliases", "ipv4Address", "ipv6Address"], at)
        if not isinstance(n.get("name"), str) or not _NETWORK_NAME.fullmatch(n["name"]):
            bad(f"{at}.name must be a network name")
        out: dict[str, Any] = {"name": n["name"]}
        if _present(n, "aliases"):
            out["aliases"] = _list(n["aliases"], f"{at}.aliases", 50, _alias)
        if _present(n, "ipv4Address"):
            out["ipv4Address"] = n["ipv4Address"] if _is_ipv4(_text(n["ipv4Address"], f"{at}.ipv4Address", 64)) else bad(f"{at}.ipv4Address must be an IPv4 address")
        if _present(n, "ipv6Address"):
            out["ipv6Address"] = n["ipv6Address"] if _is_ipv6(_text(n["ipv6Address"], f"{at}.ipv6Address", 64)) else bad(f"{at}.ipv6Address must be an IPv6 address")
        networks.append(out)
    names: set[str] = set()
    for n in networks:
        if n["name"] in names:
            bad(f"network {n['name']} is listed twice")
        names.add(n["name"])
    return networks


def _f_dns(v: Any) -> Any:
    return _list(v, "dns", 20, lambda x, at: _ip(x, at))


def _f_dns_search(v: Any) -> Any:
    return _list(v, "dnsSearch", 20, lambda x, at: _text(x, at, 255))


def _f_dns_options(v: Any) -> Any:
    return _list(v, "dnsOptions", 20, lambda x, at: _text(x, at, 255))


def _host_item(x: Any, at: str) -> str:
    entry = _text(x, at, 512)
    colon = entry.find(":")
    return entry if 0 < colon < len(entry) - 1 and not _WHITESPACE.search(entry) else bad(f"{at} must be host:ip")


def _f_extra_hosts(v: Any) -> Any:
    return _list(v, "extraHosts", 100, _host_item)


def _f_restart_policy(v: Any) -> Any:
    return v if v in ("no", "always", "unless-stopped", "on-failure") else bad("restartPolicy must be no, always, unless-stopped or on-failure")


def _f_max_retries(v: Any) -> Any:
    return _whole(v, "maxRetries", 0, 100)


def _f_memory(v: Any) -> Any:
    n = _whole(v, "memoryBytes", 0, MAX_SAFE_INTEGER)
    return bad("memory must be at least 6 MB") if n != 0 and n < MIN_MEMORY_BYTES else n


def _f_memory_reservation(v: Any) -> Any:
    return _whole(v, "memoryReservationBytes", 0, MAX_SAFE_INTEGER)


def _f_memory_swap(v: Any) -> Any:
    return _whole(v, "memorySwapBytes", -1, MAX_SAFE_INTEGER)


def _f_cpus(v: Any) -> Any:
    if _is_number(v) and math.isfinite(v) and (v == 0 or 0.01 <= v <= 1024):
        return clean(v)
    return bad("cpus must be 0 (no limit) or a number from 0.01 to 1024")


def _f_cpu_shares(v: Any) -> Any:
    return _whole(v, "cpuShares", 0, 262144)


def _f_cpuset(v: Any) -> Any:
    return v if isinstance(v, str) and re.fullmatch(r"[0-9]+([,-][0-9]+)*", v) else bad("cpusetCpus must be a list of CPUs such as 0-2 or 0,3")


def _f_pids(v: Any) -> Any:
    return _whole(v, "pidsLimit", -1, MAX_SAFE_INTEGER)


def _f_shm(v: Any) -> Any:
    return _whole(v, "shmSizeBytes", 0, MAX_SAFE_INTEGER)


def _f_ulimits(v: Any) -> Any:
    out_list: list[dict[str, Any]] = []
    for i, u in enumerate(_objects(v, "ulimits", 50)):
        at = f"ulimits[{i}]"
        _only(u, ["name", "soft", "hard"], at)
        if not isinstance(u.get("name"), str) or not re.fullmatch(r"[a-z]{2,16}", u["name"]):
            bad(f"{at}.name must be a ulimit name such as nofile")
        out_list.append({"name": u["name"], "soft": _whole(u.get("soft"), f"{at}.soft", -1, MAX_SAFE_INTEGER), "hard": _whole(u.get("hard"), f"{at}.hard", -1, MAX_SAFE_INTEGER)})
    return out_list


def _f_healthcheck(v: Any) -> Any:
    if not _is_object(v):
        bad("healthcheck must be an object")
    _only(v, ["test", "intervalSeconds", "timeoutSeconds", "startPeriodSeconds", "retries"], "healthcheck")
    test = _list(v.get("test"), "healthcheck.test", 256, lambda x, at: _text(x, at, 65536))
    kind = test[0] if test else None
    if kind not in ("NONE", "CMD", "CMD-SHELL"):
        bad("healthcheck.test must start with NONE, CMD or CMD-SHELL")
    if kind == "NONE" and len(test) != 1:
        bad("healthcheck.test NONE takes no arguments")
    if kind == "CMD" and len(test) < 2:
        bad("healthcheck.test CMD needs a command")
    if kind == "CMD-SHELL" and len(test) != 2:
        bad("healthcheck.test CMD-SHELL takes one command line")
    out: dict[str, Any] = {"test": test}
    for key in ("intervalSeconds", "timeoutSeconds", "startPeriodSeconds"):
        if not _present(v, key):
            continue
        n = v[key]
        if not _is_number(n) or not math.isfinite(n) or n < 0 or n > 86400:
            bad(f"healthcheck.{key} must be a number of seconds from 0 to 86400")
        out[key] = clean(n)
    if _present(v, "retries"):
        out["retries"] = _whole(v["retries"], "healthcheck.retries", 0, 1000)
    return out


def _f_stop_signal(v: Any) -> Any:
    return v if isinstance(v, str) and re.fullmatch(r"([0-9]{1,3}|(SIG)?[A-Z0-9+-]{1,32})", v) else bad("stopSignal must be a signal name such as SIGTERM or a number")


def _f_stop_timeout(v: Any) -> Any:
    return _whole(v, "stopTimeoutSeconds", 0, 2147483647)


def _f_init(v: Any) -> Any:
    return _flag(v, "init")


def _f_read_only(v: Any) -> Any:
    return _flag(v, "readOnlyRootfs")


def _f_auto_remove(v: Any) -> Any:
    return _flag(v, "autoRemove")


def _f_log_driver(v: Any) -> Any:
    return v if isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", v) else bad("logDriver must be a log driver name")


def _f_log_options(v: Any) -> Any:
    return _string_map(v, "logOptions", 50)


def _f_sysctls(v: Any) -> Any:
    return _string_map(v, "sysctls", 50)


def _cap(x: Any, at: str) -> str:
    return x if isinstance(x, str) and re.fullmatch(r"[A-Za-z_]{1,40}", x) else bad(f"{at} must be a capability name such as NET_ADMIN")


def _f_cap_add(v: Any) -> Any:
    return _list(v, "capAdd", 64, _cap)


def _f_cap_drop(v: Any) -> Any:
    return _list(v, "capDrop", 64, _cap)


def _f_privileged(v: Any) -> Any:
    return _flag(v, "privileged")


def _f_devices(v: Any) -> Any:
    out_list: list[dict[str, Any]] = []
    for i, d in enumerate(_objects(v, "devices", 50)):
        at = f"devices[{i}]"
        _only(d, ["host", "container", "permissions"], at)
        out: dict[str, Any] = {"host": _text(d.get("host"), f"{at}.host")}
        if not out["host"].startswith("/"):
            bad(f"{at}.host must be an absolute path")
        if _present(d, "container"):
            out["container"] = _text(d["container"], f"{at}.container")
            if not out["container"].startswith("/"):
                bad(f"{at}.container must be an absolute path")
        if _present(d, "permissions"):
            out["permissions"] = d["permissions"] if isinstance(d["permissions"], str) and re.fullmatch(r"[rwm]{1,3}", d["permissions"]) else bad(f"{at}.permissions must be some of r, w and m")
        out_list.append(out)
    return out_list


def _f_security_opt(v: Any) -> Any:
    return _list(v, "securityOpt", 50, lambda x, at: _text(x, at, 1024))


def _f_pid_mode(v: Any) -> Any:
    return _text(v, "pidMode", 255)


def _f_ipc_mode(v: Any) -> Any:
    return _text(v, "ipcMode", 255)


def _f_userns_mode(v: Any) -> Any:
    return _text(v, "usernsMode", 255)


def _f_cgroupns_mode(v: Any) -> Any:
    return _text(v, "cgroupnsMode", 255)


def _f_platform(v: Any) -> Any:
    return v if isinstance(v, str) and re.fullmatch(r"[a-z0-9]+(/[a-z0-9_.-]+){1,2}", v) else bad("platform must be like linux/arm64")


FIELDS: dict[str, Callable[[Any], Any]] = {
    "name": _f_name, "image": _f_image, "command": _f_command, "entrypoint": _f_entrypoint, "workdir": _f_workdir, "user": _f_user,
    "hostname": _f_hostname, "domainname": _f_domainname, "env": _f_env, "labels": _f_labels, "tty": _f_tty, "openStdin": _f_open_stdin,
    "ports": _f_ports, "publishAll": _f_publish_all, "mounts": _f_mounts, "networkMode": _f_network_mode, "networks": _f_networks,
    "dns": _f_dns, "dnsSearch": _f_dns_search, "dnsOptions": _f_dns_options, "extraHosts": _f_extra_hosts, "restartPolicy": _f_restart_policy,
    "maxRetries": _f_max_retries, "memoryBytes": _f_memory, "memoryReservationBytes": _f_memory_reservation, "memorySwapBytes": _f_memory_swap,
    "cpus": _f_cpus, "cpuShares": _f_cpu_shares, "cpusetCpus": _f_cpuset, "pidsLimit": _f_pids, "shmSizeBytes": _f_shm, "ulimits": _f_ulimits,
    "healthcheck": _f_healthcheck, "stopSignal": _f_stop_signal, "stopTimeoutSeconds": _f_stop_timeout, "init": _f_init,
    "readOnlyRootfs": _f_read_only, "autoRemove": _f_auto_remove, "logDriver": _f_log_driver, "logOptions": _f_log_options, "sysctls": _f_sysctls,
    "capAdd": _f_cap_add, "capDrop": _f_cap_drop, "privileged": _f_privileged, "devices": _f_devices, "securityOpt": _f_security_opt,
    "pidMode": _f_pid_mode, "ipcMode": _f_ipc_mode, "usernsMode": _f_userns_mode, "cgroupnsMode": _f_cgroupns_mode, "platform": _f_platform,
}

SPEC_FIELD_NAMES = list(FIELDS)


def validate_spec(raw: Any) -> ContainerSpec:
    """Checks a spec; returns it with only the fields it sets (``null`` counts as missing).  400 with the text of the first problem."""
    if not _is_object(raw):
        bad("spec must be an object")
    for key in raw:
        if key not in FIELDS:
            bad(f"unknown field {key}")
    if raw.get("image") is None:
        bad("image is required")
    out: dict[str, Any] = {}
    for key in SPEC_FIELD_NAMES:
        value = raw.get(key)
        if value is None:
            continue
        out[key] = FIELDS[key](value)
    if "maxRetries" in out and out.get("restartPolicy") != "on-failure":
        bad("maxRetries only applies to restartPolicy on-failure")
    if out.get("networks"):
        if is_special_mode(out.get("networkMode")):
            bad(f"networks cannot be set with network mode {out['networkMode']}")
        mode = out.get("networkMode")
        if mode and mode not in NETWORK_BUILTIN_MODES and not any(n["name"] == mode for n in out["networks"]):
            bad(f"networkMode {mode} must be one of the networks")
    return out


# ------------------------------------------------------------------------------------------------------------------
# The rules of the settings
# ------------------------------------------------------------------------------------------------------------------


def normalize_host_path(path: str) -> Optional[str]:
    """``/a/./b//c/`` -> ``/a/b/c``, ``..`` resolved; None for a path that is not absolute or climbs above the root."""
    if not path.startswith("/"):
        return None
    parts: list[str] = []
    for part in path.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                return None
            parts.pop()
            continue
        parts.append(part)
    return "/" + "/".join(parts)


def is_under(path: str, root: str) -> bool:
    return root == "/" or path == root or path.startswith(f"{root}/")


def bind_allowed(source: str, allowed: list[str]) -> bool:
    """Whether a bind source is one of the allowed folders or lies under one (compared as text after normalizing)."""
    path = normalize_host_path(source)
    if path is None:
        return False
    for root in allowed:
        r = normalize_host_path(root.strip())
        if r is not None and is_under(path, r):
            return True
    return False


def _real_of(path: str) -> Optional[str]:
    """The real path of an existing path, or None."""
    try:
        return os.path.realpath(path, strict=True)
    except OSError:
        return None


def compose_source_verdict(source: str, bind_mounts: list[str], own_folder: Optional[str] = None) -> str:
    """Compose bind sources and files, on the server's disk: the stack's own folder (when ``own_folder`` is given) and ``bindMounts``
    are the allowed roots.  An existing source is resolved with its real path (links followed) and must still lie under one; a source
    that does not exist is allowed only under ``bindMounts`` (as text), never under the stack folder.  The stack folder itself is
    never a source (``folder``) unless a ``bindMounts`` root covers it.  ``ok``, ``outside`` or ``folder``."""
    text = normalize_host_path(source)
    if text is None:
        return "outside"
    roots = [r for r in (normalize_host_path(b.strip()) for b in bind_mounts) if r is not None]
    real = _real_of(source)
    if real is None:
        return "ok" if any(is_under(text, r) for r in roots) else "outside"
    real_roots = [x for r in roots for x in (r, _real_of(r)) if x is not None]
    by_mounts = any(is_under(real, r) for r in real_roots)
    if own_folder is not None and is_under(text, own_folder) and is_under(real, own_folder):
        return "folder" if real == own_folder and not by_mounts else "ok"
    return "ok" if by_mounts else "outside"


def compose_source_allowed(source: str, bind_mounts: list[str], own_folder: Optional[str] = None) -> bool:
    return compose_source_verdict(source, bind_mounts, own_folder) == "ok"


def nested_bind(binds: list[dict[str, Any]]) -> Optional[tuple[str, str]]:
    """The first bind of a list that lies strictly inside a read-write bind of the same list (so a container could swap a folder
    another bind uses), as ``(inner, outer)``.  Each bind is ``{"source": str, "readOnly": bool}``."""
    paths = [{**b, "path": normalize_host_path(b["source"]) or b["source"]} for b in binds]
    for inner in paths:
        outer = next((o for o in paths if not o["readOnly"] and o["path"] != inner["path"] and is_under(inner["path"], o["path"])), None)
        if outer is not None:
            return inner["source"], outer["source"]
    return None


def _bind_key(m: dict[str, Any]) -> str:
    source = m.get("source") or ""
    return f"{normalize_host_path(source) or source}\u0000{m['destination']}"


def check_bind_mounts(spec: ContainerSpec, allowed: list[str], current: Optional[ContainerSpec] = None) -> None:
    """The ``bindMounts`` rule.  A bind mount the container already has (same source and destination, not widened from
    read-only to read-write) is kept without the setting."""
    had = {_bind_key(m): m for m in ((current or {}).get("mounts") or []) if m.get("type") == "bind"}
    for m in spec.get("mounts") or []:
        if m.get("type") != "bind":
            continue
        existing = had.get(_bind_key(m))
        if existing is not None and (m.get("readOnly") is True or existing.get("readOnly") is not True):
            continue
        if not any(a.strip() for a in allowed):
            bad("bind mounts are not allowed (see the bindMounts setting)")
        if not bind_allowed(m["source"], allowed):
            bad(f"bind mount {m['source']} is outside the allowed folders")
    # no bind lies inside the source of a read-write bind of the same container (it could swap that folder)
    nested = nested_bind([{"source": m["source"], "readOnly": m.get("readOnly") is True} for m in spec.get("mounts") or [] if m.get("type") == "bind"])
    if nested is not None:
        bad(f"bind mount {nested[0]} lies inside the read-write bind {nested[1]}")


def host_network_named(spec: Optional[ContainerSpec]) -> bool:
    """Whether the spec puts the container on the host network: ``networkMode`` host, or a network named ``host`` (the engine makes
    that the mode)."""
    return bool(spec) and (spec.get("networkMode") == "host" or any(n.get("name") == "host" for n in spec.get("networks") or []))  # type: ignore[union-attr]


def privileged_fields(spec: ContainerSpec) -> list[str]:
    """The fields of a spec that ``allowPrivileged`` gates, as set (an empty list when it sets none)."""
    fields: list[str] = []
    if spec.get("privileged") is True:
        fields.append("privileged")
    if spec.get("capAdd"):
        fields.append("capAdd")
    if spec.get("devices"):
        fields.append("devices")
    if spec.get("securityOpt"):
        fields.append("securityOpt")
    for f in ("networkMode", "pidMode", "ipcMode", "usernsMode", "cgroupnsMode"):
        if spec.get(f) == "host" or (f == "networkMode" and host_network_named(spec)):
            fields.append(f)
    return fields


def uses_host_power(inspect: Any) -> bool:
    """Whether a container (its inspect answer) is privileged or uses a host network, pid, ipc, userns or cgroupns mode."""
    h = (inspect or {}).get("HostConfig") or {}
    return h.get("Privileged") is True or any(h.get(k) == "host" for k in ("NetworkMode", "PidMode", "IpcMode", "UsernsMode", "CgroupnsMode"))


def has_gated_powers(inspect: Any) -> bool:
    """Whether a container (its inspect answer) has any power ``allowPrivileged`` gates: privileged, added capabilities, devices,
    security options, a host namespace, or what a spec cannot express (device cgroup rules, device requests, UTS host, a runtime, a
    cgroup parent, extra groups)."""
    h = (inspect or {}).get("HostConfig") or {}

    def filled(v: Any) -> bool:
        return isinstance(v, list) and len(v) > 0
    return (
        uses_host_power(inspect)
        or filled(h.get("CapAdd")) or filled(h.get("Devices")) or filled(h.get("SecurityOpt"))
        or filled(h.get("DeviceCgroupRules")) or filled(h.get("DeviceRequests")) or filled(h.get("GroupAdd"))
        or h.get("UTSMode") == "host"
        or (isinstance(h.get("Runtime"), str) and h["Runtime"] not in ("", "runc"))
        or (isinstance(h.get("CgroupParent"), str) and h["CgroupParent"] != "")
    )


def has_bind_outside(inspect: Any, allowed: list[str]) -> bool:
    """Whether a container has a bind mount (its inspect answer) that ``bindMounts`` would not allow."""
    return any(
        isinstance(m, dict) and m.get("Type") == "bind" and not bind_allowed(js_str_of(m.get("Source")), allowed)
        for m in (inspect or {}).get("Mounts") or []
    )


def js_str_of(v: Any) -> str:
    """``String(v ?? '')``."""
    return "" if v is None else str(v)


def container_mode_ref(mode: Optional[str]) -> Optional[str]:
    """``container:<x>`` -> ``<x>``."""
    return mode[len("container:"):] if isinstance(mode, str) and mode.startswith("container:") else None


def _dev_key(d: dict[str, Any]) -> str:
    return f"{d['host']}\u0000{d.get('container') or d['host']}\u0000{d.get('permissions') or 'rwm'}"


def check_privileged(spec: ContainerSpec, allowed: bool, current: Optional[ContainerSpec] = None) -> None:
    """The ``allowPrivileged`` rule: the fields that give the container power over the host.  An edit keeps a value the
    container already has; only what it adds is checked."""
    if allowed:
        return
    cur = current or {}

    def refuse(field: str) -> NoReturn:
        bad(f"{field} needs the allowPrivileged setting")

    if spec.get("privileged") is True and cur.get("privileged") is not True:
        refuse("privileged")
    have_caps = [x.upper() for x in cur.get("capAdd") or []]
    if any(c.upper() not in have_caps for c in spec.get("capAdd") or []):
        refuse("capAdd")
    have_devices = [_dev_key(x) for x in cur.get("devices") or []]
    if any(_dev_key(d) not in have_devices for d in spec.get("devices") or []):
        refuse("devices")
    have_opts = cur.get("securityOpt") or []
    if any(o not in have_opts for o in spec.get("securityOpt") or []):
        refuse("securityOpt")
    # a log driver other than the built-in local ones sends the container's output to a plugin or a remote endpoint
    if spec.get("logDriver") and spec["logDriver"] not in LOG_DRIVERS and spec["logDriver"] != cur.get("logDriver"):
        bad(f"logDriver {spec['logDriver']} needs the allowPrivileged setting")
    for field in ("networkMode", "pidMode", "ipcMode", "usernsMode", "cgroupnsMode"):
        if field == "networkMode":
            if host_network_named(spec) and not host_network_named(cur):
                refuse(field)
        elif spec.get(field) == "host" and cur.get(field) != "host":
            refuse(field)


# ------------------------------------------------------------------------------------------------------------------
# The mapping to the Engine API
# ------------------------------------------------------------------------------------------------------------------

#: The keys of the engine's ``Config`` and ``HostConfig`` a spec expresses (a recreate replaces them, the rest is kept).
CONFIG_KEYS = ["Image", "Cmd", "Entrypoint", "WorkingDir", "User", "Hostname", "Domainname", "Env", "Labels", "Tty", "OpenStdin", "AttachStdin", "ExposedPorts", "Healthcheck", "StopSignal", "StopTimeout"]
HOST_CONFIG_KEYS = [
    "PortBindings", "PublishAllPorts", "Mounts", "Binds", "Tmpfs", "NetworkMode", "Dns", "DnsSearch", "DnsOptions", "ExtraHosts", "RestartPolicy", "Memory", "MemoryReservation", "MemorySwap", "NanoCpus", "CpuShares", "CpusetCpus",
    "PidsLimit", "ShmSize", "Ulimits", "Init", "ReadonlyRootfs", "AutoRemove", "LogConfig", "Sysctls", "CapAdd", "CapDrop", "Privileged", "Devices", "SecurityOpt", "PidMode", "IpcMode", "UsernsMode", "CgroupnsMode",
]


def _ns(seconds: float) -> int:
    """Seconds (fractions allowed) as nanoseconds, rounded down (the product is trimmed first: 0.29 * 1e9 is 289999999.99999994)."""
    return math.floor(float(f"{seconds * 1e9:.3f}"))


def network_plan(spec: ContainerSpec) -> dict[str, Any]:
    """The network a container is created on and the ones connected after: the mode when it names a network, else the first."""
    networks = spec.get("networks") or []
    if not networks:
        return {"mode": spec.get("networkMode"), "first": None, "extra": []}
    mode = spec.get("networkMode")
    named = next((n for n in networks if n["name"] == mode), None) if mode and mode not in NETWORK_BUILTIN_MODES else None
    first = named or networks[0]
    return {"mode": first["name"], "first": first, "extra": [n for n in networks if n is not first]}


def _endpoint(n: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if n.get("aliases"):
        out["Aliases"] = n["aliases"]
    if n.get("ipv4Address") or n.get("ipv6Address"):
        ipam: dict[str, Any] = {}
        if n.get("ipv4Address"):
            ipam["IPv4Address"] = n["ipv4Address"]
        if n.get("ipv6Address"):
            ipam["IPv6Address"] = n["ipv6Address"]
        out["IPAMConfig"] = ipam
    return out


def connect_body(container_id: str, n: dict[str, Any]) -> dict[str, Any]:
    """The body of the connect call of an extra network."""
    return {"Container": container_id, "EndpointConfig": _endpoint(n)}


def _is_unset(key: str, value: Any) -> bool:
    if value is False or value == "" and isinstance(value, str):
        return True
    if _is_number(value) and (value == 0 or (key == "pidsLimit" and value == -1)):
        return True
    if isinstance(value, list) and not value:
        return True
    return isinstance(value, dict) and not value


def _without_defaults(spec: ContainerSpec) -> ContainerSpec:
    """``0``, ``""``, ``false``, ``[]`` and ``{}`` mean what leaving the field out means (a pids limit of 0 or -1, a swap of 0
    too): they are dropped."""
    return {k: v for k, v in spec.items() if not _is_unset(k, v) or k == "image"}


def map_spec(given: ContainerSpec) -> dict[str, Any]:
    """A spec as the engine's create call takes it (section 13, "Engine mapping"): only the fields the spec sets are sent.
    Returns ``name``, ``platform``, ``config``, ``hostConfig``, ``networking`` and ``extraNetworks``."""
    spec = _without_defaults(given)
    config: dict[str, Any] = {"Image": normalize_image_ref(spec["image"])["ref"]}

    def put(target: dict[str, Any], key: str, value: Any) -> None:
        if value is not None:
            target[key] = value

    put(config, "Cmd", spec.get("command"))
    put(config, "Entrypoint", spec.get("entrypoint"))
    put(config, "WorkingDir", spec.get("workdir"))
    put(config, "User", spec.get("user"))
    put(config, "Hostname", spec.get("hostname"))
    put(config, "Domainname", spec.get("domainname"))
    put(config, "Env", spec.get("env"))
    put(config, "Labels", spec.get("labels"))
    put(config, "Tty", spec.get("tty"))
    put(config, "OpenStdin", spec.get("openStdin"))
    config["AttachStdin"] = False
    ports = spec.get("ports")
    if ports:
        config["ExposedPorts"] = {f"{p['private']}/{p.get('type') or 'tcp'}": {} for p in ports}
    h = spec.get("healthcheck")
    if h:
        hc: dict[str, Any] = {"Test": h["test"]}
        if "intervalSeconds" in h:
            hc["Interval"] = _ns(h["intervalSeconds"])
        if "timeoutSeconds" in h:
            hc["Timeout"] = _ns(h["timeoutSeconds"])
        if "startPeriodSeconds" in h:
            hc["StartPeriod"] = _ns(h["startPeriodSeconds"])
        if "retries" in h:
            hc["Retries"] = h["retries"]
        config["Healthcheck"] = hc
    put(config, "StopSignal", spec.get("stopSignal"))
    put(config, "StopTimeout", spec.get("stopTimeoutSeconds"))

    host: dict[str, Any] = {}
    if ports:
        bindings: dict[str, list[dict[str, str]]] = {}
        for p in ports:
            bindings.setdefault(f"{p['private']}/{p.get('type') or 'tcp'}", []).append({"HostIp": p.get("ip") or "", "HostPort": str(p["public"]) if p.get("public") else ""})
        host["PortBindings"] = bindings
    put(host, "PublishAllPorts", spec.get("publishAll"))
    mounts = spec.get("mounts")
    if mounts:
        mapped_mounts = []
        for m in mounts:
            item: dict[str, Any] = {"Type": m["type"]}
            if m["type"] == "bind":
                item["Source"] = normalize_host_path(m["source"]) or m["source"]
            elif m.get("source"):
                item["Source"] = m["source"]
            item["Target"] = m["destination"]
            if "readOnly" in m:
                item["ReadOnly"] = m["readOnly"]
            if m["type"] == "tmpfs" and "tmpfsSizeBytes" in m:
                item["TmpfsOptions"] = {"SizeBytes": m["tmpfsSizeBytes"]}
            mapped_mounts.append(item)
        host["Mounts"] = mapped_mounts
    plan = network_plan(spec)
    put(host, "NetworkMode", plan["mode"])
    put(host, "Dns", spec.get("dns"))
    put(host, "DnsSearch", spec.get("dnsSearch"))
    put(host, "DnsOptions", spec.get("dnsOptions"))
    put(host, "ExtraHosts", spec.get("extraHosts"))
    policy = spec.get("restartPolicy")
    if policy:
        host["RestartPolicy"] = {"Name": policy, **({"MaximumRetryCount": spec.get("maxRetries") or 0} if policy == "on-failure" else {})}
    put(host, "Memory", spec.get("memoryBytes"))
    put(host, "MemoryReservation", spec.get("memoryReservationBytes"))
    put(host, "MemorySwap", spec.get("memorySwapBytes"))
    if spec.get("cpus") is not None:
        host["NanoCpus"] = js_round(spec["cpus"] * 1e9)
    put(host, "CpuShares", spec.get("cpuShares"))
    put(host, "CpusetCpus", spec.get("cpusetCpus"))
    put(host, "PidsLimit", spec.get("pidsLimit"))
    put(host, "ShmSize", spec.get("shmSizeBytes"))
    if spec.get("ulimits") is not None:
        host["Ulimits"] = [{"Name": u["name"], "Soft": u["soft"], "Hard": u["hard"]} for u in spec["ulimits"]]
    put(host, "Init", spec.get("init"))
    put(host, "ReadonlyRootfs", spec.get("readOnlyRootfs"))
    put(host, "AutoRemove", spec.get("autoRemove"))
    if spec.get("logDriver") or spec.get("logOptions"):
        host["LogConfig"] = {"Type": spec.get("logDriver") or "json-file", "Config": spec.get("logOptions") or {}}
    put(host, "Sysctls", spec.get("sysctls"))
    put(host, "CapAdd", spec.get("capAdd"))
    put(host, "CapDrop", spec.get("capDrop"))
    put(host, "Privileged", spec.get("privileged"))
    if spec.get("devices") is not None:
        host["Devices"] = [{"PathOnHost": d["host"], "PathInContainer": d.get("container") or d["host"], "CgroupPermissions": d.get("permissions") or "rwm"} for d in spec["devices"]]
    put(host, "SecurityOpt", spec.get("securityOpt"))
    put(host, "PidMode", spec.get("pidMode"))
    put(host, "IpcMode", spec.get("ipcMode"))
    put(host, "UsernsMode", spec.get("usernsMode"))
    put(host, "CgroupnsMode", spec.get("cgroupnsMode"))

    mapped: dict[str, Any] = {"name": spec.get("name") or None, "platform": spec.get("platform") or None, "config": config, "hostConfig": host, "networking": None, "extraNetworks": plan["extra"]}
    if plan["first"]:
        mapped["networking"] = {"EndpointsConfig": {plan["first"]["name"]: _endpoint(plan["first"])}}
    return mapped


def _drop(source: Optional[dict[str, Any]], keys: list[str]) -> dict[str, Any]:
    return {k: v for k, v in (source or {}).items() if k not in keys}


def recreate_body(inspect: Any, mapped: dict[str, Any]) -> dict[str, Any]:
    """The create body of a recreate: the container's own configuration with the fields the spec expresses replaced."""
    body: dict[str, Any] = {**_drop((inspect or {}).get("Config"), CONFIG_KEYS), **mapped["config"]}
    # the compose labels of the old container stay (they are reserved in the spec, so the spec never carries them): a stack still knows its container; not the config hash
    kept = {k: v for k, v in (((inspect or {}).get("Config") or {}).get("Labels") or {}).items() if k.startswith(COMPOSE_LABEL_PREFIX) and k != COMPOSE_CONFIG_HASH}
    if kept:
        body["Labels"] = {**(mapped["config"].get("Labels") or {}), **kept}
    body["HostConfig"] = {**_drop((inspect or {}).get("HostConfig"), HOST_CONFIG_KEYS), **mapped["hostConfig"]}
    if mapped["networking"]:
        body["NetworkingConfig"] = mapped["networking"]
    return body


def create_body(mapped: dict[str, Any]) -> dict[str, Any]:
    """The create body of a new container."""
    body: dict[str, Any] = {**mapped["config"], "HostConfig": mapped["hostConfig"]}
    if mapped["networking"]:
        body["NetworkingConfig"] = mapped["networking"]
    return body


# ------------------------------------------------------------------------------------------------------------------
# The spec of an existing container
# ------------------------------------------------------------------------------------------------------------------


def _same_json(a: Any, b: Any) -> bool:
    return json.dumps(a, separators=(",", ":")) == json.dumps(b, separators=(",", ":"))


def _non_empty(a: Any) -> Optional[list[Any]]:
    return a if isinstance(a, list) and a else None


def _num(v: Any) -> float | int:
    """``Number(v)`` of the engine's JSON values (a missing or null value is 0 here: every use compares with ``> 0``)."""
    if v is None or isinstance(v, bool):
        return int(bool(v)) if v is not None else 0
    if isinstance(v, (int, float)):
        return v
    try:
        return float(str(v).strip() or 0)
    except ValueError:
        return float("nan")


def _size_of(option: Optional[str]) -> Optional[int]:
    m = re.search(r"(?:^|,)size=(\d+)([kmg]?)b?(?:,|$)", option or "", re.IGNORECASE)
    if not m:
        return None
    return int(m.group(1)) * {"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}[m.group(2).lower()]


def _by_name(a: str, b: str) -> int:
    return -1 if a < b else 1 if a > b else 0


def spec_from_inspect(inspect: Any, image_config: Any = None) -> ContainerSpec:
    """The configuration of a container (``GET /containers/{id}/json``) as a spec: only the fields that differ from the image's
    defaults (``image_config``, from ``GET /images/{id}/json``) or the engine's defaults, the way a person would have written it.
    Env values are the container's own (use :func:`mask_spec` for what is shown)."""
    ins = inspect or {}
    c = ins.get("Config") or {}
    h = ins.get("HostConfig") or {}
    img = image_config or {}
    spec: dict[str, Any] = {}
    raw_name = str(ins.get("Name") or "")
    name = raw_name[1:] if raw_name.startswith("/") else raw_name
    if name:
        spec["name"] = name
    spec["image"] = str(c.get("Image") if c.get("Image") is not None else "")

    def arr(a: Any) -> list[str]:
        return a if isinstance(a, list) else []

    if not _same_json(arr(c.get("Cmd")), arr(img.get("Cmd"))):
        spec["command"] = arr(c.get("Cmd"))
    entry = arr(c.get("Entrypoint"))
    if not _same_json(entry, arr(img.get("Entrypoint"))):
        spec["entrypoint"] = entry if entry else [""]
    if c.get("WorkingDir") and c["WorkingDir"] != (img.get("WorkingDir") if img.get("WorkingDir") is not None else ""):
        spec["workdir"] = c["WorkingDir"]
    if c.get("User") and c["User"] != (img.get("User") if img.get("User") is not None else ""):
        spec["user"] = c["User"]
    container_id = str(ins.get("Id") or "")
    # the engine refuses a host name together with the host's or another container's network
    own_mode = str(h.get("NetworkMode") if h.get("NetworkMode") is not None else "")
    shared_net = is_special_mode(own_mode) and own_mode != "none"
    if c.get("Hostname") and c["Hostname"] != container_id[:12] and not shared_net:
        spec["hostname"] = c["Hostname"]
    if c.get("Domainname") and not shared_net:
        spec["domainname"] = c["Domainname"]
    image_env = set(arr(img.get("Env")))
    env = [e for e in arr(c.get("Env")) if e not in image_env]
    if env:
        spec["env"] = env
    image_labels = img.get("Labels") or {}
    labels = sorted(
        ((k, v) for k, v in (c.get("Labels") or {}).items() if not k.startswith(COMPOSE_LABEL_PREFIX) and image_labels.get(k) != v),
        key=cmp_to_key(lambda a, b: _by_name(a[0], b[0])),
    )
    if labels:
        spec["labels"] = dict(labels)
    if c.get("Tty") is True:
        spec["tty"] = True
    if c.get("OpenStdin") is True:
        spec["openStdin"] = True

    ports: list[dict[str, Any]] = []
    for key, bindings in (h.get("PortBindings") or {}).items():
        parts = key.split("/")
        port = parts[0]
        ptype = parts[1] if len(parts) > 1 and parts[1] != "" else "tcp"
        for b in bindings if bindings is not None else [{}]:
            public_port = _num(b.get("HostPort") if b.get("HostPort") is not None else 0)
            item: dict[str, Any] = {"private": clean(_num(port))}
            if public_port > 0:
                item["public"] = clean(public_port)
            if b.get("HostIp") and b["HostIp"] != "0.0.0.0":
                item["ip"] = b["HostIp"]
            if ptype != "tcp":
                item["type"] = ptype
            ports.append(item)
    if ports:
        spec["ports"] = sorted(ports, key=lambda p: (p["private"], p.get("public") or 0, p.get("ip") or ""))
    if h.get("PublishAllPorts") is True:
        spec["publishAll"] = True

    tmpfs_sizes: dict[str, Optional[int]] = {}
    for m in h.get("Mounts") or []:
        if m.get("Type") == "tmpfs":
            tmpfs_sizes[str(m.get("Target"))] = (m.get("TmpfsOptions") or {}).get("SizeBytes")
    for dest, options in (h.get("Tmpfs") or {}).items():
        if dest not in tmpfs_sizes:
            tmpfs_sizes[dest] = _size_of(options)
    mounts: list[dict[str, Any]] = []
    for m in ins.get("Mounts") or []:
        mtype = m["Type"] if m.get("Type") in ("bind", "tmpfs") else "volume"
        size = tmpfs_sizes.get(str(m.get("Destination")))
        item = {"type": mtype}
        if mtype == "volume" and m.get("Name"):
            item["source"] = str(m["Name"])
        elif mtype == "bind":
            item["source"] = str(m.get("Source") if m.get("Source") is not None else "")
        item["destination"] = str(m.get("Destination"))
        if m.get("RW") is False:
            item["readOnly"] = True
        if mtype == "tmpfs" and size:
            item["tmpfsSizeBytes"] = size
        mounts.append(item)
    if mounts:
        spec["mounts"] = sorted(mounts, key=cmp_to_key(lambda a, b: _by_name(a["destination"], b["destination"])))

    mode = str(h.get("NetworkMode") if h.get("NetworkMode") is not None else "")
    attached = list(((ins.get("NetworkSettings") or {}).get("Networks") or {}).items())
    if mode and mode != "default" and mode != "bridge":
        spec["networkMode"] = mode
    if not is_special_mode(mode):
        short = container_id[:12]
        nets: list[dict[str, Any]] = []
        for n, e in attached:
            net: dict[str, Any] = {"name": n}
            aliases = [a for a in (e.get("Aliases") or []) if a != short]
            if aliases:
                net["aliases"] = aliases
            ipam = e.get("IPAMConfig") or {}
            if ipam.get("IPv4Address"):
                net["ipv4Address"] = str(ipam["IPv4Address"])
            if ipam.get("IPv6Address"):
                net["ipv6Address"] = str(ipam["IPv6Address"])
            nets.append(net)
        first = mode if mode and mode != "default" else "bridge"
        nets.sort(key=cmp_to_key(lambda a, b: -1 if a["name"] == first else 1 if b["name"] == first else _by_name(a["name"], b["name"])))
        plain = len(nets) == 1 and nets[0]["name"] == first and "aliases" not in nets[0] and "ipv4Address" not in nets[0] and "ipv6Address" not in nets[0]
        if nets and not plain:
            spec["networks"] = nets
    for key, value in (("dns", h.get("Dns")), ("dnsSearch", h.get("DnsSearch")), ("dnsOptions", h.get("DnsOptions")), ("extraHosts", h.get("ExtraHosts"))):
        if _non_empty(value):
            spec[key] = value

    policy = h.get("RestartPolicy") or {}
    if policy.get("Name") and policy["Name"] != "no":
        spec["restartPolicy"] = policy["Name"]
        if policy["Name"] == "on-failure" and _num(policy.get("MaximumRetryCount")) > 0:
            spec["maxRetries"] = clean(_num(policy["MaximumRetryCount"]))
    if _num(h.get("Memory")) > 0:
        spec["memoryBytes"] = clean(_num(h["Memory"]))
    if _num(h.get("MemoryReservation")) > 0:
        spec["memoryReservationBytes"] = clean(_num(h["MemoryReservation"]))
    # an unset swap limit is reported as twice the memory (or 0): not something a person wrote
    swap = h.get("MemorySwap")
    if swap is not None and _num(swap) != 0 and _num(swap) != _num(h.get("Memory")) * 2:
        spec["memorySwapBytes"] = clean(_num(swap))
    if _num(h.get("NanoCpus")) > 0:
        spec["cpus"] = clean(_num(h["NanoCpus"]) / 1e9)
    if _num(h.get("CpuShares")) > 0:
        spec["cpuShares"] = clean(_num(h["CpuShares"]))
    if h.get("CpusetCpus"):
        spec["cpusetCpus"] = str(h["CpusetCpus"])
    if _num(h.get("PidsLimit")) > 0:
        spec["pidsLimit"] = clean(_num(h["PidsLimit"]))
    if _num(h.get("ShmSize")) > 0 and _num(h["ShmSize"]) != DEFAULT_SHM:
        spec["shmSizeBytes"] = clean(_num(h["ShmSize"]))
    if _non_empty(h.get("Ulimits")):
        spec["ulimits"] = [{"name": str(u.get("Name")), "soft": clean(_num(u.get("Soft"))), "hard": clean(_num(u.get("Hard")))} for u in h["Ulimits"]]

    hc = c.get("Healthcheck")
    if hc is not None and not _same_json(hc, img.get("Healthcheck")):
        def sec(v: Any) -> Optional[float | int]:
            return clean(_num(v) / 1e9) if _num(v) > 0 else None

        health: dict[str, Any] = {"test": arr(hc.get("Test"))}
        if sec(hc.get("Interval")) is not None:
            health["intervalSeconds"] = sec(hc.get("Interval"))
        if sec(hc.get("Timeout")) is not None:
            health["timeoutSeconds"] = sec(hc.get("Timeout"))
        if sec(hc.get("StartPeriod")) is not None:
            health["startPeriodSeconds"] = sec(hc.get("StartPeriod"))
        if _num(hc.get("Retries")) > 0:
            health["retries"] = clean(_num(hc["Retries"]))
        spec["healthcheck"] = health
    if c.get("StopSignal") and c["StopSignal"] != (img.get("StopSignal") if img.get("StopSignal") is not None else ""):
        spec["stopSignal"] = c["StopSignal"]
    if c.get("StopTimeout") is not None:
        spec["stopTimeoutSeconds"] = clean(_num(c["StopTimeout"]))
    if h.get("Init") is True:
        spec["init"] = True
    if h.get("ReadonlyRootfs") is True:
        spec["readOnlyRootfs"] = True
    if h.get("AutoRemove") is True:
        spec["autoRemove"] = True
    log = h.get("LogConfig")
    if log and log.get("Type") and (log["Type"] != "json-file" or len(log.get("Config") or {})):
        spec["logDriver"] = str(log["Type"])
        if len(log.get("Config") or {}):
            spec["logOptions"] = {k: _js_text(v) for k, v in log["Config"].items()}
    if h.get("Sysctls") and len(h["Sysctls"]):
        spec["sysctls"] = h["Sysctls"]
    if _non_empty(h.get("CapAdd")):
        spec["capAdd"] = h["CapAdd"]
    if _non_empty(h.get("CapDrop")):
        spec["capDrop"] = h["CapDrop"]
    if h.get("Privileged") is True:
        spec["privileged"] = True
    if _non_empty(h.get("Devices")):
        devices = []
        for d in h["Devices"]:
            item = {"host": str(d.get("PathOnHost"))}
            if d.get("PathInContainer") and d["PathInContainer"] != d.get("PathOnHost"):
                item["container"] = str(d["PathInContainer"])
            if d.get("CgroupPermissions") and d["CgroupPermissions"] != "rwm":
                item["permissions"] = str(d["CgroupPermissions"])
            devices.append(item)
        spec["devices"] = devices
    if _non_empty(h.get("SecurityOpt")):
        spec["securityOpt"] = h["SecurityOpt"]
    if h.get("PidMode"):
        spec["pidMode"] = str(h["PidMode"])
    if h.get("IpcMode") and str(h["IpcMode"]) not in ("private", "shareable"):
        spec["ipcMode"] = str(h["IpcMode"])
    if h.get("UsernsMode"):
        spec["usernsMode"] = str(h["UsernsMode"])
    if h.get("CgroupnsMode") and h["CgroupnsMode"] != "private":
        spec["cgroupnsMode"] = str(h["CgroupnsMode"])
    return order_spec(spec)


def _js_text(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def order_spec(spec: dict[str, Any]) -> ContainerSpec:
    """The spec with its fields in the order of the contract."""
    return {key: spec[key] for key in SPEC_FIELD_NAMES if key in spec and spec[key] is not None}


def mask_spec(spec: ContainerSpec) -> ContainerSpec:
    """The spec as shown: secret-like env values replaced by the mask."""
    return {**spec, "env": [mask_env(e) for e in spec["env"]]} if spec.get("env") is not None else spec


def resolve_masked(spec: ContainerSpec, current_env: list[str]) -> ContainerSpec:
    """``NAME=••••••`` sent back keeps the container's value; a name the container does not have is 400.  Returns the spec with
    the real values."""
    if spec.get("env") is None:
        return spec
    env: list[str] = []
    for entry in spec["env"]:
        eq = entry.find("=")
        if eq < 1 or entry[eq + 1:] != MASK:
            env.append(entry)
            continue
        name = entry[:eq]
        own = next((e for e in current_env if e.startswith(f"{name}=")), None)
        env.append(own if own is not None else bad(f"env {name} has no value to keep"))
    return {**spec, "env": env}


# ------------------------------------------------------------------------------------------------------------------
# Comparing specs
# ------------------------------------------------------------------------------------------------------------------


def _stable(value: Any) -> Optional[str]:
    if value is None:
        return None
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _empty(v: Any) -> bool:
    return v is None or v is False or (isinstance(v, list) and not v) or (isinstance(v, dict) and not v)


def canonical_spec(spec: ContainerSpec) -> dict[str, Any]:
    """The spec in a form where two ways of writing the same configuration are equal (defaults dropped, set-like lists sorted)."""
    s: dict[str, Any] = dict(spec)
    s["image"] = normalize_image_ref(spec["image"])["ref"]
    s.pop("platform", None)
    if s.get("networkMode") in ("bridge", "default"):
        del s["networkMode"]
    if s.get("restartPolicy") == "no":
        del s["restartPolicy"]
    if "maxRetries" in s and s["maxRetries"] == 0:
        del s["maxRetries"]
    for key in ("memoryBytes", "memoryReservationBytes", "memorySwapBytes", "cpus", "cpuShares", "pidsLimit", "shmSizeBytes"):
        value = s.get(key)
        if not value or (key == "pidsLimit" and value < 0):
            s.pop(key, None)
    if s.get("shmSizeBytes") == DEFAULT_SHM:
        del s["shmSizeBytes"]
    if s.get("cpusetCpus") == "":
        del s["cpusetCpus"]
    if spec.get("env") is not None:
        s["env"] = sorted(spec["env"])
    for key in ("capAdd", "capDrop", "dns", "dnsSearch", "dnsOptions", "extraHosts", "securityOpt"):
        if isinstance(s.get(key), list):
            s[key] = sorted(s[key])
    if spec.get("capAdd") is not None:
        s["capAdd"] = sorted(c.upper() for c in spec["capAdd"])
    if spec.get("capDrop") is not None:
        s["capDrop"] = sorted(c.upper() for c in spec["capDrop"])
    if spec.get("ports") is not None:
        ports = []
        for p in spec["ports"]:
            item: dict[str, Any] = {"private": p["private"]}
            if p.get("public"):
                item["public"] = p["public"]
            if p.get("ip") and p["ip"] != "0.0.0.0":
                item["ip"] = p["ip"]
            if p.get("type") and p["type"] != "tcp":
                item["type"] = p["type"]
            ports.append(item)
        s["ports"] = sorted(ports, key=lambda p: _stable(p) or "")
    if spec.get("mounts") is not None:
        mounts = []
        for m in spec["mounts"]:
            item = {"type": m["type"]}
            if m.get("source"):
                item["source"] = (normalize_host_path(m["source"]) or m["source"]) if m["type"] == "bind" else m["source"]
            item["destination"] = m["destination"]
            if m.get("readOnly"):
                item["readOnly"] = True
            if m.get("tmpfsSizeBytes"):
                item["tmpfsSizeBytes"] = m["tmpfsSizeBytes"]
            mounts.append(item)
        s["mounts"] = sorted(mounts, key=cmp_to_key(lambda a, b: -1 if a["destination"] < b["destination"] else 1))
    if spec.get("networks"):
        plan = network_plan(spec)
        first_name = plan["first"]["name"] if plan["first"] else None
        nets = []
        for n in spec["networks"]:
            item = {"name": n["name"]}
            if n.get("aliases"):
                item["aliases"] = sorted(n["aliases"])
            if n.get("ipv4Address"):
                item["ipv4Address"] = n["ipv4Address"]
            if n.get("ipv6Address"):
                item["ipv6Address"] = n["ipv6Address"]
            nets.append(item)
        nets.sort(key=cmp_to_key(lambda a, b: -1 if a["name"] == first_name else 1 if b["name"] == first_name else -1 if a["name"] < b["name"] else 1))
        # one plain network is what the network mode says; the first network is the mode
        plain = len(nets) == 1 and len(nets[0]) == 1
        if plan["mode"] == "bridge":
            s.pop("networkMode", None)
        else:
            s["networkMode"] = plan["mode"]
        if plain:
            s.pop("networks", None)
        else:
            s["networks"] = nets
    if spec.get("ulimits") is not None:
        s["ulimits"] = sorted(spec["ulimits"], key=cmp_to_key(lambda a, b: -1 if a["name"] < b["name"] else 1))
    if spec.get("devices") is not None:
        devices = [{"host": d["host"], "container": d.get("container") or d["host"], "permissions": d.get("permissions") or "rwm"} for d in spec["devices"]]
        s["devices"] = sorted(devices, key=cmp_to_key(lambda a, b: -1 if a["host"] < b["host"] else 1))
    if spec.get("logDriver") == "json-file" and not len(spec.get("logOptions") or {}):
        s.pop("logDriver", None)
        s.pop("logOptions", None)
    out: dict[str, Any] = {}
    for key, value in s.items():
        if not _empty(value) and not (key == "cpus" and value == 0):
            out[key] = value
    return out


def changed_fields(next_: ContainerSpec, current: ContainerSpec) -> list[str]:
    """The names of the fields whose value differs between two specs."""
    a = canonical_spec(next_)
    b = canonical_spec(current)
    return sorted(k for k in {*a, *b} if _stable(a.get(k)) != _stable(b.get(k)))


def removes_limit(next_: ContainerSpec, current: ContainerSpec) -> bool:
    """Whether an edit that changes only the in-place fields cannot be applied in place: removing a limit cannot (the
    engine's update reads 0 and '' as "unchanged"; only a pids limit has -1 and a restart policy a name for "none")."""
    return any(current.get(key) and not next_.get(key) for key in ("memoryBytes", "memoryReservationBytes", "memorySwapBytes", "cpus", "cpuShares", "cpusetCpus"))


def update_body(next_: ContainerSpec, current: ContainerSpec) -> dict[str, Any]:
    """The body of the engine's update call for the in-place fields that differ."""
    changed = set(changed_fields(next_, current))
    body: dict[str, Any] = {}
    if "restartPolicy" in changed or "maxRetries" in changed:
        policy = next_.get("restartPolicy") or "no"
        body["RestartPolicy"] = {"Name": policy, "MaximumRetryCount": (next_.get("maxRetries") or 0) if policy == "on-failure" else 0}
    if "memoryBytes" in changed:
        body["Memory"] = next_.get("memoryBytes") or 0
    if "memoryReservationBytes" in changed:
        body["MemoryReservation"] = next_.get("memoryReservationBytes") or 0
    if "memorySwapBytes" in changed:
        body["MemorySwap"] = next_.get("memorySwapBytes") or 0
    if "cpus" in changed:
        body["NanoCpus"] = js_round((next_.get("cpus") or 0) * 1e9)
    if "cpuShares" in changed:
        body["CpuShares"] = next_.get("cpuShares") or 0
    if "cpusetCpus" in changed:
        body["CpusetCpus"] = next_.get("cpusetCpus") or ""
    if "pidsLimit" in changed:
        pids = next_.get("pidsLimit")
        body["PidsLimit"] = pids if pids and pids > 0 else -1
    return body
