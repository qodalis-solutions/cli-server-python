"""Status controller — server health and runtime information."""

from __future__ import annotations

import os
import platform
import time
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse

from qodalis_cli_server_abstractions import CliAppInfo, iso_time

from ..services.status_history import StatusHistory, memory_usage_mb
from ..services.system_memory import read_system_memory

#: ``GET /status/history``: default and longest window in minutes.
DEFAULT_HISTORY_MINUTES = 60
MAX_HISTORY_MINUTES = 1440


def _cpu_cores() -> int | None:
    """How many cores this process may use (what ``cpuUsagePercent`` is a percentage of one of)."""
    available = getattr(os, "process_cpu_count", None)  # Python 3.13+: honours the CPU affinity
    return (available() if callable(available) else None) or os.cpu_count() or None


def status_snapshot(
    start_time: float,
    event_socket_manager: Any,
    enabled_features: list[str] | None = None,
    registry: Any = None,
    builder: Any = None,
    status_history: StatusHistory | None = None,
) -> dict[str, Any]:
    """The server status now (``GET /status`` and ``admin status``): process
    metrics, the machine's (or container's) memory, the latest CPU sample and
    the counts."""
    latest = status_history.samples[-1] if status_history is not None and status_history.samples else None
    started_at = datetime.fromtimestamp(start_time, tz=timezone.utc).isoformat()
    app_info = getattr(builder, "app_info", None)
    return {
        "uptimeSeconds": time.time() - start_time,
        "memoryUsageMb": memory_usage_mb(),
        **read_system_memory(),
        # Percent of ONE core (a process that keeps two cores busy reads 200); divide by ``cpuCores`` for the machine's share
        "cpuUsagePercent": latest.get("cpuPercent") if latest is not None else None,
        "cpuCores": _cpu_cores(),
        "startedAt": started_at,
        "app": (app_info or CliAppInfo()).to_dict(started_at),
        "platform": "python",
        "platformVersion": platform.python_version(),
        "os": f"{platform.system()} {platform.release()}",
        "activeWsConnections": len(event_socket_manager.get_clients()),
        "activeShellSessions": 0,
        "registeredCommands": len(registry.processors) if registry is not None else 0,
        "registeredJobs": 0,
        "enabledFeatures": _features(enabled_features, builder),
    }


def create_status_router(
    start_time: float,
    event_socket_manager: Any,
    auth_dependency: Any,
    enabled_features: list[str] | None = None,
    registry: Any = None,
    builder: Any = None,
    status_history: StatusHistory | None = None,
) -> APIRouter:
    """Create a router that exposes ``GET /status`` and ``GET /status/history``."""
    router = APIRouter()

    @router.get("/status")
    async def get_status(
        _user: dict[str, Any] = Depends(auth_dependency),
    ) -> dict[str, Any]:
        return status_snapshot(start_time, event_socket_manager, enabled_features, registry, builder, status_history)

    @router.get("/status/history")
    async def get_status_history(
        _user: dict[str, Any] = Depends(auth_dependency),
        minutes: str | None = Query(None),
    ) -> Any:
        """The status samples (every 15 s, kept 24 h) of the last ``minutes``
        (default 60, clamped to 1..1440), oldest first."""
        window = DEFAULT_HISTORY_MINUTES
        if minutes is not None and minutes.strip():
            try:
                window = int(minutes.strip())
            except ValueError:
                return JSONResponse(
                    status_code=400,
                    content={"error": f"'minutes' must be an integer, got '{minutes}'"},
                )
        window = min(max(window, 1), MAX_HISTORY_MINUTES)
        history = status_history or StatusHistory(event_socket_manager)
        return {
            "intervalSeconds": history.interval,
            "samples": history.history(window),
        }

    @router.get("/status/services")
    async def get_status_services(_user: dict[str, Any] = Depends(auth_dependency)) -> dict[str, Any]:
        """The outside services the host reports (``builder.service_health``): failing first, then by name."""
        health = getattr(builder, "service_health", None)
        return {"items": health.state() if health is not None else []}

    @router.get("/attention")
    async def get_attention(_user: dict[str, Any] = Depends(auth_dependency)) -> dict[str, Any]:
        """What needs attention (``builder.attention``): errors first, then newest first; cached for 30 seconds."""
        attention = getattr(builder, "attention", None)
        if attention is None:
            return {"items": [], "generatedAt": iso_time(time.time())}
        return await attention.get()

    return router


JOBS_DISTRIBUTION = "qodalis-cli-server-plugin-jobs"
#: The audit plugin (the admin plugin does not depend on it).
AUDIT_DISTRIBUTION = "qodalis-cli-server-plugin-audit"


def _features(enabled_features: list[str] | None, builder: Any) -> list[str]:
    """The enabled features (filesystem, jobs, audit, in that order): ``jobs``
    when the jobs plugin is mounted, ``audit`` when the audit plugin (which
    serves the audit log, ``GET /api/v1/qcli/audit``; the users plugin mounts
    it) is."""
    features = list(enabled_features or [])
    installed = {p.id for p in (getattr(builder, "installed_plugins", None) or [])}
    if "jobs" not in features and JOBS_DISTRIBUTION in installed:
        features.append("jobs")
    if "audit" not in features and AUDIT_DISTRIBUTION in installed:
        features.append("audit")
    return features
