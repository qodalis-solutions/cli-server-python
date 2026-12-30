"""Sends log events to Seq's ``/ingest/clef`` in batches from a background thread.

Logging never waits for Seq and never raises: while Seq is slow or down, events wait in a bounded queue (the oldest are dropped beyond ``queue_limit``) and the
batch is retried with a growing delay (2, 4, 8 ... seconds, at most 60).  A batch Seq rejects with 400 is dropped (retrying it would block every later event).
Problems go to the process's original standard error, at most once a minute, never through ``logging`` (which would feed them back here).  The thread is a
daemon: nothing keeps the process alive.  :meth:`SeqLogShipper.stop` sends what is queued, waiting at most 5 seconds."""

from __future__ import annotations

import contextvars
import sys
import threading
import time
from collections import deque
from typing import Any, Callable, Optional

import httpx

MAX_RETRY_DELAY_SECONDS = 60.0
DRAIN_SECONDS = 5.0
ERROR_REPORT_INTERVAL_SECONDS = 60.0

#: Set while this plugin talks to Seq: the ``logging`` records ``httpx`` writes meanwhile are not shipped (they would be sent in a batch of their own, forever).
IN_SEQ_REQUEST: contextvars.ContextVar[bool] = contextvars.ContextVar("qd_logs_seq_in_request", default=False)


def describe(err: BaseException) -> str:
    """The reason a request failed, in words: a timeout, else the network error's own text."""
    if isinstance(err, httpx.TimeoutException):
        return "Seq did not answer in time"
    return str(err) or type(err).__name__


class SeqLogShipper:
    """The shipper.  ``autostart=False`` starts no thread: the owner calls :meth:`step` (tests)."""

    def __init__(
        self,
        server_url: str,
        api_key: Optional[str] = None,
        *,
        queue_limit: int = 10_000,
        batch_size: int = 500,
        flush_interval_seconds: float = 2.0,
        request_timeout_seconds: float = 10.0,
        transport: Any = None,
        errors: Optional[Callable[[str], None]] = None,
        clock: Callable[[], float] = time.monotonic,
        autostart: bool = True,
    ) -> None:
        self.server_url = server_url
        self._api_key = api_key
        self._batch_size = batch_size
        self._flush = flush_interval_seconds
        self._timeout = request_timeout_seconds
        self._transport = transport
        self._clock = clock
        # Where problems go: the process's original standard error, taken now, so it never passes through a replaced ``sys.stderr``
        stream = sys.__stderr__
        self._errors = errors or (lambda line: stream.write(line + "\n") or stream.flush())
        #: Events waiting (``append`` from any thread; a full queue drops the oldest).
        self._queue: deque[str] = deque(maxlen=queue_limit)
        #: The batch being sent or waiting for its retry: taken off the queue, so a full queue drops the oldest of what waits behind it.
        self._batch: list[str] = []
        self._cond = threading.Condition()
        #: When the next send is due (``clock`` time); ``None`` when nothing waits.
        self._due: Optional[float] = None
        self._failures = 0
        self._last_report: Optional[float] = None
        self._stopping = False
        self._stopped = False
        self._stop_lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._autostart = autostart

    # ------------------------------------------------------------------ writing

    def enqueue(self, event: str) -> None:
        """Queues one CLEF event (a JSON object on one line).  Never blocks on Seq, never raises."""
        try:
            if self._stopping:
                return
            with self._cond:
                self._queue.append(event)
                if self._due is None:
                    # Give a burst a moment to arrive, so it goes in one request
                    wait = 0.0 if len(self._queue) >= self._batch_size else self._flush
                    self._due = self._clock() + wait
                    self._cond.notify()
            if self._autostart and self._thread is None:
                self._start()
        except Exception:  # noqa: BLE001 - logging must never break the caller
            pass

    @property
    def pending(self) -> int:
        """How many events wait (queued or being sent)."""
        return len(self._queue) + len(self._batch)

    @property
    def due(self) -> Optional[float]:
        """When the next send is due (``clock`` time), ``None`` when nothing waits."""
        return self._due

    # ------------------------------------------------------------------ the loop

    def _start(self) -> None:
        with self._cond:
            if self._thread is not None or self._stopping:
                return
            self._thread = threading.Thread(target=self._run, name="qd-logs-seq", daemon=True)
            self._thread.start()

    def _run(self) -> None:
        IN_SEQ_REQUEST.set(True)
        client = self._client()
        try:
            while True:
                with self._cond:
                    while not self._stopping:
                        wait = None if self._due is None else self._due - self._clock()
                        if wait is not None and wait <= 0:
                            break
                        self._cond.wait(wait)
                    if self._stopping:
                        return
                self.step(self._clock(), client)
        finally:
            client.close()

    def step(self, now: float, client: Optional[httpx.Client] = None) -> bool:
        """Sends the next batch when it is due at ``now``; schedules what follows (the next batch at once after a send, a retry later after a failure, a 400 drops the
        batch).  ``False`` when nothing was due."""
        if self._due is None or now < self._due:
            return False
        own = client is None
        client = client or self._client()
        try:
            if not self._batch:
                for _ in range(min(self._batch_size, len(self._queue))):
                    self._batch.append(self._queue.popleft())
            if not self._batch:
                with self._cond:
                    self._due = now if self._queue else None
                return True
            result = self._send(client, self._batch, self._timeout)
        finally:
            if own:
                client.close()
        if result == "retry":
            self._failures += 1
            self._due = now + min(2.0 ** self._failures, MAX_RETRY_DELAY_SECONDS)
        else:
            self._failures = 0
            self._batch = []
            with self._cond:
                self._due = now if self._queue else None
        return True

    def stop(self, timeout: float = DRAIN_SECONDS) -> None:
        """Stops the loop and sends what is queued, waiting at most ``timeout`` (5) seconds, one try per batch.  Calling it again does nothing."""
        with self._stop_lock:
            if self._stopped:
                return
            self._stopped = True
            deadline = self._clock() + timeout
            with self._cond:
                self._stopping = True
                self._cond.notify_all()
            thread = self._thread
            if thread is not None and thread is not threading.current_thread():
                thread.join(max(0.0, deadline - self._clock()))
            if thread is not None and thread.is_alive():
                return  # a request still in flight: the daemon thread ends with the process
            rest = [*self._batch, *self._queue]
            self._batch = []
            self._queue.clear()
            if not rest:
                return
            client = self._client()
            try:
                for i in range(0, len(rest), self._batch_size):
                    remaining = deadline - self._clock()
                    if remaining <= 0:
                        return
                    if self._send(client, rest[i:i + self._batch_size], min(self._timeout, remaining)) == "retry":
                        return
            finally:
                client.close()

    # ------------------------------------------------------------------ the request

    def _client(self) -> httpx.Client:
        return httpx.Client(transport=self._transport, timeout=self._timeout)

    def _send(self, client: httpx.Client, batch: list[str], timeout: float) -> str:
        """``sent``, ``retry`` (Seq or the network failed) or ``dropped`` (Seq rejected the batch)."""
        token = IN_SEQ_REQUEST.set(True)
        try:
            headers = {"Content-Type": "application/vnd.serilog.clef"}
            if self._api_key:
                headers["X-Seq-ApiKey"] = self._api_key
            response = client.post(f"{self.server_url}/ingest/clef", content="\n".join(batch).encode("utf-8"), headers=headers, timeout=timeout)
            if response.is_success:
                return "sent"
            # Seq rejects a malformed batch with 400: retrying it would block every later event
            rejected = response.status_code == 400
            reason = f"Seq answered {response.status_code} {response.reason_phrase}".rstrip()
            self._report(f"{reason}; {len(batch)} events dropped" if rejected else f"{reason}; retrying")
            return "dropped" if rejected else "retry"
        except Exception as err:  # noqa: BLE001 - nothing may escape into the caller or the loop
            self._report(f"{describe(err)}; retrying")
            return "retry"
        finally:
            IN_SEQ_REQUEST.reset(token)

    def _report(self, message: str) -> None:
        now = self._clock()
        if self._last_report is not None and now - self._last_report < ERROR_REPORT_INTERVAL_SECONDS:
            return
        self._last_report = now
        try:
            self._errors(f"[qodalis] Could not send logs to Seq at {self.server_url}: {message}")
        except Exception:  # noqa: BLE001 - standard error closed at shutdown
            pass
