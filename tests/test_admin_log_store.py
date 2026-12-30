"""The Console's Logs page and ``admin logs`` read their history from the log store a plugin publishes (``logs.store``): both routes answer from it with the
JSON of the .NET and Node servers, a failing store is 502, and without one the buffer answers.  Port of the Node server's ``admin-log-store.test.ts``."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from qodalis_server import create_qd_server
from qodalis_server_abstractions import LOGS_STORE_SERVICE
from qodalis_server_abstractions.logs import (
    QdLogHistogram,
    QdLogHistogramOptions,
    QdLogPage,
    QdLogQueryOptions,
    QdLogRecord,
    count_log_histogram,
)
from qodalis_server_admin import AdminBuildDeps, QdAdminBuilder
from qodalis_server_admin.controllers.logs_controller import create_logs_router
from qodalis_server_admin.services.log_ring_buffer import LogEntry, LogRingBuffer

from .command_helpers import run_command

BASE = datetime(2026, 11, 5, 20, 0, tzinfo=timezone.utc)


def record(minutes: int, level: str, message: str, **extra: Any) -> QdLogRecord:
    stamp = BASE - timedelta(minutes=minutes)
    return QdLogRecord(timestamp=stamp.strftime("%Y-%m-%dT%H:%M:%S.000Z"), level=level, message=message, source="RateBell.Api", **extra)


class FakeStore:
    """A store of a fixed list, newest first, that records the queries it gets."""

    name = "seq"
    persistent = True

    def __init__(self, entries: list[QdLogRecord], total: Optional[int] = None) -> None:
        self.entries, self.total = entries, total
        self.queries: list[QdLogQueryOptions] = []
        self.histograms: list[QdLogHistogramOptions] = []
        self.fail: Optional[Exception] = None

    async def query(self, options: QdLogQueryOptions) -> QdLogPage:
        self.queries.append(options)
        if self.fail:
            raise self.fail
        page = self.entries[options.offset:options.offset + options.limit]
        return QdLogPage(entries=page, total=self.total, has_more=len(self.entries) > options.offset + options.limit)

    async def services(self) -> list[str]:
        if self.fail:
            raise self.fail
        return ["ratebell-api", "ratebell-jobs"]


async def _auth() -> dict[str, Any]:
    return {}


def app(buffer: LogRingBuffer, store: Optional[Any] = None) -> TestClient:
    server = FastAPI()
    server.include_router(create_logs_router(buffer, _auth, lambda: store), prefix="/api")
    return TestClient(server)


class TestLogsFromAStore:
    def test_answers_the_dotnet_json_entries_with_service_and_exception_total_null_with_has_more_store_persistent_services(self) -> None:
        store = FakeStore([
            record(0, "ERROR", "It's broken", service="ratebell-api", exception="Error: boom\n    at x"),
            record(1, "INFO", "Fetched", service="ratebell-jobs"),
            record(2, "DEBUG", "tick"),
        ])

        res = app(LogRingBuffer(), store).get("/api/logs", params={"limit": 2, "offset": 0, "level": "error,warning", "search": "it", "service": "ratebell-api", "from": "2026-11-05T19:00:00Z"})

        assert res.status_code == 200
        assert res.json() == {
            "entries": [
                {"timestamp": "2026-11-05T20:00:00.000Z", "level": "ERROR", "message": "It's broken", "source": "RateBell.Api", "service": "ratebell-api", "exception": "Error: boom\n    at x"},
                {"timestamp": "2026-11-05T19:59:00.000Z", "level": "INFO", "message": "Fetched", "source": "RateBell.Api", "service": "ratebell-jobs", "exception": None},
            ],
            "total": None,
            "limit": 2,
            "offset": 0,
            "hasMore": True,
            "store": "seq",
            "persistent": True,
            "services": ["ratebell-api", "ratebell-jobs"],
        }
        query = store.queries[0]
        assert (query.levels, query.search, query.service, query.limit, query.offset) == (["ERROR", "WARN"], "it", "ratebell-api", 2, 0)
        assert query.since == datetime(2026, 11, 5, 19, 0, tzinfo=timezone.utc)

    def test_limits_to_500_100_when_not_positive_and_rejects_an_unknown_level_or_bad_time(self) -> None:
        store = FakeStore([])
        client = app(LogRingBuffer(), store)

        # A limit above 1000 or a negative offset is the route's own validation (422), as before the store existed
        assert client.get("/api/logs", params={"limit": 900}).status_code == 200
        assert client.get("/api/logs", params={"limit": 0}).status_code == 200
        assert client.get("/api/logs").status_code == 200
        assert [(q.limit, q.offset) for q in store.queries] == [(500, 0), (100, 0), (100, 0)]

        level = client.get("/api/logs", params={"level": "loud"})
        assert level.status_code == 400
        assert level.json() == {"error": "Unknown level 'loud': use DEBUG, INFO, WARN, ERROR."}
        assert client.get("/api/logs", params={"from": "yesterday"}).status_code == 400
        assert len(store.queries) == 3

    def test_answers_502_error_when_the_store_fails(self) -> None:
        store = FakeStore([])
        store.fail = ConnectionError("connect ECONNREFUSED")

        res = app(LogRingBuffer(), store).get("/api/logs")

        assert res.status_code == 502
        assert res.json() == {"error": "The log store (seq) is unavailable: connect ECONNREFUSED"}

    def test_answers_from_the_buffer_exactly_as_before_when_there_is_no_store(self) -> None:
        buffer = LogRingBuffer()
        buffer.add(LogEntry(timestamp="2026-11-05T20:00:00.000Z", level="WARNING", message="slow", logger_name="console"))

        res = app(buffer).get("/api/logs")

        assert res.status_code == 200
        assert res.json() == {
            "entries": [{"timestamp": "2026-11-05T20:00:00.000Z", "level": "WARN", "message": "slow", "source": "console"}],
            "total": 1,
            "store": "memory",
            "persistent": False,
            "limit": 100,
            "offset": 0,
            "hasMore": False,
            "services": [],
        }

    def test_looks_the_store_up_at_each_request_so_one_that_appears_later_is_used(self) -> None:
        holder: dict[str, Any] = {}
        server = FastAPI()
        server.include_router(create_logs_router(LogRingBuffer(), _auth, lambda: holder.get("store")), prefix="/api")
        client = TestClient(server)

        assert client.get("/api/logs").json()["store"] == "memory"
        holder["store"] = FakeStore([])
        assert client.get("/api/logs").json()["store"] == "seq"


class TestHistogramFromAStore:
    RANGE = {"from": "2026-11-05T00:00:00Z", "to": "2026-11-05T04:00:00Z", "buckets": 4}

    def test_counts_by_paging_through_query_when_the_store_has_no_histogram(self) -> None:
        def at(hour: int, level: str) -> QdLogRecord:
            return QdLogRecord(timestamp=f"2026-11-05T0{hour}:30:00.000Z", level=level, message="m", source="s")

        before = QdLogRecord(timestamp="2026-11-04T23:59:00.000Z", level="INFO", message="m", source="s")
        store = FakeStore([at(3, "ERROR"), at(3, "ERROR"), at(1, "INFO"), at(0, "WARN"), before])

        res = app(LogRingBuffer(), store).get("/api/logs/histogram", params={**self.RANGE, "level": "info,warn,error"})

        assert res.status_code == 200
        assert res.json() == {
            "from": "2026-11-05T00:00:00.000Z",
            "to": "2026-11-05T04:00:00.000Z",
            "bucketMs": 3_600_000,
            "buckets": [
                {"start": "2026-11-05T00:00:00.000Z", "DEBUG": 0, "INFO": 0, "WARN": 1, "ERROR": 0},
                {"start": "2026-11-05T01:00:00.000Z", "DEBUG": 0, "INFO": 1, "WARN": 0, "ERROR": 0},
                {"start": "2026-11-05T02:00:00.000Z", "DEBUG": 0, "INFO": 0, "WARN": 0, "ERROR": 0},
                {"start": "2026-11-05T03:00:00.000Z", "DEBUG": 0, "INFO": 0, "WARN": 0, "ERROR": 2},
            ],
            "totals": {"DEBUG": 0, "INFO": 1, "WARN": 1, "ERROR": 2},
            "store": "seq",
        }
        # The entry before the range is not counted; the filters reach the store with the range
        assert (store.queries[0].levels, store.queries[0].limit, store.queries[0].offset) == (["INFO", "WARN", "ERROR"], 500, 0)

    def test_asks_a_store_that_can_count_to_do_so(self) -> None:
        store = FakeStore([])

        async def histogram(options: QdLogHistogramOptions) -> QdLogHistogram:
            store.histograms.append(options)
            return QdLogHistogram(buckets=[{"DEBUG": 0, "INFO": 5, "WARN": 0, "ERROR": 1}, {"DEBUG": 0, "INFO": 0, "WARN": 0, "ERROR": 0}])

        store.histogram = histogram  # type: ignore[attr-defined]

        res = app(LogRingBuffer(), store).get("/api/logs/histogram", params={"from": "2026-11-05T00:00:00Z", "to": "2026-11-05T02:00:00Z", "buckets": 2, "service": "api", "search": "x"})

        assert store.queries == []
        assert (store.histograms[0].buckets, store.histograms[0].service, store.histograms[0].search, store.histograms[0].levels) == (2, "api", "x", [])
        assert res.json()["totals"] == {"DEBUG": 0, "INFO": 5, "WARN": 0, "ERROR": 1}
        assert res.json()["buckets"][1]["start"] == "2026-11-05T01:00:00.000Z"

    def test_answers_400_for_a_bad_range_or_level_and_502_when_the_store_fails(self) -> None:
        store = FakeStore([])
        client = app(LogRingBuffer(), store)

        assert client.get("/api/logs/histogram", params={"from": "2026-11-05T04:00:00Z", "to": "2026-11-05T00:00:00Z"}).status_code == 400
        assert client.get("/api/logs/histogram", params={"level": "loud"}).status_code == 400
        store.fail = RuntimeError("Seq answered 503")
        res = client.get("/api/logs/histogram", params=self.RANGE)
        assert res.status_code == 502
        assert res.json() == {"error": "The log store (seq) is unavailable: Seq answered 503"}

    async def test_count_log_histogram_stops_when_a_page_is_empty_or_the_store_says_there_is_no_more(self) -> None:
        store = FakeStore([record(0, "INFO", "a"), record(1, "INFO", "b")], 2)

        counted = await count_log_histogram(store, QdLogHistogramOptions(
            levels=[], since=datetime(2026, 11, 5, 19, 0, tzinfo=timezone.utc), until=datetime(2026, 11, 5, 21, 0, tzinfo=timezone.utc), buckets=2,
        ))

        assert [c["INFO"] for c in counted.buckets] == [1, 1]
        assert len(store.queries) == 1


class Host:
    def __init__(self) -> None:
        self.result = create_qd_server()
        self.admin = QdAdminBuilder().set_credentials("admin", "pass").set_jwt_secret("secret-for-the-log-store-tests").build(
            AdminBuildDeps(registry=self.result.registry, event_socket_manager=self.result.event_socket_manager, builder=self.result.builder),
        )
        # Only the entries the tests add
        self.admin.log_buffer.uninstall_handler()
        self.result.mount_plugin(self.admin)
        self.client = TestClient(self.result.app)

    def run(self, line: str):
        return run_command(self.client, self.result, line)


@pytest.fixture()
def host():
    h = Host()
    yield h
    h.client.close()


class TestAdminLogsFromAStore:
    def test_reads_the_history_from_the_store_oldest_first_and_from_the_buffer_without_one(self, host: Host) -> None:
        host.admin.log_buffer.add(LogEntry(timestamp=datetime.now(timezone.utc).isoformat(), level="INFO", message="from the buffer", logger_name="console"))
        assert "from the buffer" in host.run("admin logs").text

        store = FakeStore([record(0, "ERROR", "newest"), record(1, "INFO", "older")])
        host.result.builder.plugin_services.set(LOGS_STORE_SERVICE, store)
        result = host.run("admin logs --level warn,error")

        assert "older" in result.text
        assert result.text.index("older") < result.text.index("newest")
        assert "from the buffer" not in result.text
        assert (store.queries[0].levels, store.queries[0].limit, store.queries[0].offset) == (["WARN", "ERROR"], 50, 0)

    def test_pages_through_the_store_for_a_limit_above_500_and_reports_a_failing_store(self, host: Host) -> None:
        store = FakeStore([record(i, "INFO", f"entry {i}") for i in range(700)])
        host.result.builder.plugin_services.set(LOGS_STORE_SERVICE, store)

        result = host.run("admin logs --limit 600")
        assert [(q.limit, q.offset) for q in store.queries] == [(500, 0), (100, 500)]
        assert "entry 599" in result.text
        assert "entry 600" not in result.text

        store.fail = RuntimeError("refused")
        failed = host.run("admin logs")
        assert failed.exit_code == 1
        assert "The log store (seq) is unavailable: refused" in failed.text
