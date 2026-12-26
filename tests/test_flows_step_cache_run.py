"""The step result cache in a real run (contract 35.6): hit, miss, key from the run, invalidation on publish/disable/delete, debug run, ``cache.invalidate``."""

from __future__ import annotations

import functools
import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Iterator

from qodalis_cli_flows.controller import FLOWS_PERMISSION_ENTRIES
from qodalis_cli_flows.plugin import settings as flows_settings
from qodalis_cli_server_abstractions import guarded_fetch
from qodalis_cli_server_abstractions.cache import CACHE_MISS

from .flows_api_helpers import V1, Rig, rig


class _Handler(BaseHTTPRequestHandler):
    calls = 0

    def do_GET(self) -> None:  # noqa: N802
        type(self).calls += 1
        body = json.dumps({"path": self.path, "n": type(self).calls}).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a: Any) -> None: ...


class T:
    def __init__(self, r: Rig, handler: Any, port: int) -> None:
        self.r, self.handler, self.port = r, handler, port

    @property
    def calls(self) -> int:
        return self.handler.calls

    def definition(self, **extra: Any) -> dict:
        return {
            "schema": 1, "permissions": ["http:request"],
            "nodes": [
                {"id": "trigger", "type": "trigger.manual", "config": {}},
                {"id": "get", "type": "action.http", "config": {"url": f"http://127.0.0.1:{self.port}/rate/{{{{ trigger.input.code }}}}", "cache": {"key": "{{ trigger.input.code }}", "ttlSeconds": 60}, **extra}},
                {"id": "done", "type": "control.end", "config": {"output": "{{ steps.get.output }}"}},
            ],
            "edges": [{"id": "e1", "from": "trigger", "to": "get", "port": "out"}, {"id": "e2", "from": "get", "to": "done", "port": "out"}],
        }

    def publish(self, **extra: Any) -> None:
        assert self.r.api("post", "", body={"name": "rates", "definition": self.definition(**extra)}).status_code == 201
        assert self.r.api("post", "/rates/publish", body={}).status_code < 300

    def run(self, code: str, **extra: Any) -> dict:
        return self.r.finished(self.r.api("post", "/rates/run", body={"input": {"code": code}, **extra}).json()["runId"])


@contextmanager
def target(cache_namespaces: list | None = None) -> Iterator[T]:
    handler = type("H", (_Handler,), {"calls": 0})
    server = HTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    local = functools.partial(guarded_fetch, allow_private=True)
    try:
        with rig(configure=lambda b: b.set_http_client(local).set_settings(lambda: {"cacheNamespaces": cache_namespaces or []})) as r:
            yield T(r, handler, server.server_address[1])
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_the_second_run_with_the_same_key_does_not_call_another_key_does_the_output_says_cached_true():
    with target() as t:
        t.publish()
        first = t.run("EUR")
        assert first["status"] == "completed" and first["output"]["body"]["n"] == 1 and "cached" not in first["output"]
        second = t.run("EUR")
        assert second["output"]["body"]["n"] == 1 and second["output"]["cached"] is True
        assert t.calls == 1
        assert t.run("SEK")["output"]["body"]["n"] == 2 and t.calls == 2
        stats = t.r.client.get(f"{V1}/cache/stats").json()
        assert next(n for n in stats["namespaces"] if n["name"] == "flows.steps")["entries"] == 2


def test_publishing_again_disabling_and_deleting_the_flow_drop_its_entries():
    with target() as t:
        t.publish()
        t.run("EUR")
        draft = t.r.api("get", "/rates").json()
        t.r.api("put", "/rates", body={"expectedRevision": draft["draftRevision"], "definition": t.definition(headers={"x-v": "2"})})
        assert t.r.api("post", "/rates/publish", body={}).status_code < 300
        assert "cached" not in t.run("EUR")["output"] and t.calls == 2
        t.r.api("post", "/rates/enable", body={})
        t.r.api("post", "/rates/disable", body={})
        assert "cached" not in t.run("EUR")["output"] and t.calls == 3
        t.r.api("delete", "/rates")
        assert t.r.client.get(f"{V1}/cache/keys", params={"namespace": "flows.steps"}).json()["total"] == 0


def test_a_debug_run_reads_from_the_cache_the_trace_says_from_cache_and_never_stores():
    with target() as t:
        t.publish()
        assert t.run("EUR", debug=True)["status"] == "completed" and t.calls == 1
        # nothing was stored by the debug run
        assert "cached" not in t.run("EUR")["output"] and t.calls == 2
        hit = t.run("EUR", debug=True)
        assert t.calls == 2 and hit["output"]["cached"] is True
        assert "from cache" in json.dumps(t.r.api("get", f"/runs/{hit['id']}/steps").json())


def test_a_result_that_fails_is_not_stored():
    with target() as t:
        t.publish(expectStatus=[404])
        assert t.run("EUR")["status"] == "failed"
        assert t.run("EUR")["status"] == "failed"
        assert t.calls == 2


def invalidate_flow(config: dict, permissions: list | None = None) -> dict:
    return {
        "schema": 1, "permissions": ["flows:cache"] if permissions is None else permissions,
        "nodes": [{"id": "trigger", "type": "trigger.manual", "config": {}}, {"id": "drop", "type": "cache.invalidate", "config": config},
                  {"id": "done", "type": "control.end", "config": {"output": "{{ steps.drop.output }}"}}],
        "edges": [{"id": "e1", "from": "trigger", "to": "drop", "port": "out"}, {"id": "e2", "from": "drop", "to": "done", "port": "out"}],
    }


def test_cache_invalidate_deletes_entries_by_tag_in_a_namespace_of_the_option_and_refuses_another_at_validation():
    from qodalis_cli_server_abstractions.cache import CliCacheOptions

    with target(["content"]) as t:
        r = t.r
        content = r.cli.cache.namespace("content")
        r.client.portal.call(content.set, "a", 1, CliCacheOptions(tags=["articles"]))
        r.client.portal.call(content.set, "b", 2)
        assert r.api("post", "", body={"name": "drop", "definition": invalidate_flow({"namespace": "content", "tags": ["articles"]})}).status_code == 201
        published = r.api("post", "/drop/publish", body={})
        assert published.status_code < 300, published.text
        done = r.finished(r.api("post", "/drop/run", body={}).json()["runId"])
        assert done["status"] == "completed" and done["output"] == {"namespace": "content", "deleted": 1}
        assert r.client.portal.call(content.get, "a") is CACHE_MISS
        assert r.client.portal.call(content.get, "b") == 2
        refused = r.api("post", "", body={"name": "bad", "definition": invalidate_flow({"namespace": "users", "tags": ["x"]})})
        assert refused.status_code in (201, 400)
        assert "namespace" in json.dumps(r.api("post", "/bad/validate", body={}).json())


def test_cache_invalidate_needs_flows_cache_granted_by_the_flow_is_in_the_permission_catalog_the_option_is_a_setting():
    with target() as t:
        r = t.r
        r.api("post", "", body={"name": "drop", "definition": invalidate_flow({"namespace": "flows.steps", "tags": ["flow:x"]}, [])})
        published = r.api("post", "/drop/publish", body={})
        assert published.status_code == 400 and "flows:cache" in json.dumps(published.json())
    assert next(p for p in FLOWS_PERMISSION_ENTRIES if p["name"] == "flows:cache")["group"] == "Flows"
    found = next(s for s in flows_settings() if s.key == "cacheNamespaces")
    assert found.type == "string[]" and found.default == []


def test_the_key_of_the_step_cache_never_shows_on_the_keys_list_the_entry_route_the_command_the_stats_or_a_run_clearing_everything_is_harmless():
    import base64
    from urllib.parse import quote

    from .command_helpers import run_command

    with target() as t:
        r = t.r
        assert r.api("post", "", body={"name": "rates", "definition": t.definition()}).status_code == 201
        assert r.api("post", "/rates/publish", body={}).status_code < 300
        first = t.run("EUR")
        secret = r.client.portal.call(r.cli.cache.get, "flows.steps-key:key")
        assert len(base64.b64decode(secret, validate=True)) == 32
        listing = r.client.get(f"{V1}/cache/keys", params={"namespace": "flows.steps-key"}).json()
        assert len(listing["items"]) == 1
        assert listing["items"][0]["key"] == "flows.steps-key:key" and listing["items"][0]["private"] is True
        entry = r.client.get(f"{V1}/cache/entry", params={"key": "flows.steps-key:key"}).json()
        assert entry["key"] == "flows.steps-key:key" and entry["private"] is True and entry["value"] == ""
        everything = "\n".join([
            json.dumps(listing), json.dumps(entry), json.dumps(r.client.get(f"{V1}/cache/stats").json()),
            json.dumps(r.client.get(f"{V1}/cache/keys", params={"namespace": "flows.steps"}).json()),
            json.dumps(run_command(r.client, r.cli, "cache get flows.steps-key:key").body),
            json.dumps(first), json.dumps(r.api("get", f"/runs/{first['id']}/steps").json()), json.dumps(r.api("get", "/rates").json()),
        ])
        assert secret not in everything and quote(secret, safe="") not in everything
        # "Clear everything" removes the key entry with the results: the process keeps its copy, and the next run just calls and stores again
        cleared = r.client.post(f"{V1}/cache/clear", json={"all": True})
        assert cleared.status_code == 200 and cleared.json()["deleted"] >= 2
        assert r.client.portal.call(r.cli.cache.get, "flows.steps-key:key") is CACHE_MISS
        assert "cached" not in t.run("EUR")["output"]
        assert t.run("EUR")["output"]["cached"] is True
        assert t.calls == 2


def test_a_cache_invalidated_for_the_key_namespace_reaches_the_plugin_through_the_bus_and_it_makes_a_new_key():
    import time

    with target() as t:
        r = t.r
        assert r.api("post", "", body={"name": "rates", "definition": t.definition()}).status_code == 201
        assert r.api("post", "/rates/publish", body={}).status_code < 300
        t.run("EUR")
        before = r.client.portal.call(r.cli.cache.get, "flows.steps-key:key")
        r.client.portal.call(r.cli.cache.delete_by_prefix, "flows.steps-key:")
        r.client.portal.call(r.cli.event_bus.publish, "cache:invalidated", {"origin": "another-copy", "namespace": "flows.steps-key", "all": True})
        after = CACHE_MISS
        for _ in range(100):
            if after is not CACHE_MISS:
                break
            t.run("EUR")
            time.sleep(0.01)
            after = r.client.portal.call(r.cli.cache.get, "flows.steps-key:key")
        assert after is not CACHE_MISS and after != before
        # the first run after the loss called again: the old result is never hit
        assert t.calls == 2
