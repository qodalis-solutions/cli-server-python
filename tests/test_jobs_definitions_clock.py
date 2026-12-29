"""A job definition's timestamp comes from one clock read."""

from datetime import datetime, timezone

from qodalis_server_jobs.definitions.service import JobDefinitionsService


def test_a_timestamp_is_built_from_one_clock_read() -> None:
    reads = iter([datetime(2026, 12, 25, 10, 0, 0, 999_000, tzinfo=timezone.utc), datetime(2026, 12, 25, 10, 0, 1, 0, tzinfo=timezone.utc)])
    service = object.__new__(JobDefinitionsService)
    service.clock = lambda: next(reads)
    assert service._now() == "2026-12-25T10:00:00.999Z"
