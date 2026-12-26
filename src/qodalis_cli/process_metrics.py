"""CPU and memory of this process, measured the way ``GET /status`` reports them: ``cpu`` is a percentage of ONE core (a process that keeps two cores
busy reads 200), ``cores`` is the machine's, ``memory`` the resident size in MB."""

from __future__ import annotations

import os
import time
from typing import Callable, Optional


def cpu_cores() -> Optional[int]:
    """How many cores this process may use (``None`` when unknown): divide ``cpu`` by it for the machine's share."""
    available = getattr(os, "process_cpu_count", None)  # Python 3.13+: honours the CPU affinity
    return (available() if callable(available) else None) or os.cpu_count() or None


def memory_usage_mb() -> Optional[float]:
    """The resident memory of the process in MB, rounded to 0.01 (the admin plugin's status page reads the same figure from ``psutil``)."""
    try:
        import psutil

        return round(psutil.Process(os.getpid()).memory_info().rss / (1024 * 1024), 2)
    except Exception:  # noqa: BLE001 - psutil is the admin plugin's dependency: without it read the OS directly
        pass
    try:
        with open("/proc/self/statm", encoding="ascii") as handle:
            return round(int(handle.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / (1024 * 1024), 2)
    except Exception:  # noqa: BLE001
        pass
    try:
        import resource
        import sys

        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return round(peak / (1024 * 1024 if sys.platform == "darwin" else 1024), 2)
    except Exception:  # noqa: BLE001
        return None


class CpuMeter:
    """The process's CPU time between two reads over the wall time between them, in percent of one core (rounded to 0.01 like the status page's
    sampler).  The first read measures from when the meter was made."""

    def __init__(self, cpu_clock: Callable[[], float] = time.process_time, wall_clock: Callable[[], float] = time.monotonic) -> None:
        self._cpu_clock = cpu_clock
        self._wall_clock = wall_clock
        self._last = (self._wall_clock(), self._cpu_clock())

    def read(self) -> Optional[float]:
        wall, cpu = self._wall_clock(), self._cpu_clock()
        last_wall, last_cpu = self._last
        self._last = (wall, cpu)
        elapsed = wall - last_wall
        if elapsed <= 0:
            return None
        return round(max(cpu - last_cpu, 0.0) / elapsed * 100, 2)
