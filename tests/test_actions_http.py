"""The shared HTTP action against a local server (loopback allowed only through the injected client), and its refusals."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from qodalis_cli_server_abstractions import (
    CliActionError,
    HttpActionDeps,
    HttpActionInput,
    GuardedResponse,
    guarded_fetch,
    host_allowed,
    run_http_action,
)

seen: dict[str, Any] = {}
release = threading.Event()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args: Any) -> None:
        pass

    def _answer(self, status: int, headers: dict[str, str], body: bytes) -> None:
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode() if length else ""
        seen.update(method=self.command, url=self.path, headers={k.lower(): v for k, v in self.headers.items()}, body=body)
        path = self.path
        if path == "/json":
            self._answer(200, {"Content-Type": "application/json", "X-Custom-Header": "Yes"}, b'{"a":1}')
        elif path == "/text":
            self._answer(200, {"Content-Type": "text/plain"}, b"plain words")
        elif path == "/badjson":
            self._answer(200, {"Content-Type": "application/json"}, b"{not json")
        elif path == "/redirect":
            self._answer(302, {"Location": "/json"}, b"")
        elif path == "/big":
            self._answer(200, {"Content-Type": "text/plain"}, b"x" * (300 * 1024))
        elif path == "/exact":
            self._answer(200, {"Content-Type": "text/plain"}, b"y" * (256 * 1024))
        elif path == "/missing":
            self._answer(404, {"Content-Type": "application/json"}, b'{"error":"nope"}')
        elif path == "/hang":
            release.wait(10)
            self._answer(200, {}, b"late")
        else:
            self._answer(200, {}, b"ok")

    do_GET = do_POST = do_PUT = _handle


@pytest.fixture(scope="module")
def base():
    release.clear()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    release.set()
    server.shutdown()
    server.server_close()


async def local(url: str, **kwargs: Any) -> GuardedResponse:
    return await guarded_fetch(url, **kwargs, allow_private=True)


DEPS = HttpActionDeps(fetch=local)


async def fails(coro) -> CliActionError:
    try:
        await coro
    except CliActionError as err:
        return err
    raise AssertionError("expected an error")


async def test_get_is_the_default_method_and_an_empty_body_is_not_sent(base):
    res = await run_http_action(DEPS, HttpActionInput(url=f"{base}/plain"))
    assert res.status == 200
    assert (seen["method"], seen["url"], seen["body"]) == ("GET", "/plain", "")


async def test_a_null_body_sends_no_body_and_no_content_type(base):
    await run_http_action(DEPS, HttpActionInput(method="POST", url=f"{base}/x", body=None))
    assert (seen["method"], seen["body"]) == ("POST", "")
    assert "content-type" not in seen["headers"]
    await run_http_action(DEPS, HttpActionInput(method="POST", url=f"{base}/x", body=0))
    assert seen["body"] == "0"


async def test_a_string_body_is_sent_as_is(base):
    await run_http_action(DEPS, HttpActionInput(
        method="post", url=f"{base}/x", body="a=1&b=2", headers={"Content-Type": "application/x-www-form-urlencoded"},
    ))
    assert (seen["method"], seen["body"]) == ("POST", "a=1&b=2")
    assert seen["headers"]["content-type"] == "application/x-www-form-urlencoded"


async def test_an_object_body_is_sent_as_json_with_a_content_type(base):
    await run_http_action(DEPS, HttpActionInput(method="POST", url=f"{base}/x", body={"a": [1, 2]}))
    assert seen["body"] == '{"a":[1,2]}'
    assert seen["headers"]["content-type"] == "application/json"


async def test_a_header_overrides_the_content_type(base):
    await run_http_action(DEPS, HttpActionInput(
        method="POST", url=f"{base}/x", body={"a": 1}, headers={"content-type": "application/vnd.api+json"},
    ))
    assert seen["headers"]["content-type"] == "application/vnd.api+json"
    assert seen["body"] == '{"a":1}'


async def test_sends_the_idempotency_key_as_idempotency_key(base):
    await run_http_action(DEPS, HttpActionInput(method="POST", url=f"{base}/x", idempotency_key="run1:node:0"))
    assert seen["headers"]["idempotency-key"] == "run1:node:0"


async def test_parses_a_json_answer_and_gives_lower_case_header_names(base):
    res = await run_http_action(DEPS, HttpActionInput(url=f"{base}/json"))
    assert res.body == {"a": 1}
    assert res.headers["x-custom-header"] == "Yes"
    assert res.headers["content-type"] == "application/json"
    assert all(k == k.lower() for k in res.headers)


async def test_keeps_a_non_json_answer_as_text_and_a_json_answer_that_does_not_parse(base):
    assert (await run_http_action(DEPS, HttpActionInput(url=f"{base}/text"))).body == "plain words"
    assert (await run_http_action(DEPS, HttpActionInput(url=f"{base}/badjson"))).body == "{not json"


async def test_does_not_follow_a_redirect_the_3xx_is_the_answer_as_an_http_status_error_carrying_it(base):
    err = await fails(run_http_action(DEPS, HttpActionInput(url=f"{base}/redirect")))
    assert err.code == "http_status"
    assert err.message == "HTTP 302"
    assert err.output.status == 302 and err.output.headers["location"] == "/json"
    ok = await run_http_action(DEPS, HttpActionInput(url=f"{base}/redirect", expect_status=["3xx"]))
    assert ok.status == 302


async def test_expect_status_takes_classes_numbers_and_strings(base):
    assert (await run_http_action(DEPS, HttpActionInput(url=f"{base}/json", expect_status=["2xx"]))).status == 200
    assert (await run_http_action(DEPS, HttpActionInput(url=f"{base}/json", expect_status=[200]))).status == 200
    assert (await run_http_action(DEPS, HttpActionInput(url=f"{base}/missing", expect_status=["200", "404"]))).status == 404
    err = await fails(run_http_action(DEPS, HttpActionInput(url=f"{base}/missing")))
    assert (err.code, err.message, err.output.status, err.output.body) == ("http_status", "HTTP 404", 404, {"error": "nope"})
    await fails(run_http_action(DEPS, HttpActionInput(url=f"{base}/json", expect_status=[201])))


async def test_truncates_an_answer_over_256_kb_with_truncated_true_and_not_one_of_exactly_256_kb(base):
    big = await run_http_action(DEPS, HttpActionInput(url=f"{base}/big"))
    assert big.truncated is True
    assert len(big.body) == 256 * 1024
    exact = await run_http_action(DEPS, HttpActionInput(url=f"{base}/exact"))
    assert exact.truncated is None
    assert len(exact.body) == 256 * 1024


async def test_a_connection_that_is_refused_is_http_error():
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert (await fails(run_http_action(DEPS, HttpActionInput(url=f"http://127.0.0.1:{port}/")))).code == "http_error"


async def test_a_request_that_takes_longer_than_timeout_ms_is_http_error(base):
    err = await fails(run_http_action(DEPS, HttpActionInput(url=f"{base}/hang", timeout_ms=100)))
    assert (err.code, err.message) == ("http_error", "the request timed out")


async def test_http_action_refuses_a_private_address_and_a_host_outside_allowed_hosts(base):
    for url in ["http://127.0.0.1:1/", "http://localhost:1/", "http://10.0.0.5/", "http://169.254.169.254/latest/meta-data",
                "http://[::1]/", "http://192.168.1.1/"]:
        assert (await fails(run_http_action(HttpActionDeps(), HttpActionInput(url=url)))).code == "http_blocked", url
    err = await fails(run_http_action(DEPS, HttpActionInput(url=f"{base}/json", allowed_hosts=["api.example.com"])))
    assert err.code == "http_blocked"


async def test_refuses_a_scheme_that_is_not_http_or_https_and_a_url_that_is_not_valid():
    for url in ["ftp://example.com/x", "file:///etc/passwd", "gopher://example.com", "not a url"]:
        assert (await fails(run_http_action(HttpActionDeps(), HttpActionInput(url=url)))).code == "http_blocked", url


async def test_allowed_hosts_exact_host_and_a_wildcard_matches_sub_domains_but_not_the_bare_domain():
    assert host_allowed("API.example.com", ["api.example.com"]) is True
    assert host_allowed("sub.example.com", ["*.example.com"]) is True
    assert host_allowed("a.b.example.com", ["*.example.com"]) is True
    assert host_allowed("example.com", ["*.example.com"]) is False
    assert host_allowed("notexample.com", ["*.example.com"]) is False
    assert host_allowed("example.com.evil.io", ["*.example.com"]) is False
    calls: list[str] = []

    async def stub(url: str, **kwargs: Any) -> GuardedResponse:
        calls.append(url)
        return GuardedResponse(status=200, headers={}, text="fine")

    allow = ["*.example.com"]
    await run_http_action(HttpActionDeps(fetch=stub), HttpActionInput(url="https://sub.example.com/x", allowed_hosts=allow))
    err = await fails(run_http_action(HttpActionDeps(fetch=stub), HttpActionInput(url="https://example.com/x", allowed_hosts=allow)))
    assert err.code == "http_blocked"
    assert calls == ["https://sub.example.com/x"]


async def test_a_cancelled_request_is_http_error(base):
    import asyncio

    event = asyncio.Event()
    task = asyncio.ensure_future(run_http_action(DEPS, HttpActionInput(url=f"{base}/hang", timeout_ms=5000), event))
    await asyncio.sleep(0.1)
    event.set()
    err = await fails(task)
    assert (err.code, err.message) == ("http_error", "the request was cancelled")


def test_is_public_address_judges_special_and_embedded_forms():
    from qodalis_cli_server_abstractions import is_public_address

    for ip in ["8.8.8.8", "93.184.216.34", "2606:4700:4700::1111", "::ffff:8.8.8.8", "64:ff9b::808:808", "2002:808:808::1"]:
        assert is_public_address(ip) is True, ip
    for ip in ["127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.0.1", "169.254.169.254", "100.64.0.1", "0.0.0.0", "224.0.0.1",
               "::1", "::", "fd00::1", "fe80::1", "ff02::1", "::ffff:127.0.0.1", "::ffff:10.0.0.1", "64:ff9b::7f00:1",
               "2002:7f00:1::1", "2001:db8::1", "not an ip", ""]:
        assert is_public_address(ip) is False, ip
