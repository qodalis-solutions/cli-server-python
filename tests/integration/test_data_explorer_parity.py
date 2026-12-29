"""The parity run of the data explorer: the request list ``2026-12-26-data-explorer-parity.json`` (spec folder of the web-cli
worktree, or the file named by ``DX_PARITY_LIST``) is run against every real database whose ``DX_IT_*`` variable is set,
through the routes, with the three standard sources (``ro``, ``rw``, ``restricted``).  The Node and .NET servers run the same
list; ``2026-12-26-data-explorer-parity-diff.js`` compares what each wrote.

Without ``DX_PARITY_OUT`` the test only asserts that every request succeeds or fails as the list says.  With it, the
normalised answers are written to that file (``{"<database>/<request id>": {"status", "body"}}``).
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlencode

import pytest

from qodalis_server_data_explorer_elasticsearch import ElasticsearchDataExplorerProvider
from qodalis_server_data_explorer_mongo import MongoDataExplorerProvider
from qodalis_server_data_explorer_mysql import MysqlDataExplorerProvider
from qodalis_server_data_explorer_postgres import PostgresDataExplorerProvider
from qodalis_server_data_explorer_redis import RedisDataExplorerProvider
from qodalis_server_abstractions import DataExplorerLanguage

from .dx_real_helpers import RealServer, real_server

DEFAULT_LIST = Path(__file__).resolve().parents[3] / "wt-dx-web-cli" / "docs" / "superpowers" / "specs" / "2026-12-26-data-explorer-parity.json"
LIST = Path(os.environ.get("DX_PARITY_LIST") or DEFAULT_LIST)
OUT = os.environ.get("DX_PARITY_OUT")
ALWAYS_DROPPED = {"executionTime"}
VARIABLES = ["DX_IT_POSTGRES", "DX_IT_MYSQL", "DX_IT_MONGO", "DX_IT_REDIS", "DX_IT_ELASTICSEARCH"]

pytestmark = pytest.mark.skipif(not LIST.exists() or not any(os.environ.get(v) for v in VARIABLES), reason="the parity list or every DX_IT_* variable is missing")

ANSWERS: dict[str, Any] = {}


def canon(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def normalise(status: int, body: Any, request: dict[str, Any]) -> dict[str, Any]:
    """The answer as the parity files hold it: volatile parts dropped, rows sorted when the database gives no order."""
    dropped = ALWAYS_DROPPED | set(request.get("ignoreKeys") or [])

    def walk(value: Any, key: str | None = None) -> Any:
        if isinstance(value, list):
            items = [walk(v) for v in value]
            return sorted(items, key=canon) if request.get("sortRows") and key in ("rows", "items") else items
        if isinstance(value, dict):
            return {k: walk(v, k) for k, v in value.items() if k not in dropped}
        # Elasticsearch's own text of an answer holds the time it took
        return re.sub(r'"took":\d+', '"took":0', value) if isinstance(value, str) else value

    result = walk(body)
    if isinstance(result, dict):
        if request.get("ignoreError") and "error" in result:
            result["error"] = "<error>"
        if result.get("estimated") is True:
            result.pop("count", None)
            result.pop("total", None)
        if request.get("pick"):
            result = {k: result[k] for k in request["pick"] if k in result}
    return {"status": status, "body": result}


def _json_of(res: Any) -> Any:
    try:
        return res.json()
    except ValueError:
        return None


def send(s: RealServer, r: dict[str, Any]) -> tuple[int, Any]:
    if r["method"] == "GET":
        res = s.get(f"{r['route']}?{urlencode({k: str(v) for k, v in (r.get('query') or {}).items()})}")
    else:
        res = s.post(r["route"], r.get("body") or {})
        # A write is asked about first: the person's agreement is the second call with the token of the first answer
        if r["route"] == "/execute" and (r.get("body") or {}).get("confirmationToken") is None:
            asked = _json_of(res)
            if isinstance(asked, dict) and asked.get("errorCode") == "confirmation_required" and (asked.get("confirmation") or {}).get("token"):
                res = s.post(r["route"], {**(r.get("body") or {}), "confirmationToken": asked["confirmation"]["token"]})
    try:
        body = res.json()
    except ValueError:
        body = None
    return res.status_code, body


def _ok(status: int, body: Any) -> bool:
    return bool(body.get("success")) if isinstance(body, dict) and "success" in body else status < 400


def run_list(database: str, variable: str, make: Callable[[str], Any], language: DataExplorerLanguage, restricted: dict[str, Any], tmp: str, dialect: str | None = None,
             seed: Callable[[str, Any], Callable[[], None]] | None = None) -> None:
    url = os.environ[variable]
    spec = json.loads(LIST.read_text(encoding="utf-8"))["databases"][database]
    servers = real_server(language, lambda: make(url), restricted, data_dir=tmp, dialect=dialect)
    s = next(servers)
    cleanup = None
    problems: list[str] = []
    try:
        if seed:
            cleanup = seed(url, spec.get("seed"))
        for r in spec["setup"]:
            status, body = send(s, r)
            if not r.get("expectAny"):
                assert _ok(status, body), f"{database} setup {r.get('body', {}).get('query')}: {body}"
        for r in spec["requests"]:
            status, body = send(s, r)
            where = f"{database}/{r['id']}"
            if r.get("setup"):
                if not r.get("expectAny"):
                    assert _ok(status, body), f"{where}: {str(body)[:300]}"
                continue
            # The answer is recorded before it is judged, so the parity files hold it even when the list's expectation fails
            ANSWERS[where] = normalise(status, body, r)
            shown = str(body)[:300]
            if status != r.get("expectStatus", 200):
                problems.append(f"{where}: status {status} {shown}")
            if r["route"] == "/execute" and body.get("success") is not r.get("expectSuccess", True):
                problems.append(f"{where}: {shown}")
            elif r["route"] != "/execute" and "expectSuccess" in r and isinstance(body, dict) and "success" in body and body["success"] is not r["expectSuccess"]:
                problems.append(where)
    finally:
        for r in spec["teardown"]:
            try:
                send(s, r)
            except Exception:  # noqa: BLE001
                pass
        if cleanup:
            try:
                cleanup()
            except Exception:  # noqa: BLE001
                pass
        servers.close()
    assert not problems, "\n".join(problems)


@pytest.fixture(scope="module", autouse=True)
def write_answers() -> Any:
    yield
    if OUT:
        Path(OUT).parent.mkdir(parents=True, exist_ok=True)
        Path(OUT).write_text(json.dumps(ANSWERS, indent=1, ensure_ascii=False), encoding="utf-8")


@pytest.mark.skipif(not os.environ.get("DX_IT_POSTGRES"), reason="DX_IT_POSTGRES is not set")
def test_postgres(tmp_path: Path) -> None:
    run_list("postgres", "DX_IT_POSTGRES", lambda u: PostgresDataExplorerProvider(u), DataExplorerLanguage.SQL,
             {"allowed_objects": ["it_par_items"], "mask_columns": ["label"]}, str(tmp_path), dialect="postgres")


@pytest.mark.skipif(not os.environ.get("DX_IT_MYSQL"), reason="DX_IT_MYSQL is not set")
def test_mysql(tmp_path: Path) -> None:
    run_list("mysql", "DX_IT_MYSQL", lambda u: MysqlDataExplorerProvider(u), DataExplorerLanguage.SQL,
             {"allowed_objects": ["it_par_items"], "mask_columns": ["label"]}, str(tmp_path), dialect="mysql")


@pytest.mark.skipif(not os.environ.get("DX_IT_MONGO"), reason="DX_IT_MONGO is not set")
def test_mongo(tmp_path: Path) -> None:
    from bson import json_util
    from pymongo import MongoClient

    def seed(url: str, spec: Any) -> Callable[[], None]:
        client: Any = MongoClient(url)
        collection = client["demo"][spec["collection"]]
        collection.drop()
        collection.insert_many([json_util.loads(json.dumps(d)) for d in spec["documents"]])

        def cleanup() -> None:
            collection.drop()
            client.close()

        return cleanup

    run_list("mongo", "DX_IT_MONGO", lambda u: MongoDataExplorerProvider(u, "demo"), DataExplorerLanguage.JSON,
             {"allowed_objects": ["it_par_docs"], "mask_columns": ["name"]}, str(tmp_path), seed=seed)


@pytest.mark.skipif(not os.environ.get("DX_IT_REDIS"), reason="DX_IT_REDIS is not set")
def test_redis(tmp_path: Path) -> None:
    import redis as sync_redis

    def seed(url: str, commands: Any) -> Callable[[], None]:
        client: Any = sync_redis.Redis.from_url(url)

        def wipe() -> None:
            keys = client.keys("it_par_*")
            if keys:
                client.delete(*keys)

        wipe()
        for command in commands:
            client.execute_command(*[bytes.fromhex(a["$hex"]) if isinstance(a, dict) else str(a) for a in command])

        def cleanup() -> None:
            wipe()
            client.close()

        return cleanup

    run_list("redis", "DX_IT_REDIS", lambda u: RedisDataExplorerProvider(u), DataExplorerLanguage.REDIS,
             {"allowed_objects": ["it_par_*"], "mask_columns": ["score"]}, str(tmp_path), seed=seed)


@pytest.mark.skipif(not os.environ.get("DX_IT_ELASTICSEARCH"), reason="DX_IT_ELASTICSEARCH is not set")
def test_elasticsearch(tmp_path: Path) -> None:
    import httpx

    def seed(url: str, requests: Any) -> Callable[[], None]:
        # Plain HTTP with the exact body text (the explorer parses and prints a body, which would change `1.0`)
        def call(request: dict[str, Any]) -> None:
            res = httpx.request(request["method"], url + request["path"], content=request.get("body"), headers={"content-type": "application/json"})
            if res.status_code >= 400 and not request.get("ignoreFailure"):
                raise AssertionError(f"{request['method']} {request['path']}: {res.status_code} {res.text}")

        for request in requests:
            call(request)
        return lambda: call({"method": "DELETE", "path": "/it_par_idx", "ignoreFailure": True})

    run_list("elasticsearch", "DX_IT_ELASTICSEARCH", lambda u: ElasticsearchDataExplorerProvider(u), DataExplorerLanguage.ELASTICSEARCH,
             {"allowed_objects": ["it_par_*"], "mask_columns": ["name"]}, str(tmp_path), seed=seed)


# What the relations and access requests of the list must have answered (the list holds them for every database that has them)
RELATIONS_AND_ACCESS = {
    "DX_IT_POSTGRES": ("postgres", ["relations", "relations-restricted", "relations-narrowed", "access", "access-writable", "access-restricted"]),
    "DX_IT_MYSQL": ("mysql", ["relations", "relations-restricted", "relations-narrowed", "access", "access-writable", "access-restricted"]),
    "DX_IT_MONGO": ("mongo", ["relations-not-supported", "access", "access-restricted"]),
    "DX_IT_REDIS": ("redis", ["relations-not-supported", "access", "access-restricted"]),
    "DX_IT_ELASTICSEARCH": ("elasticsearch", ["relations-not-supported", "access", "access-restricted"]),
}


@pytest.mark.parametrize("variable", sorted(RELATIONS_AND_ACCESS))
def test_the_run_answered_the_relations_and_access_requests(variable: str) -> None:
    """The routes answer what the contract says on every database: a diagram of the relational ones, ``not_supported`` for the others,
    the account report everywhere, and the restricted source sees only its allowed objects."""
    if not os.environ.get(variable):
        pytest.skip(f"{variable} is not set")
    database, ids = RELATIONS_AND_ACCESS[variable]
    for request_id in ids:
        answer = ANSWERS.get(f"{database}/{request_id}")
        assert answer is not None, f"{database}/{request_id} was not run"
        assert answer["status"] == (400 if request_id == "relations-not-supported" else 200), (request_id, answer)
    if database in ("postgres", "mysql"):
        relations = ANSWERS[f"{database}/relations"]["body"]
        pair = next(r for r in relations["relations"] if r["from"]["object"] == "it_par_fk_child" and r["to"]["object"] == "it_par_fk_parent")
        assert pair["from"]["fields"] == ["pa", "pb"] and pair["onDelete"] == "cascade" and pair["onUpdate"] == "set null"
        restricted = ANSWERS[f"{database}/relations-restricted"]["body"]
        assert [o["name"] for o in restricted["objects"]] == ["it_par_items"]
        assert ANSWERS[f"{database}/relations-narrowed"]["body"]["truncated"] is True
    assert ANSWERS[f"{database}/access"]["body"]["server"]["product"]
    assert "version" not in ANSWERS[f"{database}/access"]["body"]["server"]
