"""Proof that the timing helper detects a real regression: a quadratic call fails it, a linear one passes."""

from __future__ import annotations

from .data_explorer_timing import check_linear, skip_timing

pytestmark = skip_timing


def test_a_quadratic_call_fails() -> None:
    def quadratic(n: int):
        def call() -> None:
            total = 0
            for i in range(n // 8):
                for j in range(n // 8):
                    total += i ^ j

        return call

    message = check_linear("quadratic", quadratic)
    assert message is not None and "not linear" in message


def test_a_linear_call_passes() -> None:
    def linear(n: int):
        def call() -> None:
            total = 0
            for i in range(n * 5):
                total += i & 1

        return call

    assert check_linear("linear", linear) is None


def test_a_call_too_fast_to_measure_passes_by_the_hang_guard_alone() -> None:
    assert check_linear("tiny", lambda n: (lambda: None)) is None
