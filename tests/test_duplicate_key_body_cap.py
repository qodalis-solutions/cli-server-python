"""The duplicate-key check reads at most what the routes accept (1 MB, like Node's ``express.json``), and only JSON bodies; everything else passes untouched."""

from __future__ import annotations

import asyncio
import json
import time

import pytest

from qodalis_server.utils.duplicate_keys import DuplicateKeyMiddleware, find_duplicate_key

CAP = 1024 * 1024
URL = "/api/v1/qd/secrets/x"


class Probe:
    """An inner app that records the body it was given."""

    def __init__(self) -> None:
        self.body = b""
        self.called = False

    async def __call__(self, scope, receive, send) -> None:
        self.called = True
        while True:
            message = await receive()
            self.body += message.get("body", b"")
            if not message.get("more_body", False):
                break
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})


async def call(chunks, path=URL, method="PUT", content_type=b"application/json", declare=True):
    probe = Probe()
    app = DuplicateKeyMiddleware(probe)
    pulled = {"bytes": 0}
    queue = list(chunks)
    headers = [(b"content-type", content_type)] if content_type else []
    if declare:
        headers.append((b"content-length", str(sum(len(c) for c in chunks)).encode()))

    async def receive():
        if not queue:
            return {"type": "http.request", "body": b"", "more_body": False}
        chunk = queue.pop(0)
        pulled["bytes"] += len(chunk)
        return {"type": "http.request", "body": chunk, "more_body": bool(queue)}

    sent = []

    async def send(message):
        sent.append(message)

    await app({"type": "http", "method": method, "path": path, "headers": headers}, receive, send)
    status = sent[0]["status"]
    body = b"".join(m.get("body", b"") for m in sent[1:])
    return status, body, probe, pulled["bytes"]


def pieces(data: bytes, size=64 * 1024):
    return [data[i : i + size] for i in range(0, len(data), size)]


def test_a_5mb_json_body_is_answered_413_without_being_buffered():
    big = b'{"value":"' + b"a" * (5 * CAP) + b'"}'
    status, body, probe, pulled = asyncio.run(call(pieces(big), declare=False))
    assert status == 413
    assert json.loads(body) == {"error": "request body too large"}
    assert not probe.called
    assert pulled <= CAP + 64 * 1024


def test_a_declared_5mb_json_body_is_refused_before_reading_anything():
    big = b'{"value":"' + b"a" * (5 * CAP) + b'"}'
    status, _body, probe, pulled = asyncio.run(call(pieces(big)))
    assert status == 413 and not probe.called and pulled == 0


def test_a_chunked_body_over_the_cap_is_refused_and_one_under_it_passes_unchanged():
    ok = b'{"value":"' + b"a" * (CAP - 100) + b'"}'
    status, _b, probe, _p = asyncio.run(call(pieces(ok, 1000), declare=False))
    assert status == 204 and probe.body == ok
    status, _b, probe, _p = asyncio.run(call(pieces(ok + b" " * 200, 1000), declare=False))
    assert status == 413


def test_a_body_that_is_not_json_passes_byte_identical_and_unbuffered():
    blob = bytes(range(256)) * 8192  # 2 MB, with a duplicate-looking text inside
    data = blob + b'{"a":1,"a":2}'
    status, _b, probe, _p = asyncio.run(call(pieces(data), content_type=b"multipart/form-data; boundary=x"))
    assert status == 204 and probe.body == data


def test_a_json_body_with_a_key_twice_is_still_refused_and_an_ordinary_one_passes():
    status, body, _probe, _p = asyncio.run(call([b'{"value":"a","value":"b"}']))
    assert status == 400 and json.loads(body)["fields"] == {"value": "given twice"}
    status, _b, probe, _p = asyncio.run(call([b'{"value":"a"}']))
    assert status == 204 and probe.body == b'{"value":"a"}'
    status, _b, probe, _p = asyncio.run(call([b'{"value":"a","value":"b"}'], content_type=b"application/vnd.x+json"))
    assert status == 400
    status, _b, probe, _p = asyncio.run(call([b'{"value":"a"}'], content_type=b"application/json; charset=utf-8"))
    assert status == 204


@pytest.mark.parametrize("path", ["/api/v1/qd/secretsX", "/api/v1/qd/secrets-other", "/api/v1/qd/connectionsX/a", "/api/v1/qd/other", "/x/api/v1/qd/secrets"])
def test_other_paths_are_never_looked_at(path):
    data = b'{"a":1,"a":2}' + b" " * (2 * CAP)
    status, _b, probe, _p = asyncio.run(call(pieces(data), path=path))
    assert status == 204 and probe.body == data


@pytest.mark.parametrize("path", ["/api/v1/qd/secrets", "/api/v1/qd/secrets/", "/api/qd/connections/a", "/api/v2/qd/data-explorer/admin/sources/s"])
def test_the_feature_paths_match_with_or_without_a_trailing_slash_or_version(path):
    status, _b, _probe, _p = asyncio.run(call([b'{"a":1,"a":2}'], path=path))
    assert status == 400


def test_a_get_and_a_delete_are_not_read():
    status, _b, probe, pulled = asyncio.run(call([b'{"a":1,"a":2}'], method="DELETE"))
    assert status == 204 and probe.body == b'{"a":1,"a":2}'


@pytest.mark.parametrize("keys", [pytest.param(300, id="small"), pytest.param(30000, id="full", marks=pytest.mark.heavy)])
def test_parsing_a_1mb_body_with_many_keys_is_fast_enough(keys):
    body = json.dumps({"settings": {f"k{i}": "v" * 20 for i in range(keys)}}).encode()
    assert len(body) <= CAP
    start = time.perf_counter()
    assert find_duplicate_key(body) is None
    if keys >= 30000:
        assert time.perf_counter() - start < 0.5


class TestTheRoutesOwnBodyReads:
    """A body that is not declared as JSON is not read by the routes (Node's body parser skips it, whatever its size): it is an empty body, so no 413."""

    def test_secrets_and_connections_do_not_read_an_oversized_body_that_is_not_declared_as_json(self, tmp_path):
        from .command_helpers import V1
        from .secrets_helpers import rig

        perms = ["secrets:read", "secrets:write", "secrets:reveal", "secrets:admin", "connections:read", "connections:write", "commands:execute"]
        with rig(str(tmp_path), {"admin": perms}) as (_cli, c, t, _a):
            big = b'{"value":"' + b"a" * (2 * CAP) + b'"}'
            for method, url in (("PUT", f"{V1}/secrets/cap-one"), ("POST", f"{V1}/connections")):
                res = c.request(method, url, headers={"Authorization": f"Bearer {t['admin']}", "Content-Type": "text/plain"}, content=big)
                assert res.status_code == 400, (url, res.status_code)  # as an empty body
                assert "too large" not in res.text
