"""The shapes the Docker plugin answers with (section 4 of the contract) and the mapping from the Engine API's JSON.

The answers are plain dicts whose keys come in the order of the contract (the transcripts compare bytes)."""

from __future__ import annotations

import math
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

MASK = "••••••"
_SECRET_NAME = re.compile(r"password|passwd|secret|token|key|credential|auth", re.IGNORECASE)
COMPOSE_PROJECT = "com.docker.compose.project"
COMPOSE_SERVICE = "com.docker.compose.service"
COMPOSE_CONFIG_FILES = "com.docker.compose.project.config_files"
COMPOSE_WORKING_DIR = "com.docker.compose.project.working_dir"
BUILTIN_NETWORKS = frozenset({"bridge", "host", "none"})

_RFC3339 = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:[.,](\d+))?)?\s*(Z|[+-]\d{2}:?\d{2})?)?$",
    re.IGNORECASE,
)


def js_str(value: Any) -> str:
    """``String(value)`` of the engine's JSON values (``undefined``/``null`` are not passed here)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def text_of(value: Any, default: str = "") -> str:
    """``String(value ?? default)``."""
    return default if value is None else js_str(value)


def number_of(value: Any, default: float | int = 0) -> float | int:
    """``Number(value ?? default)`` for JSON numbers (and numeric text); NaN becomes ``default``."""
    if value is None:
        return default
    try:
        n = float(value)
    except (TypeError, ValueError):
        return default
    if n != n:
        return default
    return int(n) if n.is_integer() else n


def parse_time(text: str) -> Optional[float]:
    """Epoch seconds of an ISO 8601 / RFC 3339 text (a date alone is midnight UTC, no offset is UTC), else ``None``."""
    m = _RFC3339.match(text.strip())
    if not m:
        return None
    year, month, day, hour, minute, second, fraction, zone = m.groups()
    try:
        base = datetime(int(year), int(month), int(day), int(hour or 0), int(minute or 0), int(second or 0), tzinfo=timezone.utc)
    except ValueError:
        return None
    seconds = base.timestamp() + (float(f"0.{fraction}") if fraction else 0.0)
    if zone and zone.upper() != "Z":
        sign = 1 if zone[0] == "+" else -1
        digits = zone[1:].replace(":", "")
        seconds -= sign * (int(digits[:2]) * 3600 + int(digits[2:]) * 60)
    return seconds


def format_seconds(value: float) -> str:
    """The time as ISO 8601 UTC in whole seconds (``2026-12-04T10:15:00Z``)."""
    moment = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=math.floor(value))
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_seconds(value: Any) -> Optional[str]:
    """ISO 8601 UTC in whole seconds from the engine's unix seconds or RFC 3339 text; ``None`` for its zero time."""
    if value is None or value == "":
        return None
    if isinstance(value, str) and value.startswith("0001-01-01"):
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds: Optional[float] = float(value)
    else:
        seconds = parse_time(str(value))
    if seconds is None or seconds <= 0:
        return None
    return format_seconds(seconds)


def short_id(value: Any) -> str:
    return re.sub(r"^sha256:", "", text_of(value))[:12]


def mask_env(entry: str) -> str:
    """``NAME=value`` with the value masked when the name looks secret."""
    index = entry.find("=")
    if index < 0:
        return f"{entry}={MASK}" if _SECRET_NAME.search(entry) else entry
    name = entry[:index]
    return f"{name}={MASK}" if _SECRET_NAME.search(name) else entry


def matches_pattern(pattern: str, name: str, labels: dict[str, str]) -> bool:
    """A pattern of ``hide`` / ``protect``: a name with ``*`` wildcards, or ``label:<key>[=<value>]``."""
    if pattern.startswith("label:"):
        spec = pattern[len("label:"):]
        eq = spec.find("=")
        key = spec if eq < 0 else spec[:eq]
        if not key or key not in labels:
            return False
        return eq < 0 or labels[key] == spec[eq + 1:]
    if not pattern:
        return False
    regex = "^" + ".*".join(re.escape(part) for part in pattern.split("*")) + "$"
    return re.match(regex, name, re.DOTALL) is not None


def container_name(raw: Any) -> str:
    """The container's name: among ``Names`` the entry with a single ``/`` (legacy links add aliases such as ``/other/alias``)."""
    names = [js_str(n) for n in raw.get("Names")] if isinstance(raw, dict) and isinstance(raw.get("Names"), list) else []
    own = next((n for n in names if re.match(r"^/[^/]+\Z", n)), None)
    if own is None:
        own = names[0] if names else (raw.get("Name") if isinstance(raw, dict) else None)
    return re.sub(r"^/", "", text_of(own))


def _health_of(status: str) -> Optional[str]:
    m = re.search(r"\((healthy|unhealthy|health: starting)\)", status)
    if not m:
        return None
    return "starting" if m.group(1) == "health: starting" else m.group(1)


def _labels_of(raw: Any) -> dict[str, str]:
    labels = (raw or {}).get("Labels") or {}
    return {k: js_str(labels[k]) for k in sorted(labels)}


def map_container(raw: dict[str, Any], is_protected: bool) -> dict[str, Any]:
    """An item of ``GET /containers/json``."""
    labels = _labels_of(raw)
    status = text_of(raw.get("Status"))
    ports: list[dict[str, Any]] = []
    for p in raw.get("Ports") or []:
        port: dict[str, Any] = {}
        if p.get("IP"):
            port["ip"] = js_str(p["IP"])
        port["private"] = number_of(p.get("PrivatePort"), 0)
        if p.get("PublicPort"):
            port["public"] = number_of(p["PublicPort"], 0)
        port["type"] = text_of(p.get("Type"), "tcp")
        ports.append(port)
    return {
        "id": js_str(raw["Id"]),
        "shortId": js_str(raw["Id"])[:12],
        "name": container_name(raw),
        "image": text_of(raw.get("Image")),
        "imageId": text_of(raw.get("ImageID")),
        "state": text_of(raw.get("State")),
        "status": status,
        "health": _health_of(status),
        "createdAt": iso_seconds(raw.get("Created")),
        "ports": ports,
        "stack": labels.get(COMPOSE_PROJECT),
        "service": labels.get(COMPOSE_SERVICE),
        "labels": labels,
        "protected": is_protected,
    }


def map_detail(base: dict[str, Any], raw: dict[str, Any]) -> dict[str, Any]:
    """The container plus the extra fields of ``GET /containers/{id}/json``."""
    state = raw.get("State") or {}
    policy = (raw.get("HostConfig") or {}).get("RestartPolicy") or {}
    policy_name = text_of(policy.get("Name") or "no")
    retries = number_of(policy.get("MaximumRetryCount"), 0)
    networks = (raw.get("NetworkSettings") or {}).get("Networks") or {}
    command = [raw.get("Path"), *(raw.get("Args") or [])]
    return {
        **base,
        "command": [js_str(x) for x in command if x is not None],
        "env": [mask_env(e) for e in ((raw.get("Config") or {}).get("Env") or [])],
        "mounts": [
            {
                "type": text_of(m.get("Type")),
                "source": text_of(m["Name"] if m.get("Type") == "volume" and m.get("Name") else m.get("Source")),
                "destination": text_of(m.get("Destination")),
                "rw": m.get("RW") is not False,
            }
            for m in raw.get("Mounts") or []
        ],
        "networks": [
            {
                "name": name,
                "ip": text_of(n.get("IPAddress")),
                "gateway": text_of(n.get("Gateway")),
                "mac": text_of(n.get("MacAddress")),
            }
            for name, n in sorted(networks.items(), key=lambda kv: kv[0])
        ],
        "restartPolicy": f"{policy_name}:{js_str(retries)}" if retries > 0 else policy_name,
        "startedAt": iso_seconds(state.get("StartedAt")),
        "finishedAt": iso_seconds(state.get("FinishedAt")),
        "exitCode": number_of(state.get("ExitCode"), 0),
        "restartCount": number_of(raw.get("RestartCount"), 0),
        "platform": text_of(raw.get("Platform")),
    }


#: A log line longer than this is cut and ends with ``…``.
MAX_LOG_LINE = 16 * 1024


def _cut(text: str) -> str:
    return f"{text[:MAX_LOG_LINE]}…" if len(text) > MAX_LOG_LINE else text


def _log_line(stream: str, line: str, timestamps: bool) -> dict[str, Any]:
    if timestamps:
        space = line.find(" ")
        if space > 0 and re.match(r"^\d{4}-\d{2}-\d{2}T", line):
            return {"stream": stream, "time": line[:space], "text": _cut(line[space + 1:])}
    return {"stream": stream, "text": _cut(line)}


def _text_of_bytes(data: bytes) -> str:
    return data.decode("utf-8", "replace")


def parse_logs(body: bytes, tty: bool, timestamps: bool) -> list[dict[str, Any]]:
    """Splits a multiplexed stdout/stderr stream (or a TTY's raw one) into log lines."""
    lines: list[dict[str, Any]] = []
    pending = {"stdout": "", "stderr": ""}

    def push(stream: str, text: str) -> None:
        parts = (pending[stream] + text).split("\n")
        pending[stream] = parts.pop()
        for part in parts:
            lines.append(_log_line(stream, part[:-1] if part.endswith("\r") else part, timestamps))

    if tty:
        push("stdout", _text_of_bytes(body))
    else:
        offset = 0
        while offset + 8 <= len(body):
            kind = body[offset]
            size = int.from_bytes(body[offset + 4:offset + 8], "big")
            push("stderr" if kind == 2 else "stdout", _text_of_bytes(body[offset + 8:offset + 8 + size]))
            offset += 8 + size
    for stream in ("stdout", "stderr"):
        if pending[stream]:
            lines.append(_log_line(stream, pending[stream], timestamps))
    return lines


def round2(value: float) -> float | int:
    """``Math.round(n * 100) / 100`` (halves up), as a whole number when it is one."""
    result = math.floor(value * 100 + 0.5) / 100
    return int(result) if result.is_integer() else result


def map_stats(container_id: str, name: str, first: dict[str, Any], second: dict[str, Any]) -> dict[str, Any]:
    """Stats from two engine samples (``stream=false``): CPU over the gap between them, memory without the page cache."""
    cpu2, cpu1 = second.get("cpu_stats") or {}, first.get("cpu_stats") or {}
    cpu_delta = number_of((cpu2.get("cpu_usage") or {}).get("total_usage")) - number_of((cpu1.get("cpu_usage") or {}).get("total_usage"))
    sys_delta = number_of(cpu2.get("system_cpu_usage")) - number_of(cpu1.get("system_cpu_usage"))
    percpu = (cpu2.get("cpu_usage") or {}).get("percpu_usage")
    cpus = number_of(cpu2.get("online_cpus") if cpu2.get("online_cpus") is not None else (len(percpu) if isinstance(percpu, list) else None), 1) or 1
    cpu_percent = round2((cpu_delta / sys_delta) * cpus * 100) if cpu_delta > 0 and sys_delta > 0 else 0
    mem = second.get("memory_stats") or {}
    mem_stats = mem.get("stats") or {}
    cache_value = mem_stats.get("inactive_file")
    if cache_value is None:
        cache_value = mem_stats.get("total_inactive_file")
    if cache_value is None:
        cache_value = mem_stats.get("cache")
    memory_bytes = max(0, number_of(mem.get("usage")) - number_of(cache_value))
    memory_limit = number_of(mem.get("limit"))
    net_rx = net_tx = 0
    for n in (second.get("networks") or {}).values():
        net_rx += number_of(n.get("rx_bytes"))
        net_tx += number_of(n.get("tx_bytes"))
    block_read = block_write = 0
    for e in (second.get("blkio_stats") or {}).get("io_service_bytes_recursive") or []:
        op = text_of(e.get("op")).lower()
        if op == "read":
            block_read += number_of(e.get("value"))
        elif op == "write":
            block_write += number_of(e.get("value"))
    return {
        "id": container_id,
        "name": name,
        "cpuPercent": cpu_percent,
        "memoryBytes": memory_bytes,
        "memoryLimitBytes": memory_limit,
        "memoryPercent": round2((memory_bytes / memory_limit) * 100) if memory_limit > 0 else 0,
        "netRxBytes": net_rx,
        "netTxBytes": net_tx,
        "blockReadBytes": block_read,
        "blockWriteBytes": block_write,
        "pids": number_of((second.get("pids_stats") or {}).get("current")),
    }


def normalize_image_ref(image: str) -> dict[str, str]:
    """``nginx`` -> ``nginx:latest``; a registry port or a digest is not a tag."""
    value = image.strip()
    at = value.find("@")
    if at > 0:
        return {"name": value[:at], "tag": value[at:], "ref": value}
    slash = value.rfind("/")
    colon = value.rfind(":")
    if colon > slash:
        return {"name": value[:colon], "tag": value[colon + 1:], "ref": value}
    return {"name": value, "tag": "latest", "ref": f"{value}:latest"}
