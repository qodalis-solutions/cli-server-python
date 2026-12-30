"""The logs-seq plugin's writing side (no network, no real Seq): the shipper's batching, retry with a growing delay, dropped 400s, bounded queue, drain on stop and
once-a-minute report to standard error; the logging capture and the CLEF event with its redaction.  Port of the Node server's ``logs-seq-shipper.test.ts``: the shipper runs
on a daemon thread in the plugin, and here its steps are driven by hand with a fake clock (``autostart=False``), so the timing is exact."""

from __future__ import annotations

import io
import json
import logging
import sys
import threading
import time
from datetime import datetime, timezone
from typing import Callable, Optional, Union

import httpx
import pytest

from qodalis_server_abstractions import secrets as secrets_module
from qodalis_server_abstractions.secrets import QD_SECRET_MASK, register_secret_redaction
from qodalis_server_logs_seq import CapturedLog, SeqLogShipper, SeqLogsOptions, capture_logging, start_seq_logs, to_clef

URL = "http://seq.test:5341"


class FakeSeq:
    """A transport answering from a function (a status, or an exception to raise) that records what it was sent."""

    def __init__(self, answer: Callable[[httpx.Request, int], Union[int, Exception]] = lambda r, n: 201) -> None:
        self.requests: list[httpx.Request] = []
        self._answer = answer
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        result = self._answer(request, len(self.requests))
        if isinstance(result, Exception):
            raise result
        return httpx.Response(result)

    @property
    def bodies(self) -> list[str]:
        return [r.content.decode() for r in self.requests]


class Rig:
    def __init__(self, seq: FakeSeq, **over) -> None:
        self.now = 0.0
        self.errors: list[str] = []
        args = dict(queue_limit=10_000, batch_size=500, flush_interval_seconds=0.0, request_timeout_seconds=10.0)
        args.update(over)
        errors = args.pop("errors", None)
        self.shipper = SeqLogShipper(URL, "key", transport=seq.transport, errors=errors or self.errors.append, clock=lambda: self.now, autostart=False, **args)

    def run(self, at: Optional[float] = None) -> int:
        """Everything due at ``at`` (default now): how many requests went."""
        if at is not None:
            self.now = at
        sent = 0
        while self.shipper.step(self.now):
            sent += 1
        return sent


class TestShipper:
    def test_sends_batches_to_ingest_clef_with_the_key_and_the_clef_content_type_one_event_per_line(self) -> None:
        seq = FakeSeq()
        rig = Rig(seq, batch_size=2)

        for e in ('{"@m":"a"}', '{"@m":"b"}', '{"@m":"c"}'):
            rig.shipper.enqueue(e)
        rig.run()

        assert seq.bodies == ['{"@m":"a"}\n{"@m":"b"}', '{"@m":"c"}']
        assert str(seq.requests[0].url) == f"{URL}/ingest/clef"
        assert seq.requests[0].headers["Content-Type"] == "application/vnd.serilog.clef"
        assert seq.requests[0].headers["X-Seq-ApiKey"] == "key"
        rig.shipper.stop()

    def test_waits_the_flush_interval_so_a_burst_goes_in_one_request(self) -> None:
        seq = FakeSeq()
        rig = Rig(seq, flush_interval_seconds=2.0)

        rig.shipper.enqueue("1")
        rig.shipper.enqueue("2")
        assert rig.run(1.999) == 0
        assert seq.requests == []
        rig.run(2.0)
        assert seq.bodies == ["1\n2"]
        rig.shipper.stop()

    def test_retries_a_failed_batch_with_a_growing_delay_and_reports_it_to_standard_error(self) -> None:
        seq = FakeSeq(lambda r, n: 503 if n < 3 else 201)
        rig = Rig(seq)

        rig.shipper.enqueue('{"@m":"kept"}')
        rig.run(0.001)
        assert len(seq.requests) == 1
        rig.run(1.999)  # the first retry is 2 s after the failure
        assert len(seq.requests) == 1
        rig.run(2.001)
        assert len(seq.requests) == 2
        rig.run(6.0)  # the second retry waits 4 s
        assert len(seq.requests) == 2
        rig.run(6.001)
        assert len(seq.requests) == 3

        assert all(body == '{"@m":"kept"}' for body in seq.bodies)
        assert rig.errors == [f"[qodalis] Could not send logs to Seq at {URL}: Seq answered 503 Service Unavailable; retrying"]
        assert rig.shipper.pending == 0
        rig.shipper.stop()

    def test_caps_the_retry_delay_at_a_minute(self) -> None:
        seq = FakeSeq(lambda r, n: 503)
        rig = Rig(seq)

        rig.shipper.enqueue("x")
        # Requests at 0, 2, 6, 14, 30 and 62 seconds, then every 60
        for at in (0, 2, 6, 14, 30):
            rig.run(at)
        assert len(seq.requests) == 5
        rig.run(61.999)
        assert len(seq.requests) == 5
        rig.run(62)
        assert len(seq.requests) == 6
        rig.run(121.999)
        assert len(seq.requests) == 6
        rig.run(122)
        assert len(seq.requests) == 7
        rig.run(182)
        assert len(seq.requests) == 8
        rig.shipper.stop()

    def test_drops_a_batch_seq_rejects_with_400_so_later_events_still_go(self) -> None:
        seq = FakeSeq(lambda r, n: 400 if b"bad" in r.content else 201)
        rig = Rig(seq, batch_size=1)

        rig.shipper.enqueue('{"@m":"bad"}')
        rig.run()
        rig.shipper.enqueue('{"@m":"good"}')
        rig.run()

        assert seq.bodies == ['{"@m":"bad"}', '{"@m":"good"}']
        assert "Seq answered 400 Bad Request; 1 events dropped" in rig.errors[0]
        rig.shipper.stop()

    def test_keeps_at_most_queue_limit_events_dropping_the_oldest(self) -> None:
        seq = FakeSeq()
        rig = Rig(seq, queue_limit=2, flush_interval_seconds=60.0)

        for e in "abcd":
            rig.shipper.enqueue(e)
        assert rig.shipper.pending == 2
        rig.shipper.stop()

        assert seq.bodies == ["c\nd"]

    def test_sends_what_is_queued_when_it_stops_in_batches_and_ignores_events_after_that(self) -> None:
        seq = FakeSeq()
        rig = Rig(seq, flush_interval_seconds=300.0, batch_size=2)

        for e in "123":
            rig.shipper.enqueue(e)
        rig.shipper.stop()
        rig.shipper.enqueue("late")
        rig.shipper.stop()

        assert seq.bodies == ["1\n2", "3"]

    def test_stops_during_a_retry_wait_and_sends_the_batch_it_was_holding_once_more(self) -> None:
        seq = FakeSeq(lambda r, n: 503 if n == 1 else 201)
        rig = Rig(seq)

        rig.shipper.enqueue("held")
        rig.run(0.01)
        rig.shipper.enqueue("queued")
        rig.shipper.stop()

        assert seq.bodies == ["held", "held\nqueued"]

    def test_gives_up_draining_after_one_failure_instead_of_retrying(self) -> None:
        seq = FakeSeq(lambda r, n: 503)
        rig = Rig(seq, flush_interval_seconds=300.0, batch_size=1)

        rig.shipper.enqueue("1")
        rig.shipper.enqueue("2")
        rig.shipper.stop()

        assert len(seq.requests) == 1

    def test_reports_at_most_once_a_minute_with_the_network_error(self) -> None:
        seq = FakeSeq(lambda r, n: httpx.ConnectError("connect ECONNREFUSED 127.0.0.1:5341"))
        rig = Rig(seq)

        rig.shipper.enqueue("x")
        for at in (0, 2, 6, 14, 30):
            rig.run(at)
        rig.run(59.999)
        assert len(seq.requests) == 5
        assert rig.errors == [f"[qodalis] Could not send logs to Seq at {URL}: connect ECONNREFUSED 127.0.0.1:5341; retrying"]

        rig.run(62)
        assert len(rig.errors) == 2
        rig.shipper.stop()

    def test_says_when_seq_did_not_answer_in_time(self) -> None:
        seq = FakeSeq(lambda r, n: httpx.ReadTimeout("timed out"))
        rig = Rig(seq)

        rig.shipper.enqueue("x")
        rig.run()

        assert rig.errors == [f"[qodalis] Could not send logs to Seq at {URL}: Seq did not answer in time; retrying"]
        rig.shipper.stop()

    def test_never_raises_into_the_caller_a_failing_request_a_failing_error_writer_and_a_stopped_shipper_are_all_quiet(self) -> None:
        def broken(line: str) -> None:
            raise OSError("stderr closed")

        seq = FakeSeq(lambda r, n: RuntimeError("boom"))
        rig = Rig(seq, errors=broken)

        rig.shipper.enqueue("x")
        rig.run()
        rig.shipper.stop()
        rig.shipper.enqueue("y")

    def test_reports_to_the_original_standard_error_not_through_logging_or_a_replaced_stderr(self, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
        records: list[logging.LogRecord] = []

        class Spy(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        spy = Spy()
        logging.getLogger().addHandler(spy)
        replaced = io.StringIO()
        monkeypatch.setattr(sys, "stderr", replaced)
        try:
            seq = FakeSeq(lambda r, n: 503)
            shipper = SeqLogShipper(URL, None, transport=seq.transport, flush_interval_seconds=0.0, autostart=False)
            shipper.enqueue("x")
            shipper.step(time.monotonic() + 1)
            shipper.stop()
        finally:
            logging.getLogger().removeHandler(spy)

        assert replaced.getvalue() == ""
        assert [r for r in records if "Seq" in r.getMessage()] == []
        assert "Could not send logs to Seq" in capfd.readouterr().err


class TestShipperThread:
    def wait_for(self, condition: Callable[[], bool], seconds: float = 3.0) -> None:
        end = time.monotonic() + seconds
        while not condition() and time.monotonic() < end:
            time.sleep(0.01)
        assert condition()

    def test_sends_from_a_daemon_thread_and_stops_it_when_stopped(self) -> None:
        seq = FakeSeq()
        shipper = SeqLogShipper(URL, "key", transport=seq.transport, flush_interval_seconds=0.0)

        shipper.enqueue('{"@m":"threaded"}')
        self.wait_for(lambda: seq.bodies == ['{"@m":"threaded"}'])
        thread = next(t for t in threading.enumerate() if t.name == "qd-logs-seq")
        assert thread.daemon is True
        shipper.stop()
        assert not thread.is_alive()

    def test_stop_returns_within_the_drain_time_even_when_seq_hangs(self) -> None:
        release = threading.Event()

        def slow(request: httpx.Request, n: int) -> int:
            release.wait(10)
            return 201

        seq = FakeSeq(slow)
        shipper = SeqLogShipper(URL, None, transport=seq.transport, flush_interval_seconds=0.0)
        shipper.enqueue("x")
        self.wait_for(lambda: len(seq.requests) == 1)

        started = time.monotonic()
        shipper.stop(timeout=0.3)
        elapsed = time.monotonic() - started
        release.set()

        assert elapsed < 2.0


def log(**over) -> CapturedLog:
    return CapturedLog(**{"timestamp": datetime(2026, 11, 5, 20, 0, tzinfo=timezone.utc), "level": "WARN", "message": "slow", "source": "app.db", **over})


class TestToClef:
    def test_has_t_m_l_source_context_and_service_on_one_line_and_x_for_an_exception(self) -> None:
        event = to_clef(log(level="ERROR", exception="Traceback (most recent call last):\n  boom"), "ratebell-jobs")

        assert json.loads(event) == {
            "@t": "2026-11-05T20:00:00.000Z", "@m": "slow", "@l": "Error", "@x": "Traceback (most recent call last):\n  boom", "SourceContext": "app.db", "Service": "ratebell-jobs",
        }
        assert "\n" not in event
        assert "@x" not in json.loads(to_clef(log(), "s"))

    def test_names_the_levels_as_seq_does(self) -> None:
        def level(name: str) -> str:
            return json.loads(to_clef(log(level=name), "s"))["@l"]

        assert [level("DEBUG"), level("INFO"), level("WARN"), level("ERROR")] == ["Debug", "Information", "Warning", "Error"]

    def test_redacts_secrets_in_the_message_and_the_traceback_as_the_admin_buffer_does(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(secrets_module, "_redactions", {"values": set(), "ordered": None})
        register_secret_redaction("vault-secret-value")

        event = json.loads(to_clef(log(message="login password=hunter2 token=abc Bearer abc.def vault-secret-value", exception="Error: token=s3cret"), "s"))

        assert event["@m"] == f"login password=[redacted] token=[redacted] Bearer [redacted] {QD_SECRET_MASK}"
        assert "hunter2" not in event["@m"] and "abc.def" not in event["@m"] and "vault-secret-value" not in event["@m"]
        assert event["@x"] == "Error: token=[redacted]"


class TestCaptureLogging:
    @pytest.fixture()
    def logger(self):
        name = "qd.test.logs-seq"
        lg = logging.getLogger(name)
        lg.setLevel(logging.DEBUG)
        lg.propagate = True
        yield lg

    def test_captures_records_with_the_level_names_of_the_buffer_the_loggers_name_as_the_source_and_the_traceback_and_takes_the_handler_off(self, logger: logging.Logger) -> None:
        logs: list[CapturedLog] = []
        root = logging.getLogger()
        handlers = list(root.handlers)
        release = capture_logging(logs.append)
        assert len(root.handlers) == len(handlers) + 1

        logger.debug("d %s", "x")
        logger.info("i")
        logger.warning("w")
        logger.error("e")
        logger.critical("c")
        try:
            raise ValueError("boom")
        except ValueError:
            logger.exception("failed")
        release()
        logger.error("after")

        assert [(l.level, l.message, l.source) for l in logs] == [
            ("DEBUG", "d x", "qd.test.logs-seq"), ("INFO", "i", "qd.test.logs-seq"), ("WARN", "w", "qd.test.logs-seq"), ("ERROR", "e", "qd.test.logs-seq"),
            ("ERROR", "c", "qd.test.logs-seq"), ("ERROR", "failed", "qd.test.logs-seq"),
        ]
        assert logs[-1].exception is not None and "ValueError: boom" in logs[-1].exception and "Traceback" in logs[-1].exception
        assert logs[0].exception is None
        assert root.handlers == handlers

    def test_skips_a_record_flagged_qd_sensitive_and_never_breaks_the_caller_when_the_listener_raises(self, logger: logging.Logger) -> None:
        logs: list[CapturedLog] = []
        release = capture_logging(logs.append)
        logger.error("secret", extra={"qd_sensitive": True})
        release()

        def raising(_: CapturedLog) -> None:
            raise RuntimeError("listener")

        release = capture_logging(raising)
        logger.error("still fine")
        release()

        assert logs == []


class TestStartSeqLogs:
    @pytest.fixture()
    def logger(self):
        lg = logging.getLogger("qd.test.start-seq-logs")
        lg.setLevel(logging.DEBUG)
        yield lg

    def test_ships_the_records_of_the_minimum_level_and_above_redacted_tagged_with_the_service_and_sends_the_rest_when_stopped(self, logger: logging.Logger) -> None:
        seq = FakeSeq()
        root = logging.getLogger()
        before = list(root.handlers)
        handle = start_seq_logs(SeqLogsOptions(
            server_url=URL, api_key="key", service_name="ratebell-jobs", minimum_level="warn", flush_interval_seconds=300.0, transport=seq.transport,
        ))

        logger.info("skipped, below the minimum")
        logger.warning("first password=hunter2")
        try:
            raise ValueError("boom")
        except ValueError:
            logger.error("second", exc_info=True)
        handle.stop()

        events = [json.loads(line) for body in seq.bodies for line in body.split("\n")]
        assert [(e["@l"], e["@m"], e["Service"], e["SourceContext"]) for e in events] == [
            ("Warning", "first password=[redacted]", "ratebell-jobs", "qd.test.start-seq-logs"),
            ("Error", "second", "ratebell-jobs", "qd.test.start-seq-logs"),
        ]
        assert "ValueError: boom" in events[1]["@x"]
        assert "hunter2" not in json.dumps(events)
        assert root.handlers == before
        assert handle.store is not None and handle.store.name == "seq"
        handle.stop()

    def test_has_no_store_when_read_history_is_off_and_refuses_a_bad_option_before_touching_logging(self) -> None:
        root = logging.getLogger()
        before = list(root.handlers)

        off = start_seq_logs(SeqLogsOptions(server_url=URL, read_history=False, transport=FakeSeq().transport))
        assert off.store is None
        off.stop()
        with pytest.raises(ValueError, match="server_url"):
            start_seq_logs(SeqLogsOptions(server_url="seq:5341"))
        assert root.handlers == before

    def test_does_not_ship_what_its_own_requests_make_httpx_log(self, logger: logging.Logger) -> None:
        seq = FakeSeq()
        httpx_logger = logging.getLogger("httpx")
        old_level = httpx_logger.level
        httpx_logger.setLevel(logging.INFO)
        handle = start_seq_logs(SeqLogsOptions(server_url=URL, minimum_level="DEBUG", flush_interval_seconds=0.0, transport=seq.transport))
        try:
            logger.info("one line")
            end = time.monotonic() + 3
            while len(seq.requests) < 1 and time.monotonic() < end:
                time.sleep(0.01)
            time.sleep(0.2)
        finally:
            handle.stop()
            httpx_logger.setLevel(old_level)

        events = [json.loads(line) for body in seq.bodies for line in body.split("\n")]
        assert [e["@m"] for e in events] == ["one line"]
