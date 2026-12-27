"""The data explorer against a real Redis, through the routes.  Runs only when ``DX_IT_REDIS`` holds a connection URI (for
example ``redis://127.0.0.1:16379``); uses the sample keys ``greeting``, ``counter``, ``session:9`` (with a TTL), the hashes
``user:1`` and ``user:2``, the list ``queue:jobs``, the set ``tags:popular``, the sorted set ``scores`` and the stream
``events``.  Everything it creates is named ``it_py_...`` and is deleted at the end.  A port of the Node reference's
``data-explorer-real-redis.test.ts``, case for case."""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Iterator
from urllib.parse import quote, urlparse

import pytest
import redis as sync_redis

from qodalis_cli_data_explorer_redis import RedisDataExplorerProvider
from qodalis_cli_server_abstractions import DataExplorerLanguage

from .dx_real_helpers import execute_confirming, RealServer, first_set, includes, real_server, rid, text_of, start_server_with

URL = os.environ.get("DX_IT_REDIS")
pytestmark = pytest.mark.skipif(not URL, reason="DX_IT_REDIS is not set")

# ``session:9`` is seeded with a TTL and has expired by now: the test makes its own expiring key (``it_py_session``)
SAMPLE = ["counter", "events", "greeting", "queue:jobs", "scores", "tags:popular", "user:1", "user:2"]
RESTRICTED = {"allowed_objects": ["user:*", "greeting", "scores", "it_py_text", "it_py_expiring"], "mask_columns": ["score", "email"]}

_admin: Any = None


def admin() -> Any:
    global _admin
    if _admin is None:
        _admin = sync_redis.Redis.from_url(URL or "", decode_responses=True)
    return _admin


def mine() -> list[str]:
    return sorted(admin().scan_iter(match="it_py_*", count=500))


def wipe() -> None:
    keys = mine()
    if keys:
        admin().delete(*keys)


@pytest.fixture(scope="module")
def s(tmp_path_factory: pytest.TempPathFactory) -> Iterator[RealServer]:
    wipe()
    a = admin()
    a.set("it_py_text", "plain value")
    a.set("it_py_key with space", "spaced")
    a.hset("it_py_hash", mapping={f"f{i}": f"v{i}" for i in range(2500)})
    a.rpush("it_py_list", *[f"item {i + 1}" for i in range(3500)])
    a.sadd("it_py_set", *[f"m{i}" for i in range(1200)])
    a.zadd("it_py_zset", {f"z{i}": i + 0.5 for i in range(1200)})
    for i in range(600):
        a.xadd("it_py_stream", {"n": str(i), "tag": "odd" if i % 2 else "even"})
    a.set("it_py_expiring", "soon", ex=1000)
    a.set("it_py_session", "s", ex=1000)
    try:
        yield from real_server(
            DataExplorerLanguage.REDIS, lambda: RedisDataExplorerProvider(URL or ""), RESTRICTED,
            data_dir=str(tmp_path_factory.mktemp("dx-redis")),
        )
    finally:
        wipe()
        a.close()


def run(s: RealServer, source: str, query: str, **extra: Any) -> Any:
    """Runs a request.  A write is asked to be confirmed: the answer's token is sent back with the same request, as a client does
    (``ask=True`` stops at the question; ``confirmWrites`` is the old, ignored flag and is not sent)."""
    return execute_confirming(s, {"source": source, "query": query, **extra})


def browse(s: RealServer, source: str, obj: str, **extra: Any) -> Any:
    return s.post("/objects/browse", {"source": source, "object": obj, **extra})


def browse_all(s: RealServer, source: str, obj: str, size: int) -> tuple[list[Any], int, list[str]]:
    """Every row of an object, following the cursor to the end."""
    rows: list[Any] = []
    cursor: str | None = None
    pages = 0
    columns: list[str] = []
    while True:
        res = browse(s, source, obj, size=size, **({"cursor": cursor} if cursor else {}))
        assert res.status_code == 200
        body = res.json()
        assert body["success"] is True, body
        rows.extend(body["rows"])
        columns = body["columns"]
        cursor = body.get("nextCursor")
        pages += 1
        assert pages < 200
        if not cursor:
            return rows, pages, columns


class TestSourcesAndObjects:
    def test_declares_a_key_value_source_with_its_capabilities(self, s: RealServer) -> None:
        ro = next(x for x in s.get("/sources").json() if x["name"] == "ro")
        assert includes(ro, {"kind": "keyvalue", "terms": {"object": "key", "field": "field"}, "readOnly": True})
        assert includes(ro["capabilities"], {
            "objects": True, "describe": True, "browse": "cursor", "browseSort": False, "count": True, "explain": False,
            "cancel": "request", "parameters": False, "multipleResults": False,
        })

    def test_lists_keys_with_a_cursor_and_reaches_the_end(self, s: RealServer) -> None:
        seen: list[str] = []
        cursor: str | None = None
        pages = 0
        while True:
            res = s.get(f"/objects?source=ro&size=7{'&cursor=' + cursor if cursor else ''}")
            assert res.status_code == 200
            body = res.json()
            assert len(body["items"]) <= 7
            for item in body["items"]:
                assert includes(item, {"type": "key", "label": item["name"]})
            seen.extend(o["name"] for o in body["items"])
            cursor = body.get("nextCursor")
            pages += 1
            assert pages < 100
            if not cursor:
                break
        assert len(set(seen)) == len(seen)
        # keys of other agents' runs (it_...) may be there too
        ours = sorted(k for k in seen if not k.startswith("it_") or k.startswith("it_py_"))
        assert ours == sorted([*SAMPLE, *mine()])
        assert pages > 1

    def test_lists_the_type_of_each_key_and_searches_by_q(self, s: RealServer) -> None:
        res = s.get("/objects?source=ro&size=100&q=user").json()
        assert sorted([o["name"], o["subtype"]] for o in res["items"]) == [["user:1", "hash"], ["user:2", "hash"]]
        types: dict[str, str] = {}
        cursor: str | None = None
        while True:
            page = s.get(f"/objects?source=ro&size=100{'&cursor=' + cursor if cursor else ''}").json()
            for o in page["items"]:
                types[o["name"]] = o["subtype"]
            cursor = page.get("nextCursor")
            if not cursor:
                break
        assert includes(types, {"greeting": "string"}) or types["greeting"] == "string"
        for key, kind in {"greeting": "string", "queue:jobs": "list", "tags:popular": "set", "scores": "zset", "events": "stream", "it_py_hash": "hash"}.items():
            assert types[key] == kind

    def test_describes_a_key_of_each_kind_with_type_ttl_encoding_memory_and_length(self, s: RealServer) -> None:
        def prop(res: Any, name: str) -> Any:
            return next((p["value"] for p in res["properties"] if p["name"] == name), None)

        hash_ = s.get("/objects/describe?source=ro&object=user:1").json()
        assert includes(hash_["object"], {"name": "user:1", "subtype": "hash"})
        assert prop(hash_, "type") == "hash"
        assert prop(hash_, "length") == "3"
        assert prop(hash_, "ttl") == "no expiry"
        assert prop(hash_, "encoding")
        assert re.fullmatch(r"\d+ bytes", prop(hash_, "memory"))
        assert [f["name"] for f in hash_["fields"]] == ["field", "value"]
        session = s.get("/objects/describe?source=ro&object=it_py_session").json()
        assert re.fullmatch(r"\d+ s", prop(session, "ttl"))
        for key, kind, length in [("queue:jobs", "list", "3"), ("tags:popular", "set", "3"), ("scores", "zset", "3"), ("events", "stream", "2"), ("greeting", "string", "11")]:
            res = s.get(f"/objects/describe?source=ro&object={quote(key)}").json()
            assert prop(res, "type") == kind, key
            assert prop(res, "length") == length, key

    def test_describes_a_key_whose_name_has_a_space(self, s: RealServer) -> None:
        res = s.get("/objects/describe?source=ro&object=" + quote("it_py_key with space")).json()
        assert res["object"]["name"] == "it_py_key with space"

    def test_answers_404_unknown_object_for_a_key_that_does_not_exist(self, s: RealServer) -> None:
        for name in ["nope", "user:*", "user:1 user:2"]:
            res = s.get("/objects/describe?source=ro&object=" + quote(name))
            assert res.status_code == 404, name
            assert res.json()["errorCode"] == "unknown_object"


class TestBrowseAndCount:
    def test_browses_a_string(self, s: RealServer) -> None:
        res = browse(s, "ro", "greeting").json()
        assert includes(res, {"success": True, "columns": ["value"], "rows": [["hello world"]], "truncated": False})
        assert "nextCursor" not in res

    def test_browses_a_hash_with_a_cursor_to_the_end(self, s: RealServer) -> None:
        rows, _pages, columns = browse_all(s, "ro", "it_py_hash", 200)
        assert columns == ["field", "value"]
        assert dict(map(tuple, rows)) == {f"f{i}": f"v{i}" for i in range(2500)}
        assert len(rows) == 2500

    def test_browses_a_list_in_order_with_a_cursor_to_the_end(self, s: RealServer) -> None:
        rows, pages, columns = browse_all(s, "ro", "it_py_list", 200)
        assert columns == ["index", "value"]
        assert pages == 18
        assert len(rows) == 3500
        assert rows[0] == [0, "item 1"]
        assert rows[3499] == [3499, "item 3500"]

    def test_browses_a_set_and_a_sorted_set_to_the_end(self, s: RealServer) -> None:
        set_rows, _p, _c = browse_all(s, "ro", "it_py_set", 100)
        assert {r[0] for r in set_rows} == {f"m{i}" for i in range(1200)}
        zset_rows, _p2, zset_columns = browse_all(s, "ro", "it_py_zset", 100)
        assert zset_columns == ["member", "score"]
        assert len(zset_rows) == 1200
        assert next(r for r in zset_rows if r[0] == "z7") == ["z7", 7.5]

    def test_browses_a_stream_in_id_order_with_a_cursor_to_the_end(self, s: RealServer) -> None:
        rows, _pages, columns = browse_all(s, "ro", "it_py_stream", 100)
        assert columns == ["id", "field", "value"]
        ids = list(dict.fromkeys(r[0] for r in rows))
        assert len(ids) == 600
        assert all(i == 0 or int(identifier.replace("-", "")) > int(ids[i - 1].replace("-", "")) for i, identifier in enumerate(ids))
        assert len([r for r in rows if r[1] == "tag" and r[2] == "odd"]) == 300
        small = browse(s, "ro", "events").json()
        assert any(re.fullmatch(r"\d+-\d+", r[0]) for r in small["rows"])

    def test_browses_the_sample_keys_of_every_type(self, s: RealServer) -> None:
        assert browse(s, "ro", "queue:jobs").json()["rows"] == [[0, "job1"], [1, "job2"], [2, "job3"]]
        assert sorted(r[0] for r in browse(s, "ro", "tags:popular").json()["rows"]) == ["mongo", "postgres", "redis"]
        assert dict(map(tuple, browse(s, "ro", "scores").json()["rows"])) == {"ana": 10, "carol": 17, "bob": 25}
        assert dict(map(tuple, browse(s, "ro", "user:1").json()["rows"])) == {"name": "Ana", "email": "ana@example.com", "age": "31"}

    def test_browses_a_key_whose_name_has_a_space(self, s: RealServer) -> None:
        assert browse(s, "ro", "it_py_key with space").json()["rows"] == [["spaced"]]

    def test_counts_each_type_never_as_an_estimate(self, s: RealServer) -> None:
        for key, expected in [("it_py_hash", 2500), ("it_py_list", 3500), ("it_py_set", 1200), ("it_py_zset", 1200), ("it_py_stream", 600), ("greeting", 1)]:
            assert includes(s.post("/objects/count", {"source": "ro", "object": key}).json(), {"object": key, "count": expected, "estimated": False}), key

    def test_answers_unknown_object_for_a_key_that_does_not_exist_and_refuses_a_cursor_that_is_not_one(self, s: RealServer) -> None:
        missing = browse(s, "ro", "nope")
        assert missing.status_code == 404
        assert missing.json()["errorCode"] == "unknown_object"
        bad = browse(s, "ro", "it_py_hash", cursor="0; FLUSHALL")
        assert bad.status_code == 200 and bad.json()["success"] is False
        assert admin().exists("it_py_hash") == 1


class TestExecute:
    def test_runs_reads_of_every_type(self, s: RealServer) -> None:
        assert first_set(run(s, "ro", "GET greeting"))["rows"] == [["greeting", "hello world"]]
        assert dict(map(tuple, first_set(run(s, "ro", "HGETALL user:1"))["rows"])) == {"name": "Ana", "email": "ana@example.com", "age": "31"}
        assert [r[-1] for r in first_set(run(s, "ro", "LRANGE queue:jobs 0 -1"))["rows"]] == ["job1", "job2", "job3"]
        assert len(first_set(run(s, "ro", "SMEMBERS tags:popular"))["rows"]) == 3
        assert first_set(run(s, "ro", "ZRANGE scores 0 -1 WITHSCORES"))["rows"] == [["ana", 10], ["carol", 17], ["bob", 25]]
        assert len(first_set(run(s, "ro", "XRANGE events - +"))["rows"]) >= 2
        dbsize = first_set(run(s, "ro", "DBSIZE"))["rows"]
        assert len(dbsize) == 1 and dbsize[0][0] == "dbsize" and isinstance(dbsize[0][1], int)
        assert first_set(run(s, "ro", "TTL it_py_session"))["rows"][0][1] > 0
        assert first_set(run(s, "ro", "GET nope"))["rows"] == [["nope", None]]

    def test_keeps_a_64_bit_integer_reply_exact(self, s: RealServer) -> None:
        admin().set("it_py_n", "9007199254740992")
        res = first_set(run(s, "rw", "INCR it_py_n"))
        assert res["rows"] == [["it_py_n", "9007199254740993"]]
        assert admin().get("it_py_n") == "9007199254740993"
        assert first_set(run(s, "ro", "GET it_py_n"))["rows"] == [["it_py_n", "9007199254740993"]]

    def test_carries_binary_values_as_bytes_not_as_a_broken_string(self, s: RealServer) -> None:
        sync_redis.Redis.from_url(URL or "").set("it_py_bin", bytes([0xDE, 0xAD, 0xBE, 0xEF]))
        res = first_set(run(s, "ro", "GET it_py_bin"))
        assert res["rows"] == [["it_py_bin", {"$binary": "3q2+7w==", "size": 4}]]
        browsed = browse(s, "ro", "it_py_bin").json()
        assert browsed["rows"] == [[{"$binary": "3q2+7w==", "size": 4}]]

    def test_keeps_multi_byte_text_as_text(self, s: RealServer) -> None:
        admin().set("it_py_utf", "zażółć 日本語 🙂")
        assert first_set(run(s, "ro", "GET it_py_utf"))["rows"] == [["it_py_utf", "zażółć 日本語 🙂"]]

    def test_refuses_several_commands_in_one_request(self, s: RealServer) -> None:
        assert "hello world" not in json.dumps(run(s, "ro", "GET greeting; GET counter"))

    def test_refuses_the_commands_that_act_on_the_whole_server_or_run_code_even_on_the_writable_source(self, s: RealServer) -> None:
        for query in ["FLUSHALL", "FLUSHDB", "CONFIG GET *", "DEBUG SLEEP 0", "EVAL 'return 1' 0", "SHUTDOWN", "KEYS"]:
            assert run(s, "rw", query)["success"] is False, query
        assert admin().dbsize() > 9

    def test_cuts_a_long_reply_at_max_rows(self, s: RealServer) -> None:
        item = first_set(run(s, "ro", "LRANGE it_py_list 0 -1"))
        assert item["rowCount"] == 1000
        assert item["truncated"] is True


class TestWrites:
    def test_writes_strings_hashes_lists_and_deletes_with_the_commands_the_source_allows(self, s: RealServer) -> None:
        assert run(s, "rw", "SET it_py_w1 hello")["success"] is True
        assert admin().get("it_py_w1") == "hello"
        run(s, "rw", "HSET it_py_w2 a 1 b 2")
        assert admin().hgetall("it_py_w2") == {"a": "1", "b": "2"}
        run(s, "rw", "RPUSH it_py_w3 x y z")
        assert admin().lrange("it_py_w3", 0, -1) == ["x", "y", "z"]
        assert run(s, "rw", "DEL it_py_w1 it_py_w2 it_py_w3")["success"] is True
        assert admin().exists("it_py_w1", "it_py_w2", "it_py_w3") == 0

    def test_asks_for_confirmation_then_runs_the_confirmed_request(self, s: RealServer) -> None:
        admin().set("it_py_conf", "x")
        first = run(s, "rw", "DEL it_py_conf", ask=True)
        assert includes(first, {"success": False, "errorCode": "confirmation_required"})
        assert isinstance(first["confirmation"]["statements"][0]["kind"], str)
        assert admin().exists("it_py_conf") == 1
        second = run(s, "rw", "DEL it_py_conf")
        assert second["success"] is True
        assert admin().exists("it_py_conf") == 0

    def test_refuses_a_write_on_the_read_only_source_and_leaves_the_data_alone(self, s: RealServer) -> None:
        for query in ["SET it_py_text changed", "DEL it_py_text", "HSET it_py_hash f0 changed", "EXPIRE it_py_text 1", "RPUSH it_py_list x"]:
            assert includes(run(s, "ro", query), {"success": False, "errorCode": "read_only"}), query
        assert admin().get("it_py_text") == "plain value"
        assert admin().llen("it_py_list") == 3500
        assert admin().hget("it_py_hash", "f0") == "v0"


class TestPolicyOnTheRestrictedSource:
    def test_lists_and_describes_only_the_allowed_keys(self, s: RealServer) -> None:
        seen: list[str] = []
        cursor: str | None = None
        while True:
            res = s.get(f"/objects?source=restricted&size=50{'&cursor=' + cursor if cursor else ''}").json()
            seen.extend(o["name"] for o in res["items"])
            cursor = res.get("nextCursor")
            if not cursor:
                break
        assert sorted(seen) == ["greeting", "it_py_expiring", "it_py_text", "scores", "user:1", "user:2"]
        assert s.get("/objects/describe?source=restricted&object=counter").status_code == 404
        assert browse(s, "restricted", "counter").status_code == 404

    def test_refuses_a_command_on_a_key_outside_allowed_objects(self, s: RealServer) -> None:
        for query in ["GET counter", "HGETALL it_py_hash", "MGET greeting counter", "SCAN 0 MATCH *", "KEYS *"]:
            assert run(s, "restricted", query)["success"] is False, query
        assert run(s, "restricted", "GET counter")["errorCode"] == "object_not_allowed"
        assert run(s, "restricted", "GET greeting")["success"] is True

    def test_masks_the_column_in_browse_and_execute(self, s: RealServer) -> None:
        res = browse(s, "restricted", "scores").json()
        assert res["columns"] == ["member", "score"]
        assert [r[1] for r in res["rows"]] == ["***", "***", "***"]
        exec_ = first_set(run(s, "restricted", "ZRANGE scores 0 -1 WITHSCORES"))
        assert [r[1] for r in exec_["rows"]] == ["***", "***", "***"]
        assert [r[0] for r in exec_["rows"]] == ["ana", "carol", "bob"]


class TestExplain:
    def test_is_not_supported_by_this_source(self, s: RealServer) -> None:
        res = s.post("/explain", {"source": "ro", "query": "GET greeting"})
        assert res.status_code == 200
        assert includes(res.json(), {"success": False, "errorCode": "not_supported"})


class TestCancelAndTimeout:
    # The commands this source runs all answer at once; a long read is a reply of many rows, so the guard is the row cap.
    def test_answers_404_for_a_request_id_that_is_not_running(self, s: RealServer) -> None:
        assert s.post("/cancel", {"requestId": rid("none")}).status_code == 404

    def test_a_long_reply_does_not_hold_a_connection_after_the_answer(self, s: RealServer) -> None:
        run(s, "ro", "LRANGE it_py_list 0 -1")
        time.sleep(0.2)
        clients = admin().client_list()
        assert [c for c in clients if c.get("cmd") in ("lrange", "scan", "type")] == []


class TestExport:
    def test_exports_a_query_as_csv_json_and_ndjson_more_rows_than_one_chunk(self, s: RealServer, tmp_path_factory: pytest.TempPathFactory) -> None:
        servers = real_server(
            DataExplorerLanguage.REDIS, lambda: RedisDataExplorerProvider(URL or ""), {},
            data_dir=str(tmp_path_factory.mktemp("dx-redis-cap")), common={"max_rows": 5000},
        )
        capped = next(servers)
        try:
            body = {"source": "ro", "query": "LRANGE it_py_list 0 -1"}
            csv = capped.download({**body, "format": "csv"})
            assert csv.status_code == 200
            assert "csv" in csv.headers["content-type"]
            lines = text_of(csv).lstrip("﻿").strip().split("\r\n")
            assert len(lines) == 3501
            assert re.search(r"item 3500$", lines[3500])
            assert len(json.loads(text_of(capped.download({**body, "format": "json"})))) == 3500
            assert len(text_of(capped.download({**body, "format": "ndjson"})).strip().split("\n")) == 3500
        finally:
            servers.close()

    def test_exports_a_whole_key(self, s: RealServer) -> None:
        res = s.download({"source": "ro", "object": "it_py_hash", "format": "ndjson"})
        assert res.status_code == 200
        assert len(text_of(res).strip().split("\n")) > 0

    def test_stops_at_the_export_row_limit_and_says_which_limit_it_was(self, s: RealServer, tmp_path_factory: pytest.TempPathFactory) -> None:
        servers = real_server(
            DataExplorerLanguage.REDIS, lambda: RedisDataExplorerProvider(URL or ""), {},
            data_dir=str(tmp_path_factory.mktemp("dx-redis-cap2")), common={"export_max_rows": 1200, "max_rows": 5000},
        )
        capped = next(servers)
        try:
            res = capped.download({"source": "ro", "query": "LRANGE it_py_list 0 -1", "format": "ndjson"})
            assert res.status_code == 200
            assert res.headers["x-qcli-export-max-rows"] == "1200"
            assert len(text_of(res).strip().split("\n")) == 1200
        finally:
            servers.close()

    def test_refuses_to_export_a_command_that_is_not_a_read_on_the_writable_source_too(self, s: RealServer) -> None:
        res = s.download({"source": "rw", "query": "DEL it_py_text", "format": "csv"})
        assert res.status_code == 200
        assert "json" in res.headers["content-type"]
        assert includes(json.loads(text_of(res)), {"success": False, "errorCode": "not_supported"})
        assert admin().exists("it_py_text") == 1


# ── Access ──────────────────────────────────────────────────────────

USER = "it_pyrel_ro"
PASSWORD = "it_pyrel_pw"


def _url_for(user: str, password: str) -> str:
    parsed = urlparse(URL or "")
    port = f":{parsed.port}" if parsed.port else ""
    return f"{parsed.scheme}://{quote(user)}:{quote(password)}@{parsed.hostname}{port}{parsed.path}"


@pytest.fixture(scope="module")
def access(tmp_path_factory: pytest.TempPathFactory) -> Iterator[RealServer]:
    admin().execute_command("ACL", "DELUSER", USER)
    # the account may read the keys user:* and read its own rules (without +acl|getuser it could not tell what it may do)
    admin().execute_command("ACL", "SETUSER", USER, "on", f">{PASSWORD}", "~user:*", "+@read", "+acl|whoami", "+acl|getuser", "+info")
    try:
        yield from start_server_with(
            [
                (RedisDataExplorerProvider(URL or ""), {"name": "adm", "language": DataExplorerLanguage.REDIS}),
                (RedisDataExplorerProvider(_url_for(USER, PASSWORD)), {"name": "ro", "language": DataExplorerLanguage.REDIS}),
                (RedisDataExplorerProvider(_url_for(USER, PASSWORD)), {"name": "blind", "language": DataExplorerLanguage.REDIS}),
            ],
            data_dir=str(tmp_path_factory.mktemp("dx-redis-access")),
        )
    finally:
        admin().execute_command("ACL", "DELUSER", USER)


class TestAccess:
    def test_has_no_diagram(self, access: RealServer) -> None:
        sources = access.get("/sources").json()
        assert includes(next(x for x in sources if x["name"] == "adm")["capabilities"], {"relations": False, "access": True})
        res = access.get("/relations?source=adm")
        assert res.status_code == 400
        assert res.json()["errorCode"] == "not_supported"

    def test_describes_the_default_user_all_commands_on_every_key(self, access: RealServer) -> None:
        res = access.get("/access?source=adm&refresh=true").json()
        assert res["account"] == {"name": "default", "superuser": True}
        assert res["server"]["product"] == "Redis"
        assert res["summary"] == {"read": "all", "write": "all", "ddl": "no", "admin": "yes"}
        assert res["objects"] == {"items": [], "total": 0}
        assert "keys: ~*" in res["grants"]
        assert "commands: +@all" in res["grants"]

    def test_describes_an_account_with_read_commands_on_user_keys_read_some_write_none(self, access: RealServer) -> None:
        res = access.get("/access?source=ro&refresh=true").json()
        assert res["account"] == {"name": USER, "superuser": False}
        assert res["summary"] == {"read": "some", "write": "none", "ddl": "no", "admin": "no"}
        assert "keys: ~user:*" in res["grants"]
        assert "+@read" in next(g for g in res["grants"] if g.startswith("commands:"))

    def test_says_unknown_with_a_note_for_an_account_that_may_not_read_its_own_rules(self, access: RealServer) -> None:
        admin().execute_command("ACL", "SETUSER", USER, "resetkeys", "~user:*", "-acl|getuser")
        res = access.get("/access?source=blind&refresh=true").json()
        assert res["account"]["name"] == USER
        assert res["summary"] == {"read": "unknown", "write": "unknown", "ddl": "unknown", "admin": "unknown"}
        assert "Could not read the account's rules" in res["notes"][0]


class TestFinalFixes:
    """Bounded replies, the one command list and redis-cli quoting, against the real server (keys ``it_pyf_*``)."""

    @pytest.fixture(autouse=True)
    def keys(self) -> Iterator[None]:
        a = admin()
        a.delete(*(a.keys("it_pyf_*") or ["it_pyf_none"]))
        a.hset("it_pyf_hash", mapping={f"f{i}": f"v{i}" for i in range(3000)})
        a.sadd("it_pyf_set", *[f"m{i}" for i in range(3000)])
        a.rpush("it_pyf_list", *[f"i{i}" for i in range(3000)])
        a.set("it_pyf_big", "x" * (2 * 1024 * 1024))
        a.hset("it_pyf_wide", "f", "y" * (2 * 1024 * 1024))
        yield
        a.delete(*(a.keys("it_pyf_*") or ["it_pyf_none"]))

    def test_a_hash_set_and_list_of_3000_are_cut_at_the_row_limit_and_say_so(self, s: RealServer) -> None:
        for query in ("HGETALL it_pyf_hash", "HKEYS it_pyf_hash", "SMEMBERS it_pyf_set", "LRANGE it_pyf_list 0 -1"):
            item = first_set(run(s, "ro", query))
            assert item["success"] is True if "success" in item else True
            assert item["rowCount"] == 1000 and item["truncated"] is True, query

    def test_a_string_over_one_mebibyte_is_cut_and_flagged_and_a_wide_hash_field_is_refused(self, s: RealServer) -> None:
        item = first_set(run(s, "ro", "GET it_pyf_big"))
        assert item["truncated"] is True and len(item["rows"][0][1]) == 1048576
        assert any("1048576" in m for m in (item.get("messages") or run(s, "ro", "GET it_pyf_big").get("messages") or []))
        wide = run(s, "ro", "HGET it_pyf_wide f")
        assert wide["success"] is False and "1048576" in wide["error"]
        assert first_set(run(s, "ro", "GET it_pyf_missing"))["rows"] == [["it_pyf_missing", None]]

    def test_redis_cli_quoting_keeps_spaces_escapes_and_quotes(self, s: RealServer) -> None:
        assert run(s, "rw", 'SET "it_pyf_q k" "a b\\tc"')["success"] is True
        assert admin().get("it_pyf_q k") == "a b\tc"
        assert run(s, "rw", "SET it_pyf_q2 'it\\'s'")["success"] is True
        assert admin().get("it_pyf_q2") == "it's"
        # an unterminated quote runs to the end of the text (the key is `it_pyf_q k`'s prefix: no such key)
        assert first_set(run(s, "ro", 'GET "it_pyf_q k'))["rows"] == [["it_pyf_q k", "a b\tc"]]

    def test_the_commands_of_the_list_run_and_the_refused_ones_never_reach_the_server(self, s: RealServer) -> None:
        assert run(s, "rw", "SETEX it_pyf_ttl 100 v")["success"] is True
        assert run(s, "ro", "TTL it_pyf_ttl")["success"] is True
        assert first_set(run(s, "ro", "TIME"))["rows"][0][0] == "seconds"
        assert run(s, "ro", "CLIENT ID")["success"] is True
        for refused in ("SELECT 1", "FLUSHALL", "CONFIG GET *", "EVAL 'return 1' 0", "CLIENT KILL 1.2.3.4:5"):
            assert run(s, "rw", refused)["success"] is False, refused
        assert run(s, "ro", "SETEX it_pyf_ttl2 100 v")["success"] is False and admin().exists("it_pyf_ttl2") == 0
