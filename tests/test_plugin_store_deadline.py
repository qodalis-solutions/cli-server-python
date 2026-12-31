"""The download deadline of the plugin store transport covers name resolution, connecting, the headers and every read: a server that drips one
byte at a time is cut off at the deadline.  Servers listen on 127.0.0.1 and an ephemeral port and are stopped (sockets closed, threads joined)
at the end of each test."""
from __future__ import annotations

import socket
import threading
import time
from typing import Any

import pytest

from qodalis_server_admin.services.console_marketplace import ConsoleMarketplaceError
from qodalis_server_admin.services import plugin_store_api as api_module
from qodalis_server_admin.services.plugin_store_api import _get_blocking, parse_download_address

LOOPBACK = lambda host, port: ["127.0.0.1"]  # noqa: E731


class DripServer:
    """Accepts connections and answers each with ``payload`` one byte every ``pause`` seconds (``payload`` ends with nothing: the answer never
    completes within the test's deadline)."""

    def __init__(self, payload: bytes, pause: float = 0.25) -> None:
        self.payload = payload
        self.pause = pause
        self.stop = threading.Event()
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(4)
        self.listener.settimeout(0.1)
        self.port = self.listener.getsockname()[1]
        self.clients: list[socket.socket] = []
        self.threads: list[threading.Thread] = []
        self.acceptor = threading.Thread(target=self._accept, daemon=True)

    def _accept(self) -> None:
        while not self.stop.is_set():
            try:
                client, _ = self.listener.accept()
            except OSError:
                continue
            self.clients.append(client)
            worker = threading.Thread(target=self._drip, args=(client,), daemon=True)
            self.threads.append(worker)
            worker.start()

    def _drip(self, client: socket.socket) -> None:
        try:
            client.settimeout(1.0)
            try:
                client.recv(4096)  # the request
            except OSError:
                return
            for byte in self.payload:
                if self.stop.wait(self.pause):
                    return
                client.sendall(bytes([byte]))
        except OSError:
            pass

    def __enter__(self) -> "DripServer":
        self.acceptor.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.stop.set()
        self.acceptor.join(5)
        for worker in self.threads:
            worker.join(5)
        for client in self.clients:
            client.close()
        self.listener.close()
        assert not self.acceptor.is_alive() and not any(w.is_alive() for w in self.threads)


def _get(port: int, deadline_in: float, resolver: Any = LOOPBACK) -> float:
    """Runs one download with a deadline ``deadline_in`` seconds away; returns the seconds it took; it must raise a timeout."""
    target = parse_download_address(f"http://store.test:{port}/t.tgz")
    assert target is not None
    started = time.monotonic()
    with pytest.raises(ConsoleMarketplaceError) as err:
        _get_blocking(target, {}, started + deadline_in, 10_000, "too large", True, resolver)
    assert err.value.status == 502
    return time.monotonic() - started


def test_slow_drip_body_is_cut_off_at_the_deadline():
    head = b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\nConnection: close\r\n\r\n"
    with DripServer(head + b"x" * 100000, pause=0.2) as server:
        # the headers (65 bytes) take 13 s at this pace: the deadline falls inside the header phase
        assert _get(server.port, 1.0) < 3.0


def test_slow_drip_after_the_headers_is_cut_off_at_the_deadline():
    head = b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\nConnection: close\r\n\r\n"

    class HeadFast(DripServer):
        def _drip(self, client: socket.socket) -> None:
            try:
                client.settimeout(1.0)
                try:
                    client.recv(4096)
                except OSError:
                    return
                client.sendall(head)
                for _ in range(100000):
                    if self.stop.wait(self.pause):
                        return
                    client.sendall(b"x")
            except OSError:
                pass

    with HeadFast(b"", pause=0.2) as server:
        assert _get(server.port, 1.0) < 3.0


def test_a_resolver_that_never_answers_does_not_hold_the_request():
    release = threading.Event()

    def resolver(host: str, port: int) -> list[str]:
        release.wait(30)
        return ["127.0.0.1"]

    try:
        assert _get(1, 0.5, resolver) < 2.0
    finally:
        release.set()
    for t in threading.enumerate():
        if t.name == "plugin-store-resolve":
            t.join(5)
            assert not t.is_alive()


def test_every_address_gets_an_equal_share_of_the_time_left(monkeypatch):
    seen: list[float] = []

    def refuse(address: tuple[str, int], timeout: float) -> Any:
        seen.append(timeout)
        raise ConnectionRefusedError()

    monkeypatch.setattr(api_module.socket, "create_connection", refuse)
    with pytest.raises(OSError):
        api_module._connect(["10.0.0.1", "10.0.0.2", "10.0.0.3"], 80, time.monotonic() + 9.0)
    assert len(seen) == 3
    assert 2.5 < seen[0] <= 3.0
    assert 3.5 < seen[1] <= 4.5  # the unused share rolls over: half of what is left
    assert 8.0 < seen[2] <= 9.0  # the last one gets all that is left
