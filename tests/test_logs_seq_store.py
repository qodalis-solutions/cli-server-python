"""The logs-seq plugin's reading side (no network, no real Seq): the filter expression, paging and ``has_more``, the depth limit, the record mapping, the services list
and its cache, the histogram query and its rows, Seq's errors and the options.  Port of the Node server's ``logs-seq-store.test.ts``, which is ported from the .NET plugin's tests."""

from __future__ import annotations

import os
import tempfile
from datetime import datetime
from typing import Any, Callable, Union
from urllib.parse import unquote

import httpx
import pytest

from qodalis_server_abstractions.logs import QdLogHistogramOptions, QdLogQueryOptions
from qodalis_server_logs_seq import (
    FALLBACK_SERVICE_NAME,
    SEQ_MAX_DEPTH,
    SeqLogsError,
    SeqLogsOptions,
    SeqLogStore,
    default_service_name,
    resolve_options,
    seq_filter,
    seq_histogram_query,
    seq_literal,
    seq_time,
)

URL = "http://seq.test:5341"


def utc(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


class FakeSeq:
    """A transport that answers from a function and records the requests."""

    def __init__(self, answer: Callable[[str], Union[httpx.Response, Exception]]) -> None:
        self.requests: list[httpx.Request] = []
        self._answer = answer
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        result = self._answer(str(request.url))
        if isinstance(result, Exception):
            raise result
        return result

    def url(self, index: int = 0) -> str:
        return unquote(str(self.requests[index].url))


def js(body: Any, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=body)


def store(seq: FakeSeq, service_name: str = "ratebell-api") -> SeqLogStore:
    options = resolve_options(SeqLogsOptions(server_url=URL, api_key="key", transport=seq.transport))
    return SeqLogStore(options, service_name)


def query(**over: Any) -> QdLogQueryOptions:
    return QdLogQueryOptions(**{"levels": [], "limit": 100, "offset": 0, **over})


class TestSeqFilter:
    def test_combines_levels_search_and_service_escaping_quotes(self) -> None:
        filter_ = seq_filter(QdLogQueryOptions(levels=["WARN", "ERROR"], search="it's 100%", service="ratebell-api"))

        assert filter_.startswith("@Level in ['Warning', 'Warn', 'warning', 'warn', 'Error', 'Fatal',")
        assert "(Contains(@Message, 'it''s 100%') ci or Contains(SourceContext, 'it''s 100%') ci)" in filter_
        assert filter_.endswith("Service = 'ratebell-api'")
        assert seq_filter(QdLogQueryOptions(levels=["DEBUG", "INFO", "WARN", "ERROR"])) is None
        assert seq_filter(QdLogQueryOptions(levels=[])) is None

    def test_maps_every_level_to_the_names_seq_stores_accepts_any_spelling_and_ignores_repeats_and_unknown_names(self) -> None:
        assert seq_filter(QdLogQueryOptions(levels=["debug"])) == "@Level in ['Verbose', 'Debug', 'Trace', 'verbose', 'debug', 'trace']"
        assert seq_filter(QdLogQueryOptions(levels=["Information", "INFO"])) == "@Level in ['Information', 'Info', 'information', 'info']"
        assert seq_filter(QdLogQueryOptions(levels=["loud"])) is None

    def test_writes_literals_with_doubled_single_quotes(self) -> None:
        assert seq_literal("a'b''c") == "'a''b''''c'"

    def test_writes_times_as_seq_does_with_seven_fraction_digits(self) -> None:
        assert seq_time(utc("2026-11-05T19:00:00Z")) == "2026-11-05T19:00:00.0000000Z"
        assert seq_time(utc("2026-11-05T19:00:00.123Z")) == "2026-11-05T19:00:00.1230000Z"


TWO_EVENTS = [
    {
        "Id": "event-2", "Timestamp": "2026-11-05T20:07:13.0000000Z", "Level": "Error", "RenderedMessage": "It's broken", "Exception": "System.Exception: boom",
        "Properties": [{"Name": "Service", "Value": "ratebell-api"}, {"Name": "SourceContext", "Value": "RateBell.Api"}],
    },
    {
        "Id": "event-1", "Timestamp": "2026-11-05T20:07:12.0000000Z", "Level": "Information", "RenderedMessage": "Fetched ing: 5 rates",
        "Properties": [{"Name": "Service", "Value": "ratebell-jobs"}, {"Name": "Count", "Value": 5}],
    },
]


class TestQuery:
    async def test_asks_seq_for_one_more_than_the_page_with_the_filters_and_the_range_and_maps_the_events(self) -> None:
        seq = FakeSeq(lambda _: js(TWO_EVENTS))

        page = await store(seq).query(query(limit=1, service="ratebell-api", since=utc("2026-11-05T19:00:00Z"), until=utc("2026-11-05T21:00:00+01:00")))

        url = seq.url()
        assert url.startswith(f"{URL}/api/events?count=2&render=true&filter=Service = 'ratebell-api'")
        assert "fromDateUtc=2026-11-05T19:00:00.0000000Z" in url
        assert "toDateUtc=2026-11-05T20:00:00.0000000Z" in url
        assert seq.requests[0].headers["X-Seq-ApiKey"] == "key"
        assert page.has_more is True
        assert page.total is None
        assert [e.to_dict() for e in page.entries] == [
            {"timestamp": "2026-11-05T20:07:13.000Z", "level": "ERROR", "message": "It's broken", "source": "RateBell.Api", "service": "ratebell-api", "exception": "System.Exception: boom"},
        ]

    async def test_skips_the_offset_and_stops_at_the_maximum_depth(self) -> None:
        seq = FakeSeq(lambda _: js(TWO_EVENTS))
        s = store(seq, "api")

        second = await s.query(query(limit=1, offset=1))
        too_deep = await s.query(query(offset=SEQ_MAX_DEPTH))

        assert [e.message for e in second.entries] == ["Fetched ing: 5 rates"]
        assert second.has_more is False
        assert (too_deep.entries, too_deep.total, too_deep.has_more) == ([], None, False)
        assert len(seq.requests) == 1

    async def test_asks_for_at_most_the_depth_limit_plus_one_and_has_no_more_past_it(self) -> None:
        seq = FakeSeq(lambda _: js([]))

        await store(seq).query(query(limit=500, offset=SEQ_MAX_DEPTH - 100))

        assert f"count={SEQ_MAX_DEPTH + 1}&" in seq.url()

    async def test_maps_a_level_seq_stores_in_any_spelling_a_missing_message_and_properties_of_other_types(self) -> None:
        seq = FakeSeq(lambda _: js([
            {"Timestamp": "2026-11-05T20:07:13.5000000+01:00", "Level": "fatal", "Properties": [{"Name": "SourceContext", "Value": 5}]},
            {"Timestamp": "2026-11-05T20:07:12Z", "RenderedMessage": "no level"},
        ]))

        page = await store(seq).query(query())

        assert [e.to_dict() for e in page.entries] == [
            {"timestamp": "2026-11-05T19:07:13.500Z", "level": "ERROR", "message": "", "source": "5", "service": None, "exception": None},
            {"timestamp": "2026-11-05T20:07:12.000Z", "level": "INFO", "message": "no level", "source": "", "service": None, "exception": None},
        ]

    async def test_turns_seqs_error_body_into_the_message(self) -> None:
        seq = FakeSeq(lambda _: js({"Error": "The filter is invalid."}, 400))

        with pytest.raises(SeqLogsError, match="Seq answered 400 Bad Request: The filter is invalid."):
            await store(seq).query(query())

    async def test_rejects_with_the_status_when_the_body_is_not_seqs_json_and_with_the_network_error_when_seq_cannot_be_reached(self) -> None:
        with pytest.raises(SeqLogsError, match="Seq answered 502 Bad Gateway"):
            await store(FakeSeq(lambda _: httpx.Response(502, text="<html>"))).query(query())
        with pytest.raises(SeqLogsError, match="connect ECONNREFUSED 127.0.0.1:5341"):
            await store(FakeSeq(lambda _: httpx.ConnectError("connect ECONNREFUSED 127.0.0.1:5341"))).query(query())


class TestServices:
    async def test_lists_the_services_in_seq_with_this_one_sorted_cached_for_a_minute_only_this_one_when_seq_fails(self) -> None:
        seq = FakeSeq(lambda _: js({"Columns": ["service"], "Rows": [["ratebell-jobs"], ["ratebell-api"], [None]]}))
        s = store(seq, "admin")
        down = store(FakeSeq(lambda _: httpx.ConnectError("refused")), "admin")

        assert await s.services() == ["admin", "ratebell-api", "ratebell-jobs"]
        assert await s.services() == ["admin", "ratebell-api", "ratebell-jobs"]
        assert len(seq.requests) == 1
        assert seq.url() == f"{URL}/api/data?q=select distinct(Service) as service from stream"
        assert await down.services() == ["admin"]

    async def test_does_not_cache_the_fallback_so_the_next_call_asks_seq_again(self) -> None:
        up = {"yes": False}
        seq = FakeSeq(lambda _: js({"Rows": [["other"]]}) if up["yes"] else js({"Error": "down"}, 500))
        s = store(seq, "me")

        assert await s.services() == ["me"]
        up["yes"] = True
        assert await s.services() == ["me", "other"]


RANGE = {"since": utc("2026-11-04T00:00:00Z"), "until": utc("2026-11-05T00:00:00Z"), "buckets": 24}


def hist(**over: Any) -> QdLogHistogramOptions:
    return QdLogHistogramOptions(**{**RANGE, "levels": [], **over})


class TestHistogram:
    async def test_asks_seq_to_count_and_maps_the_rows_to_levels_and_columns(self) -> None:
        seq = FakeSeq(lambda _: js({
            "Columns": ["@Level", "(@Timestamp - (DateTime('2026-11-04T00:00:00.0000000Z')) - (@...", "count"],
            "Rows": [
                ["Information", 0, 120], ["info", 1e-9, 5], ["Warning", 1, 3], ["Error", 1, 1], ["Fatal", 1, 2],
                ["Debug", 23, 4], ["Error", 24, 9], ["Error", -1, 9],
            ],
        }))

        counted = await store(seq, "api").histogram(hist(levels=["INFO", "WARN", "ERROR", "DEBUG"], search="it's", service="ratebell-api"))
        buckets = counted.buckets

        url = seq.url()
        assert url.startswith(f"{URL}/api/data?q=select count(*) as count from stream where ")
        assert "Contains(@Message, 'it''s') ci" in url
        assert "Service = 'ratebell-api'" in url
        assert "@Level in" not in url
        elapsed = "(@Timestamp - DateTime('2026-11-04T00:00:00.0000000Z'))"
        assert f"group by @Level, ({elapsed} - {elapsed} % 36000000000) / 36000000000 limit 10000" in url
        assert "rangeStartUtc=2026-11-04T00:00:00.0000000Z" in url
        assert "rangeEndUtc=2026-11-05T00:00:00.0000000Z" in url
        assert seq.requests[0].headers["X-Seq-ApiKey"] == "key"
        assert len(buckets) == 24
        assert buckets[0]["INFO"] == 125
        assert buckets[1]["WARN"] == 3
        assert buckets[1]["ERROR"] == 3
        assert buckets[23]["DEBUG"] == 4
        # Columns -1 and 24 are outside
        assert sum(b["ERROR"] for b in buckets) == 3

    def test_filters_the_levels_and_uses_fractional_widths(self) -> None:
        text = seq_histogram_query(hist(buckets=7, levels=["ERROR"]))

        assert "where @Level in ['Error', 'Fatal'" in text
        assert "% 123428571428.571) / 123428571428.571 limit" in text

    async def test_rejects_when_seq_is_down_fails_or_answers_an_error_with_a_200(self) -> None:
        down = store(FakeSeq(lambda _: httpx.ConnectError("refused")))
        failing = store(FakeSeq(lambda _: js({"Error": "Syntax error"}, 400)))
        query_error = store(FakeSeq(lambda _: js({"Error": "The query is invalid"})))
        garbage = store(FakeSeq(lambda _: httpx.Response(200, text="not json")))

        with pytest.raises(SeqLogsError, match="refused"):
            await down.histogram(hist())
        with pytest.raises(SeqLogsError, match="Syntax error"):
            await failing.histogram(hist())
        with pytest.raises(SeqLogsError, match="Seq could not count the logs: The query is invalid"):
            await query_error.histogram(hist())
        with pytest.raises(SeqLogsError, match="Seq answered an unexpected body"):
            await garbage.histogram(hist())

    async def test_answers_empty_columns_when_there_are_no_rows_and_reads_the_count_from_the_last_cell_without_a_columns_list(self) -> None:
        none = store(FakeSeq(lambda _: js({"Columns": ["count"]})))
        no_columns = store(FakeSeq(lambda _: js({"Rows": [["Error", 2, 7], ["Error", 2, "x"], []]})))

        assert all(b["ERROR"] == 0 for b in (await none.histogram(hist())).buckets)
        assert (await no_columns.histogram(hist())).buckets[2]["ERROR"] == 7


class TestOptions:
    @pytest.mark.parametrize("url", ["", "seq:5341", "ftp://seq", "not a url"])
    def test_refuses_the_server_url(self, url: str) -> None:
        with pytest.raises(ValueError, match="server_url must be an absolute http"):
            resolve_options(SeqLogsOptions(server_url=url))

    def test_fills_the_defaults_and_trims_the_slash_of_the_url(self) -> None:
        options = resolve_options(SeqLogsOptions(server_url="https://seq.test/", service_name=" api ", api_key="  "))

        assert (options.server_url, options.service_name, options.api_key, options.minimum_level, options.read_history) == ("https://seq.test", "api", None, "INFO", True)
        assert (options.queue_limit, options.batch_size, options.flush_interval_seconds, options.request_timeout_seconds) == (10_000, 500, 2.0, 10.0)
        assert resolve_options(SeqLogsOptions(server_url=URL, minimum_level="warning", read_history=False)).minimum_level == "WARN"

    def test_refuses_bad_numbers_and_an_unknown_minimum_level(self) -> None:
        for field, value in (("minimum_level", "loud"), ("queue_limit", 0), ("batch_size", 0), ("flush_interval_seconds", -1), ("request_timeout_seconds", 0)):
            with pytest.raises(ValueError, match=field):
                resolve_options(SeqLogsOptions(server_url=URL, **{field: value}))

    def test_names_the_service_after_the_hosts_project_from_the_main_scripts_folder_else_the_working_directory_else_qodalis_server(self) -> None:
        with tempfile.TemporaryDirectory() as base:
            os.makedirs(os.path.join(base, "app", "src"))
            os.makedirs(os.path.join(base, "empty"))
            with open(os.path.join(base, "app", "pyproject.toml"), "w", encoding="utf-8") as f:
                f.write('[build-system]\nrequires = ["hatchling"]\n\n[project]\nname = "ratebell-api"\nversion = "1.0"\n')
            with open(os.path.join(base, "empty", "pyproject.toml"), "w", encoding="utf-8") as f:
                f.write("[project\nbroken")
            root = os.path.abspath(os.sep)

            assert default_service_name(os.path.join(base, "app", "src", "main.py"), root) == "ratebell-api"
            assert default_service_name("", os.path.join(base, "app")) == "ratebell-api"
            # An unreadable pyproject.toml: look further up (nothing above this temp folder names a project)
            assert default_service_name(os.path.join(base, "empty", "main.py"), os.path.join(base, "empty")) == FALLBACK_SERVICE_NAME
