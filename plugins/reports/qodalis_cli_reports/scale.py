"""Axis scales: ``nice_scale`` is a port of the Console kit's chartUtils (``kit/src/components/charts/chartUtils.ts``), so ticks match."""

from __future__ import annotations

import math
from typing import Any, Dict, List

from .jsutil import num


def _precision12(x: float) -> float:
    """``Number(x.toPrecision(12))``"""
    return float(f"{x:.12g}")


def nice_scale(value: float, integer: bool = False) -> Dict[str, Any]:
    """A round axis maximum at or above ``value``, with its ticks (0 and 1-4 more); ``integer`` keeps whole steps (counts)."""
    if not value > 0:
        return {"max": 1, "ticks": [0, 1]}
    magnitude = 10.0 ** math.floor(math.log10(value))
    step = None
    for m in (0.2, 0.25, 0.5, 1, 2, 2.5, 5, 10):
        s = m * magnitude
        if integer and not float(s).is_integer():
            continue
        if value / s <= 4:
            step = s
            break
    if step is None:
        step = magnitude * 10
    mx = math.ceil(value / step) * step
    ticks: List[Any] = []
    tick = 0.0
    while tick <= mx + step / 2:
        ticks.append(num(_precision12(tick)))
        tick += step
    return {"max": num(float(mx)), "ticks": ticks}


def nice_range(min_: float, max_: float, integer: bool = False) -> Dict[str, Any]:
    """A scale over ``[min, max]``: from 0 for non-negative data (like :func:`nice_scale`), else steps that cover both ends."""
    if not min_ < 0:
        s = nice_scale(max_, integer)
        return {"min": 0, "max": s["max"], "ticks": s["ticks"]}
    base = nice_scale(max(abs(min_), max_ if max_ > 0 else 0), integer)
    step = base["ticks"][1] - base["ticks"][0]
    lo = _precision12(math.floor(min_ / step) * step)
    hi = _precision12(math.ceil(max_ / step) * step)
    if hi <= lo:
        hi = lo + step
    ticks: List[Any] = []
    t = float(lo)
    while t <= hi + step / 2:
        ticks.append(num(_precision12(t) + 0.0))
        t += step
    return {"min": num(float(lo)), "max": num(float(hi)), "ticks": ticks}


def spread_ticks(length: int, count: int) -> List[int]:
    """About ``count`` evenly spread tick positions over ``length`` columns, always including the last."""
    if length <= 0:
        return []
    step = max(1, math.ceil(length / count))
    ticks: List[int] = []
    i = length - 1
    while i >= 0:
        ticks.insert(0, i)
        i -= step
    return ticks
