"""trigger.webhook: the token endpoint, the public call, signatures, limits, rotation."""

from __future__ import annotations

import hashlib
import hmac
import json

from .flows_actions_helpers import F, SECRET, actions_rig

HOOK = "/api/qd/flows/hooks"


def webhook_flow(**config):
    return {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.webhook", "config": config}, {"id": "done", "type": "control.end", "config": {"output": {"got": "{{ trigger.data }}"}}}],
            "edges": [{"id": "e1", "from": "trigger", "to": "done", "port": "out"}]}


def token_of(r, name: str) -> str:
    assert r.client.post(f"{F}/{name}/enable").status_code == 200
    body = r.client.get(f"{F}/{name}/webhook").json()
    assert body["path"] == f"{HOOK}/{body['token']}" and body["url"].endswith(body["path"])
    return body["token"]


def test_a_call_with_the_token_queues_a_run_with_the_body() -> None:
    with actions_rig() as r:
        r.publish("hook", webhook_flow())
        token = token_of(r, "hook")
        answer = r.client.post(f"{HOOK}/{token}", json={"a": 1}, headers={"authorization": "secret", "x-t": "1"})
        assert answer.status_code == 202
        run = r.call(r.flows.service.wait_for_run(__import__("qodalis_server_flows").SYSTEM_CALLER, answer.json()["runId"], timeout_ms=10_000, poll_ms=20))
        assert run["status"] == "completed" and run["output"] == {"got": {"a": 1}}
        assert run["trigger"]["kind"] == "webhook" and "authorization" not in run["trigger"]["headers"] and run["trigger"]["headers"]["x-t"] == "1"


def test_an_unknown_token_is_404_and_a_rotated_token_replaces_the_old_one() -> None:
    with actions_rig() as r:
        r.publish("hook", webhook_flow())
        old = token_of(r, "hook")
        assert r.client.post(f"{HOOK}/{'0' * 64}", json={}).status_code == 404
        new = r.client.post(f"{F}/hook/webhook/rotate").json()["token"]
        assert new != old and r.client.post(f"{HOOK}/{old}", json={}).status_code == 404 and r.client.post(f"{HOOK}/{new}", json={}).status_code == 202


def test_a_secret_asks_for_the_signature_of_the_body() -> None:
    with actions_rig() as r:
        r.publish("hook", webhook_flow(secret="{{ secrets.desk }}"))
        token = token_of(r, "hook")
        assert r.client.get(f"{F}/hook/webhook").json()["signed"] is True
        body = json.dumps({"x": 1}).encode()
        assert r.client.post(f"{HOOK}/{token}", content=body).status_code == 401
        sig = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
        assert r.client.post(f"{HOOK}/{token}", content=body, headers={"x-signature": sig}).status_code == 202


def test_the_body_is_limited_and_calls_are_rate_limited_and_a_flow_without_a_webhook_has_no_token() -> None:
    with actions_rig() as r:
        r.publish("hook", webhook_flow())
        token = token_of(r, "hook")
        assert r.client.post(f"{HOOK}/{token}", content=b"x" * (256 * 1024 + 1)).status_code == 413
        codes = [r.client.post(f"{HOOK}/{token}", json={}).status_code for _ in range(62)]
        assert 429 in codes
        r.publish("plain", {"schema": 1, "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}], "edges": []})
        assert r.client.get(f"{F}/plain/webhook").status_code == 400


def test_on_a_protected_server_the_hook_needs_no_session_while_the_token_endpoints_need_flows_edit() -> None:
    import tests.flows_tasks_helpers as h

    from .flows_tasks_helpers import tasks_rig

    saved = h.PERMS
    h.PERMS = {"editor": ["flows:read", "flows:edit", "flows:publish"], "reader": ["flows:read"]}
    try:
        with tasks_rig() as r:
            r.make("hook", webhook_flow())
            assert r.api("post", "/hook/enable", "editor").status_code == 200
            assert r.api("get", "/hook/webhook", None).status_code == 401
            assert r.api("get", "/hook/webhook", "reader").status_code == 403
            assert r.api("post", "/hook/webhook/rotate", "reader").status_code == 403
            body = r.api("get", "/hook/webhook", "editor").json()
            assert sorted(body) == ["path", "signed", "token", "url"] and body["signed"] is False
            # the public call: no session, not behind the users plugin's gate
            assert r.client.post(f"{HOOK}/{body['token']}", json={"a": 1}).status_code == 202
            assert r.client.post(f"{HOOK}/{'f' * 64}", json={}).status_code == 404
            assert r.client.post(f"{HOOK}/short", json={}).status_code == 404
            # the versioned API stays closed to an anonymous caller
            assert r.client.get(f"{F}").status_code == 401
    finally:
        h.PERMS = saved


def test_the_signature_covers_the_raw_bytes_the_body_is_json_whatever_the_content_type_and_bad_or_empty_bodies_are_handled() -> None:
    with actions_rig() as r:
        r.publish("hook", webhook_flow(secret="{{ secrets.desk }}"))
        token = token_of(r, "hook")

        def sign(raw: bytes) -> dict:
            return {"x-signature": "sha256=" + hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()}

        def run_of(answer):
            assert answer.status_code == 202, answer.text
            return r.call(r.flows.service.wait_for_run(__import__("qodalis_server_flows").SYSTEM_CALLER, answer.json()["runId"], timeout_ms=10_000, poll_ms=20))

        spaced = b'{ "a" :   1,\n  "b": [ 1 , 2 ] }'
        run = run_of(r.client.post(f"{HOOK}/{token}", content=spaced, headers={**sign(spaced), "content-type": "text/plain"}))
        assert run["output"] == {"got": {"a": 1, "b": [1, 2]}}
        # a signature over a re-serialised body does not verify
        assert r.client.post(f"{HOOK}/{token}", content=spaced, headers=sign(json.dumps(json.loads(spaced), separators=(",", ":")).encode())).status_code == 401
        # not JSON: 400 and no run
        before = r.call(r.flows.service.runs(__import__("qodalis_server_flows").SYSTEM_CALLER, {"flow": "hook"}))["total"]
        bad = b"not json at all"
        answer = r.client.post(f"{HOOK}/{token}", content=bad, headers=sign(bad))
        assert answer.status_code == 400 and answer.json()["error"] == "invalid_json"
        assert r.call(r.flows.service.runs(__import__("qodalis_server_flows").SYSTEM_CALLER, {"flow": "hook"}))["total"] == before
        # empty body: a run with empty data
        run = run_of(r.client.post(f"{HOOK}/{token}", content=b"", headers=sign(b"")))
        assert run["output"] == {"got": {}}


def test_a_deeply_nested_body_is_400_invalid_json_never_500() -> None:
    with actions_rig() as r:
        r.publish("hook", webhook_flow())
        token = token_of(r, "hook")
        answer = r.client.post(f"{HOOK}/{token}", content=b"[" * 200_000)
        assert answer.status_code == 400 and answer.json()["error"] == "invalid_json"


def test_an_unknown_token_leaves_no_rate_limit_entry_and_its_body_is_never_read() -> None:
    with actions_rig() as r:
        r.publish("hook", webhook_flow())
        token_of(r, "hook")
        hooks = r.flows.webhooks
        for i in range(5):
            assert r.client.post(f"{HOOK}/{i:064x}", content=b"x" * (300 * 1024)).status_code == 404
        assert hooks._calls == {}


def test_the_rate_limit_map_is_swept_of_expired_entries() -> None:
    with actions_rig() as r:
        r.publish("hook", webhook_flow())
        hooks = r.flows.webhooks
        hooks._calls.update({f"old{i}": [0, 1] for i in range(50)})
        token = token_of(r, "hook")
        assert r.client.post(f"{HOOK}/{token}", json={}).status_code == 202
        assert list(hooks._calls) == [token]


def test_an_oversized_body_is_refused_without_reading_past_the_limit() -> None:
    import asyncio

    from qodalis_server_flows.bodies import read_limited

    class Fake:
        headers: dict = {}
        pulled = 0

        async def stream(self):
            for _ in range(1000):
                Fake.pulled += 1
                yield b"x" * 1024

    async def go() -> None:
        try:
            await read_limited(Fake(), 4096)
        except Exception as err:
            assert getattr(err, "status", None) == 413
        else:
            raise AssertionError("no 413")

    asyncio.run(go())
    assert Fake.pulled <= 6


def test_a_webhook_whose_secret_is_not_set_is_503_not_configured_with_no_detail_and_its_body_is_not_read() -> None:
    with actions_rig() as r:
        r.publish("hook", webhook_flow(secret="{{ secrets.not_set }}"))
        token = token_of(r, "hook")
        answer = r.client.post(f"{HOOK}/{token}", content=b"x" * (300 * 1024))
        assert answer.status_code == 503 and answer.json() == {"error": "not_configured", "message": "the webhook is not configured"}
