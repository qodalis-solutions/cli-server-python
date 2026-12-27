"""Timing helper of the data explorer policy tests (one approach in the Node, Python and .NET ports).

The policy checks must be linear in the length of the text.  An absolute bound fails on a loaded machine though the code is
linear, so the tests compare the time at ``n`` with the time at ``4 n``: a linear check takes about 4 times as long, a quadratic
one about 16 times, and a busy machine stretches both.  Each time is the MINIMUM of several runs (a load spike only ever makes a
run slower), a size whose time is below a floor is grown until it can be measured, and a failing comparison is measured once
more before it fails.  One generous absolute bound guards a hang.  The cyclic collector is paused while a run is timed (its cost
grows with the number of live objects, which makes an allocation-heavy scan look worse than linear at a larger size).
"""

from __future__ import annotations

import gc
import time
from typing import Any, Callable

#: A hang guard, not a speed bound (seconds).
HANG_GUARD = 10.0
#: The most the time at 4 n may be over the time at n (linear: about 4, quadratic: about 16).
RATIO_LIMIT = 9.0
#: A time below this is noise: the size is grown until the small run takes at least this long (seconds).
FLOOR = 0.002
SMALL_RUNS = 5
LARGE_RUNS = 3
EXTRA_RUNS = 2


def time_of(call: Callable[[], Any]) -> float:
    start = time.perf_counter()
    call()
    return time.perf_counter() - start


def fastest(call: Callable[[], Any], minimum: int) -> float:
    """The fastest of at least ``minimum`` runs; more runs while two successive minima differ by over 10%."""
    best = float("inf")
    gc.collect()
    gc.disable()
    try:
        for run in range(1, minimum + EXTRA_RUNS + 1):
            previous = best
            best = min(best, time_of(call))
            if run >= minimum and best >= previous * 0.9:
                break
    finally:
        gc.enable()
    return best


def measure(build: Callable[[int], Callable[[], Any]], max_n: int = 100_000, start_n: int = 1_000, extra_runs: int = 0) -> tuple[int, float, float, bool]:
    """``(n, small, large, below_floor)`` for the call ``build(n)`` at ``n`` and ``4 n`` characters, ``4 n`` at most ``max_n``."""
    cap = max_n // 4
    n = min(start_n, cap)
    build(n)()  # warm up
    while n * 2 <= cap and time_of(build(n)) < FLOOR:
        n *= 2
    small_call = build(n)
    small = fastest(small_call, SMALL_RUNS + extra_runs)
    large = fastest(build(n * 4), LARGE_RUNS + extra_runs)
    return n, small, large, small < FLOOR


def check_linear(label: str, build: Callable[[int], Callable[[], Any]], max_n: int = 100_000, start_n: int = 1_000) -> str | None:
    """``None`` when the call is linear, else why not (a failing comparison is measured once more first)."""
    message: str | None = None
    for attempt in range(2):
        # The second measurement takes many more runs of each size: a spike that covered every run of the first is unlikely to cover these
        n, small, large, below = measure(build, max_n, start_n, attempt * 8)
        if large >= HANG_GUARD:
            message = f"{label}: {large:.2f} s at {n * 4} characters (hang guard {HANG_GUARD:.0f} s)"
        elif not below and large > RATIO_LIMIT * small:
            message = f"{label}: not linear: {small * 1000:.1f} ms at {n} characters, {large * 1000:.1f} ms at {n * 4}"
        else:
            return None
    return message


def assert_linear(label: str, build: Callable[[int], Callable[[], Any]], max_n: int = 100_000, start_n: int = 1_000) -> None:
    message = check_linear(label, build, max_n, start_n)
    assert message is None, message
