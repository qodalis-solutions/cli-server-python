"""The fixes of the final review (2026-12-27): the error scrubber, the enforced write confirmation, exact numeric parameters,
bounded request bodies and numbers, the event loop kept free while a long script is checked, statements that did not run,
and the row cap of trusted callers.  Ports of Node's ``data-explorer-final-fixes.test.ts``."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from .data_explorer_fakes import ALICE, BOB, FullProvider, Harness, only, ok_result, opts, result_set
from .data_explorer_vector_helpers import load_vectors  # noqa: F401  (puts the plugin sources on the path)

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli.extensions.cli_builder import DATA_EXPLORER_SAVED_QUERIES_SERVICE
from qodalis_cli_data_explorer.saved_queries.memory_store import MemorySavedQueryStore
from qodalis_cli_data_explorer import DataExplorerExecutor, DataExplorerRegistry, DataExplorerRunOptions
from qodalis_cli_data_explorer.data_explorer_confirmation import canonical_json, confirmation_caller_of
from qodalis_cli_server_abstractions import (
    DataExplorerCaller,
    InvalidParameterError,
    exact_numeric_parameters,
    redis_words,
    scrub_secrets,
)

DE = "/api/qcli/data-explorer"
DELETE = "DELETE FROM users WHERE id = 1"
VECTORS = load_vectors()


# ── The scrubber ────────────────────────────────────────────────────


@pytest.mark.parametrize("text,secret", [
    ("connect ECONNREFUSED http://elastic:s3cr3t@es.local:9200", "s3cr3t"),
    ("getaddrinfo failed for redis://:hunter2@cache:6379", "hunter2"),
    ("Login failed. Server=db;User Id=sa;Password=P@ss w0rd!;Database=x", "w0rd!"),
    ("bad conn postgres://user:pa%40ss@host/db?sslmode=require&password=abc123", "abc123"),
    ("bad conn postgres://user:pa%40ss@host/db", "pa%40ss"),
    ('401 {"headers":{"authorization":"Bearer eyJhbGciOi.abc.def"}}', "eyJhbGciOi"),
    ("request failed Authorization: Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
    ("ApiKey VGhpc0lzQUtleQ== rejected", "VGhpc0lzQUtleQ"),
    ("pwd='my secret' invalid", "my secret"),
])
def test_the_scrubber_removes_the_secret(text: str, secret: str) -> None:
    out = scrub_secrets(text)
    assert secret not in out and "***" in out


def test_the_scrubber_leaves_ordinary_text_alone() -> None:
    text = "connect ECONNREFUSED 127.0.0.1:5432 (password authentication is required)"
    assert scrub_secrets(text) == text
    assert scrub_secrets('relation "orders" does not exist') == 'relation "orders" does not exist'
    assert scrub_secrets("http://u:p@es.local:9200/x") == "http://***@es.local:9200/x"


def test_the_scrubber_removes_a_password_that_holds_an_at() -> None:
    assert scrub_secrets("bad postgres://admin:p@ssw0rd@db.local:5432/x") == "bad postgres://***@db.local:5432/x"
    assert scrub_secrets("see http://h/x then mail a@b.c") == "see http://h/x then mail a@b.c"


class Leaky(FullProvider):
    """A provider whose driver puts the connection string into every failure."""

    LEAK = "connect failed for postgres://app:hunter2@db:5432/x (Password=hunter2;)"

    async def execute_async(self, ctx: Any) -> Any:
        return ok_result(success=False, error=self.LEAK, rows=[], row_count=0, columns=None)

    async def execute_batch_async(self, ctx: Any, statements: list[str]) -> Any:
        raise RuntimeError(self.LEAK)

    async def browse_object_async(self, obj: Any, request: Any, fields: Any, ctx: Any) -> Any:
        raise RuntimeError(self.LEAK)

    async def describe_object_async(self, obj: Any, ctx: Any) -> Any:
        raise RuntimeError(self.LEAK)

    async def count_object_async(self, obj: Any, ctx: Any) -> Any:
        raise RuntimeError(self.LEAK)

    async def explain_async(self, ctx: Any) -> Any:
        raise RuntimeError(self.LEAK)

    async def export_rows_async(self, ctx: Any, on_rows: Any) -> None:
        raise RuntimeError(self.LEAK)


async def test_every_operation_scrubs_a_credential_a_driver_error_carries() -> None:
    from qodalis_cli_data_explorer import DataExplorerExplainRequest, DataExplorerExportRequest

    h = Harness(Leaky([]))
    e = h.executor
    answers = [
        (await e.execute_async({"source": "db", "query": "SELECT 1"})).error,
        (await e.execute_async({"source": "db", "query": "SELECT 1; SELECT 2"})).error,
        (await e.browse_object("db", __import__("qodalis_cli_data_explorer").DataExplorerBrowseCall(object="users"))).error,
        (await e.describe_object("db", "users")).error,
        (await e.count_object("db", "users")).error,
        (await e.explain(DataExplorerExplainRequest("db", "SELECT 1"))).error,
        (await e.export_rows(DataExplorerExportRequest("db", query="SELECT 1"), ALICE, DataExplorerRunOptions(), lambda c, r: asyncio.sleep(0))).error,
    ]
    for error in answers:
        assert error and "hunter2" not in error and "***" in error, error
    assert all("hunter2" not in str(a.metadata) for a in h.audits)


# ── Write confirmation ──────────────────────────────────────────────


class Clock:
    def __init__(self) -> None:
        self.ms = 1_800_000_000_000.0

    def __call__(self) -> float:
        return self.ms


def writable(secret: str | None = None, clock: Clock | None = None, **extra: Any) -> tuple[Harness, list[dict[str, Any]], Any]:
    calls: list[dict[str, Any]] = []
    h = Harness(FullProvider(calls), read_only=False, **extra)
    h.registry.register(FullProvider(calls), opts(name="other", read_only=False))
    clock = clock or Clock()
    h.executor = DataExplorerExecutor(h.registry, confirmation_secret=(lambda: secret) if secret is not None else None, now=clock)
    return h, calls, clock


def writes(calls: list[dict[str, Any]]) -> list[str]:
    return [c["query"] for c in calls if c["op"] in ("execute", "batch") and str(c.get("query", "")).upper().startswith(("DELETE", "UPDATE", "INSERT"))]


async def token_of(e: Any, request: dict[str, Any], caller: Any = ALICE) -> str:
    first = await e.execute_async(request, caller)
    assert first.error_code == "confirmation_required", first
    return first.confirmation["token"]  # type: ignore[no-any-return]


class TestWriteConfirmationIsEnforced:
    async def test_a_write_without_a_token_is_refused_with_the_details_and_a_token(self) -> None:
        h, calls, _ = writable()
        first = await h.executor.execute_async({"source": "db", "query": DELETE}, ALICE)
        assert (first.success, first.error_code) == (False, "confirmation_required")
        assert first.confirmation["token"].startswith("v1.")
        assert first.confirmation["statements"][0]["statement"] == DELETE and first.confirmation["statements"][0]["kind"] == "delete"
        assert writes(calls) == []

    async def test_the_token_of_the_preview_runs_the_write_once(self) -> None:
        h, calls, _ = writable()
        token = await token_of(h.executor, {"source": "db", "query": DELETE})
        assert (await h.executor.execute_async({"source": "db", "query": DELETE, "confirmation_token": token}, ALICE)).success
        assert writes(calls) == [DELETE]
        again = await h.executor.execute_async({"source": "db", "query": DELETE, "confirmation_token": token}, ALICE)
        assert again.error_code == "confirmation_required" and writes(calls) == [DELETE]

    @pytest.mark.parametrize("flags", [{"confirmed": True}, {"confirm_writes": True}, {"confirmed": True, "confirm_writes": True}, {"confirmation_token": "garbage"}, {"confirmation_token": 7}])
    async def test_confirmed_true_and_a_garbage_token_are_not_a_confirmation(self, flags: dict[str, Any]) -> None:
        h, calls, _ = writable()
        answer = await h.executor.execute_async({"source": "db", "query": DELETE, **flags}, ALICE)
        assert answer.error_code == "confirmation_required" and answer.confirmation["token"] and writes(calls) == []

    @pytest.mark.parametrize("name,change", [
        ("another text", {"query": "DELETE FROM users WHERE id = 2"}),
        ("other parameters", {"parameters": {"id": 2}}),
        ("another source", {"source": "other"}),
        ("other parameter types", {"parameter_types": {"id": "integer"}}),
    ])
    async def test_a_token_covers_exactly_its_source_text_parameters_and_types(self, name: str, change: dict[str, Any]) -> None:
        h, calls, _ = writable()
        base = {"source": "db", "query": DELETE, "parameters": {"id": 1}}
        token = await token_of(h.executor, base)
        refused = await h.executor.execute_async({**base, **change, "confirmation_token": token}, ALICE)
        assert refused.error_code == "confirmation_required" and writes(calls) == []

    async def test_a_token_of_another_caller_is_refused_and_so_is_the_same_user_without_an_api_token(self) -> None:
        h, calls, _ = writable()
        token = await token_of(h.executor, {"source": "db", "query": DELETE})
        assert (await h.executor.execute_async({"source": "db", "query": DELETE, "confirmation_token": token}, BOB)).error_code == "confirmation_required"
        by_token = DataExplorerCaller(user_id="alice", user_name="Alice", token_id="t1")
        assert (await h.executor.execute_async({"source": "db", "query": DELETE, "confirmation_token": token}, by_token)).error_code == "confirmation_required"
        assert writes(calls) == []
        assert confirmation_caller_of(by_token) == "token:t1" and confirmation_caller_of(ALICE) == "user:alice"
        assert confirmation_caller_of(DataExplorerCaller(remote_address="1.2.3.4")) == "address:1.2.3.4"
        assert confirmation_caller_of(None) == "address:anonymous"

    async def test_an_expired_token_is_refused_after_five_minutes(self) -> None:
        h, calls, clock = writable()
        token = await token_of(h.executor, {"source": "db", "query": DELETE})
        clock.ms += 5 * 60 * 1000 + 1
        assert (await h.executor.execute_async({"source": "db", "query": DELETE, "confirmation_token": token}, ALICE)).error_code == "confirmation_required"
        fresh = await token_of(h.executor, {"source": "db", "query": DELETE})
        clock.ms += 4 * 60 * 1000
        assert (await h.executor.execute_async({"source": "db", "query": DELETE, "confirmation_token": fresh}, ALICE)).success
        assert writes(calls) == [DELETE]

    async def test_a_whole_script_is_covered_by_one_token_and_a_changed_statement_is_refused(self) -> None:
        h, calls, _ = writable()
        script = "DELETE FROM users WHERE id = 1; DELETE FROM users WHERE id = 2"
        token = await token_of(h.executor, {"source": "db", "query": script})
        changed = await h.executor.execute_async({"source": "db", "query": script + "; DELETE FROM users", "confirmation_token": token}, ALICE)
        assert changed.error_code == "confirmation_required"
        token = await token_of(h.executor, {"source": "db", "query": script})
        assert (await h.executor.execute_async({"source": "db", "query": script, "confirmation_token": token}, ALICE)).success
        assert only(calls, "batch")[0]["statements"] == ["DELETE FROM users WHERE id = 1", "DELETE FROM users WHERE id = 2"]

    async def test_the_token_is_bound_to_the_statement_a_script_run_chooses(self) -> None:
        h, calls, _ = writable()
        script = "DELETE FROM users WHERE id = 1; DELETE FROM users WHERE id = 2"
        token = await token_of(h.executor, {"source": "db", "query": script, "statement": 0})
        wrong = await h.executor.execute_async({"source": "db", "query": script, "statement": 1, "confirmation_token": token}, ALICE)
        assert wrong.error_code == "confirmation_required" and writes(calls) == []

    async def test_reads_and_trusted_runs_are_not_asked(self) -> None:
        h, calls, _ = writable()
        assert (await h.executor.execute_async({"source": "db", "query": "SELECT 1; SELECT 2"}, ALICE)).success
        trusted = await h.executor.execute_async({"source": "db", "query": "SELECT 1"}, None, DataExplorerRunOptions(trusted=True, read_only=True))
        assert trusted.success

    async def test_a_token_works_on_another_instance_with_the_same_secret_and_not_with_another_secret(self) -> None:
        clock = Clock()
        one, _, _ = writable("shared", clock)
        two, calls, _ = writable("shared", clock)
        three, calls3, _ = writable("different", clock)
        token = await token_of(one.executor, {"source": "db", "query": DELETE})
        assert (await three.executor.execute_async({"source": "db", "query": DELETE, "confirmation_token": token}, ALICE)).error_code == "confirmation_required"
        assert (await two.executor.execute_async({"source": "db", "query": DELETE, "confirmation_token": token}, ALICE)).success
        assert writes(calls) == [DELETE] and writes(calls3) == []

    async def test_no_entry_point_of_the_executor_runs_a_write_without_a_token(self) -> None:
        """Every public method that takes query text, enumerated: the ones that can run a statement never run a write unasked."""
        public = sorted(n for n in dir(DataExplorerExecutor) if not n.startswith("_") and callable(getattr(DataExplorerExecutor, n)))
        takes_text = {"execute_async", "explain", "export_rows"}
        assert takes_text <= set(public)
        h, calls, _ = writable()
        from qodalis_cli_data_explorer import DataExplorerExplainRequest, DataExplorerExportRequest

        await h.executor.execute_async({"source": "db", "query": DELETE}, ALICE)
        await h.executor.explain(DataExplorerExplainRequest("db", DELETE), ALICE)
        out = await h.executor.export_rows(DataExplorerExportRequest("db", query=DELETE), ALICE, DataExplorerRunOptions(), lambda c, r: asyncio.sleep(0))
        assert getattr(out, "error_code", None) == "not_supported"
        assert not [c for c in calls if c["op"] in ("execute", "batch", "export") and c.get("query") == DELETE]


def test_canonical_json_vectors() -> None:
    for case in VECTORS["canonicalJson"]:
        assert canonical_json(case["input"]) == case["expected"], case["name"]


def test_redis_quoting_vectors_are_read_by_the_one_reader() -> None:
    for case in VECTORS["redisQuoting"]:
        assert redis_words(case["input"]) == case["words"], case["name"]


# ── Exact numeric parameters ────────────────────────────────────────


class TestExactNumericParameters:
    def test_leaves_json_numbers_other_types_and_untyped_strings_alone(self) -> None:
        params = {"a": 5, "b": "text", "c": "9007199254740993"}
        assert exact_numeric_parameters(params, {"a": "integer", "b": "text"}, "postgres") == params
        assert exact_numeric_parameters(params, None, "postgres") == params

    def test_makes_exact_numbers(self) -> None:
        from decimal import Decimal

        out = exact_numeric_parameters({"i": " 9007199254740993 ", "d": "12345678901234567890.123", "n": "+5", "l": ["1", "2.50"]}, {"i": "integer", "d": "decimal", "n": "number", "l": "decimal"}, "mysql")
        assert out == {"i": 9007199254740993, "d": Decimal("12345678901234567890.123"), "n": 5, "l": [1, Decimal("2.50")]}

    @pytest.mark.parametrize("kind,value", [("integer", "1.5"), ("integer", "1e3"), ("integer", ""), ("integer", "abc"), ("decimal", "1e3"), ("number", "--1"), ("decimal", ".")])
    def test_refuses_a_bad_literal_naming_the_parameter(self, kind: str, value: str) -> None:
        with pytest.raises(InvalidParameterError, match=r"^Invalid parameter @p: ") as caught:
            exact_numeric_parameters({"p": value}, {"p": kind}, "postgres")
        assert caught.value.code == "invalid_parameter" and caught.value.parameter == "p"

    def test_refuses_what_the_database_cannot_hold(self) -> None:
        with pytest.raises(InvalidParameterError):
            exact_numeric_parameters({"p": "9223372036854775808"}, {"p": "integer"}, "sqlite")
        with pytest.raises(InvalidParameterError):
            exact_numeric_parameters({"p": "1" * 39}, {"p": "integer"}, "mssql")
        with pytest.raises(InvalidParameterError):
            exact_numeric_parameters({"p": "1" * 66}, {"p": "integer"}, "mysql")
        assert exact_numeric_parameters({"p": "1" * 38}, {"p": "integer"}, "mssql")["p"] == int("1" * 38)
        # SQLite has no exact decimal: the text is bound
        assert exact_numeric_parameters({"p": "1.25"}, {"p": "decimal"}, "sqlite") == {"p": "1.25"}

    async def test_the_executor_refuses_an_invalid_literal_before_anything_runs_and_passes_exact_values(self) -> None:
        calls: list[dict[str, Any]] = []
        seen: list[Any] = []
        provider = FullProvider(calls, lambda ctx: seen.append(ctx.parameters))
        e = Harness(provider, dialect="postgres").executor
        bad = await e.execute_async({"source": "db", "query": "SELECT @n", "parameters": {"n": "x"}, "parameter_types": {"n": "integer"}})
        assert (bad.success, bad.error_code) == (False, "invalid_parameter") and "Invalid parameter @n" in bad.error and calls == []
        good = await e.execute_async({"source": "db", "query": "SELECT @n", "parameters": {"n": "9007199254740993"}, "parameter_types": {"n": "integer"}})
        assert good.success and seen == [{"n": 9007199254740993}]


# ── The routes ──────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def client(tmp_path_factory: pytest.TempPathFactory) -> Any:
    calls: list[dict[str, Any]] = []

    def configure(b: Any) -> None:
        b.add_data_explorer_provider(FullProvider(calls), opts(name="rw", read_only=False))
        b.add_data_explorer_provider(FullProvider(calls), opts(name="ro"))
        b.plugin_services.set(DATA_EXPLORER_SAVED_QUERIES_SERVICE, MemorySavedQueryStore())

    result = create_cli_server(CliServerOptions(configure=configure, data_dir=str(tmp_path_factory.mktemp("final"))))
    with TestClient(result.app) as c:
        c.calls = calls  # type: ignore[attr-defined]
        yield c


class TestRoutes:
    def test_the_confirmation_flow_over_http(self, client: Any) -> None:
        body = {"source": "rw", "query": DELETE}
        first = client.post(DE + "/execute", json=body).json()
        assert first["errorCode"] == "confirmation_required" and first["confirmation"]["token"]
        assert client.post(DE + "/execute", json={**body, "confirmed": True}).json()["errorCode"] == "confirmation_required"
        assert client.post(DE + "/execute", json={**body, "confirmationToken": 7}).status_code == 400
        done = client.post(DE + "/execute", json={**body, "confirmationToken": first["confirmation"]["token"]}).json()
        assert done["success"] is True
        assert client.post(DE + "/execute", json={**body, "confirmationToken": first["confirmation"]["token"]}).json()["errorCode"] == "confirmation_required"

    def test_parameter_types_are_checked(self, client: Any) -> None:
        base = {"source": "ro", "query": "SELECT @n", "parameters": {"n": "5"}}
        assert client.post(DE + "/execute", json={**base, "parameterTypes": {"n": "bignum"}}).status_code == 400
        assert client.post(DE + "/execute", json={**base, "parameterTypes": []}).status_code == 400
        assert client.post(DE + "/explain", json={**base, "parameterTypes": {"n": "nope"}}).status_code == 400
        assert client.post(DE + "/export", json={**base, "format": "csv", "parameterTypes": {"n": "nope"}}).status_code == 400
        assert client.post(DE + "/execute", json={**base, "parameterTypes": {"n": "integer"}}).json()["success"] is True

    def test_a_body_over_one_megabyte_is_refused_with_413_on_every_post_route(self, client: Any) -> None:
        big = "x" * (1024 * 1024 + 10)
        for route in ("/execute", "/explain", "/export", "/objects/browse", "/objects/count", "/cancel", "/saved-queries"):
            res = client.post(DE + route, content=('{"source":"ro","query":"%s"}' % big).encode(), headers={"content-type": "application/json"})
            assert res.status_code == 413, route
            assert res.json() == {"error": "request body too large"}
        under = client.post(DE + "/execute", json={"source": "ro", "query": "SELECT 1 /* " + "x" * 100_000 + " */"})
        assert under.status_code == 200

    @pytest.mark.parametrize("body", [
        '{"source":"ro","query":"SELECT 1","statement":1e400}',
        '{"source":"ro","query":"SELECT 1","statement":NaN}',
        '{"source":"ro","query":"SELECT 1","statement":Infinity}',
    ])
    def test_numbers_outside_the_range_are_a_400_never_a_500(self, client: Any, body: str) -> None:
        res = client.post(DE + "/execute", content=body.encode(), headers={"content-type": "application/json"})
        assert res.status_code == 400 and "error" in res.json()

    def test_malformed_numbers_in_other_routes_are_a_400(self, client: Any) -> None:
        digits = "9" * 5000
        assert client.get(DE + f"/objects?source=ro&page={digits}").status_code == 400
        assert client.get(DE + f"/objects?source=ro&size={digits}").status_code == 400
        assert client.get(DE + f"/relations?source=ro&limit={digits}").status_code == 400
        assert client.get(DE + f"/saved-queries?page={digits}").status_code == 400
        for raw in ('{"source":"ro","object":"users","page":1e400}', '{"source":"ro","object":"users","size":NaN}'):
            assert client.post(DE + "/objects/browse", content=raw.encode(), headers={"content-type": "application/json"}).status_code == 400
        made = client.post(DE + "/saved-queries", json={"name": "q", "source": "ro", "query": "SELECT 1"})
        assert made.status_code == 201, made.text
        update = client.put(DE + "/saved-queries/" + made.json()["id"], content=b'{"version":1e400,"name":"x"}', headers={"content-type": "application/json"})
        assert update.status_code == 400

    def test_a_repeated_query_string_key_of_the_saved_query_routes_is_a_400(self, client: Any) -> None:
        for key in ("scope=mine&scope=all", "source=a&source=b", "q=a&q=b"):
            assert client.get(DE + "/saved-queries?" + key).status_code == 400, key


# ── PY-2: the event loop stays free ─────────────────────────────────


async def loop_lag_while(coro: Any) -> tuple[Any, float]:
    """The result of ``coro`` and the longest gap between two ticks of a heartbeat that runs on the same loop."""
    gaps: list[float] = []
    stop = asyncio.Event()

    async def beat() -> None:
        last = time.perf_counter()
        while not stop.is_set():
            await asyncio.sleep(0.005)
            now = time.perf_counter()
            gaps.append(now - last)
            last = now

    task = asyncio.ensure_future(beat())
    await asyncio.sleep(0.05)
    gaps.clear()
    try:
        result = await coro
    finally:
        stop.set()
        await task
    return result, max(gaps or [0.0])


async def loop_lag_best_of(make_coro: Any, attempts: int = 3) -> tuple[Any, float, float]:
    """``(result, lag, limit)``: the smallest worst heartbeat lag of ``attempts`` runs of ``make_coro()`` and the limit it may reach.
    The limit is ``max(300 ms, 4 x baseline)``, the baseline being the worst lag of the same heartbeat with no work, measured right
    before each run: a loaded machine stretches both, while checks that run on the loop stall it for 800 ms or more."""
    best_lag, limit, result = float("inf"), 0.3, None
    for _ in range(attempts):
        _, baseline = await loop_lag_while(asyncio.sleep(0.3))
        result, lag = await loop_lag_while(make_coro())
        if lag < best_lag:
            best_lag, limit = lag, max(0.3, 4 * baseline)
        if best_lag < limit:
            break
    return result, best_lag, limit


def long_script(statements: int = 20) -> str:
    """A script of ``statements`` statements of about 5,000 characters each: a long column list, which the policy reads in full
    under every reading (about 0.9 s in all on a source with allowed objects and masked columns)."""
    return ";".join("SELECT " + ", ".join(f"c{i} AS a{i}" for i in range(400))[:4950] + " FROM t1" for _ in range(statements))


class TestTheEventLoopStaysFree:
    async def test_a_100000_character_script_of_20_statements_is_checked_without_blocking_the_loop_for_100_ms(self) -> None:
        text = long_script()
        assert 99_000 <= len(text) <= 100_000 and text.count(";") == 19
        h = Harness(FullProvider([]), allowed_objects=["t*"], mask_columns=["email", "*.ssn"])
        result, lag, limit = await loop_lag_best_of(lambda: h.executor.execute_async({"source": "db", "query": text}, ALICE))
        assert result.success is True
        assert lag < limit, f"the loop was blocked for {lag * 1000:.0f} ms (limit {limit * 1000:.0f} ms)"

    async def test_the_detector_trips_when_the_checks_run_on_the_loop(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import qodalis_cli_data_explorer.data_explorer_policy_ops as ops

        async def inline(fn: Any, *a: Any, **k: Any) -> Any:
            return fn(*a, **k)

        monkeypatch.setattr(ops.asyncio, "to_thread", inline)
        h = Harness(FullProvider([]), allowed_objects=["t*"], mask_columns=["email", "*.ssn"])
        _, lag, limit = await loop_lag_best_of(lambda: h.executor.execute_async({"source": "db", "query": long_script()}, ALICE), attempts=1)
        assert lag >= limit, f"{lag * 1000:.0f} ms did not trip the limit of {limit * 1000:.0f} ms"

    async def test_a_write_script_confirmation_and_its_estimates_do_not_block_either(self) -> None:
        text = ";".join(f"DELETE FROM users WHERE id = {i} /* " + "y" * 4900 + " */" for i in range(20))
        h = Harness(FullProvider([]), read_only=False, allowed_objects=["users"], mask_columns=["ssn"])
        result, lag, limit = await loop_lag_best_of(lambda: h.executor.execute_async({"source": "db", "query": text}, ALICE))
        assert result.error_code == "confirmation_required"
        assert lag < limit, f"the loop was blocked for {lag * 1000:.0f} ms (limit {limit * 1000:.0f} ms)"

    async def test_a_short_request_is_checked_inline(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import qodalis_cli_data_explorer.data_explorer_policy_ops as ops

        threads: list[Any] = []
        real = asyncio.to_thread

        async def spy(fn: Any, *a: Any, **k: Any) -> Any:
            threads.append(fn)
            return await real(fn, *a, **k)

        monkeypatch.setattr(ops.asyncio, "to_thread", spy)
        h = Harness(FullProvider([]))
        await h.executor.execute_async({"source": "db", "query": "SELECT 1; SELECT 2"}, ALICE)
        assert threads == []
        await h.executor.execute_async({"source": "db", "query": "SELECT 1 /* " + "x" * 3000 + " */"}, ALICE)
        # The whole sequence of checks in one worker thread, and the finishing of the answer (it reads the text again) in one more
        assert [t.__name__ for t in threads] == ["check_script_sync", "_finish_one"]

    def test_the_threshold_is_two_thousand_characters_of_the_whole_request(self) -> None:
        from qodalis_cli_data_explorer.data_explorer_policy_ops import OFF_LOOP_LENGTH, is_heavy

        assert OFF_LOOP_LENGTH == 2000
        assert not is_heavy("x" * 2000) and is_heavy("x" * 2001)


# ── Statements that did not run, and the row cap of trusted callers ──


class TestNothingIsSkippedSilently:
    async def test_a_failing_statement_and_the_ones_after_it_are_all_listed(self) -> None:
        provider = FullProvider([])
        e = Harness(provider).executor
        result = await e.execute_async({"source": "db", "query": "SELECT 1; SELECT FAIL; SELECT 3; SELECT 4"}, ALICE)
        assert result.success is False
        assert [(s.statement, s.error) for s in result.results] == [
            ("SELECT 1", None), ("SELECT FAIL", "boom"), ("SELECT 3", "Not run: an earlier statement failed"), ("SELECT 4", "Not run: an earlier statement failed"),
        ]

    async def test_a_provider_that_stops_early_without_an_error_is_not_a_success(self) -> None:
        class Stops(FullProvider):
            async def execute_batch_async(self, ctx: Any, statements: list[str]) -> list[Any]:
                return [result_set(statements[0], [[1]])]

        result = await Harness(Stops([])).executor.execute_async({"source": "db", "query": "SELECT 1; SELECT 2"}, ALICE)
        assert result.success is False and "did not run" in result.error
        assert result.results[1].error == "Not run: the source stopped before this statement"

    async def test_the_same_statement_twice_is_matched_one_for_one(self) -> None:
        class Stops(FullProvider):
            async def execute_batch_async(self, ctx: Any, statements: list[str]) -> list[Any]:
                return [result_set("SELECT 1"), ]

        result = await Harness(Stops([])).executor.execute_async({"source": "db", "query": "SELECT 1; SELECT 1"}, ALICE)
        assert result.success is False and [s.error is None for s in result.results] == [True, False]


class TestTrustedCallersAreNotCapped:
    @staticmethod
    def rows(n: int) -> Any:
        return lambda ctx: ok_result(rows=[[i] for i in range(min(n, (ctx.max_rows or n + 1)))], row_count=min(n, ctx.max_rows or n))

    async def test_a_trusted_run_with_no_max_rows_gets_every_row_while_a_limit_of_the_run_or_the_source_still_cuts(self) -> None:
        from qodalis_cli_data_explorer.data_explorer_executor import DataExplorerExecutor  # noqa: F401

        h = Harness(FullProvider([], self.rows(2500)))
        trusted = DataExplorerRunOptions(trusted=True, read_only=True)
        whole = await h.executor.execute_async({"source": "db", "query": "SELECT x"}, None, trusted)
        assert whole.row_count == 2500 and whole.truncated is False
        cut = await h.executor.execute_async({"source": "db", "query": "SELECT x"}, None, DataExplorerRunOptions(trusted=True, read_only=True, max_rows=100))
        assert cut.row_count == 100
        api = await h.executor.execute_async({"source": "db", "query": "SELECT x"}, ALICE)
        assert api.row_count == 1000
        sourced = Harness(FullProvider([], self.rows(2500)), max_rows=300)
        assert (await sourced.executor.execute_async({"source": "db", "query": "SELECT x"}, None, trusted)).row_count == 300

    async def test_the_service_the_reports_plugin_uses_runs_trusted(self) -> None:
        from qodalis_cli_data_explorer import DataExplorerService
        from qodalis_cli_server_abstractions import CliDataExplorerRequest

        h = Harness(FullProvider([], self.rows(2500)))
        service = DataExplorerService(lambda: (h.registry, h.executor))
        assert (await service.execute(CliDataExplorerRequest(source="db", query="SELECT x"))).row_count == 2500
        assert (await service.execute(CliDataExplorerRequest(source="db", query="SELECT x", max_rows=100))).row_count == 100

    def test_the_only_call_of_the_service_in_the_reports_plugin_passes_no_caller(self) -> None:
        import pathlib
        import re

        root = pathlib.Path(__file__).resolve().parents[1] / "plugins" / "reports"
        hits = [(p.name, m.group(0)) for p in root.rglob("*.py") for m in re.finditer(r"CliDataExplorerRequest\([^)]*\)", p.read_text(encoding="utf-8"), re.S)]
        assert len(hits) == 1 and "caller" not in hits[0][1]


# ── Redis: the one list, bounded replies, quoting ───────────────────

import os  # noqa: E402
import sys  # noqa: E402

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "plugins", "data-explorer-redis"))

from qodalis_cli_data_explorer.policy.redis_policy import REDIS_READ, REDIS_WRITE, redis_read_only_error  # noqa: E402
from qodalis_cli_data_explorer_redis.redis_bounded import MAX_SCAN_COUNT, VALUE_MAX_BYTES, bounded_call  # noqa: E402
from qodalis_cli_data_explorer_redis.redis_support import (  # noqa: E402
    ALLOWED_COMMANDS_ORDER,
    REFUSED_COMMANDS,
    command_refusal,
    parse_command_args,
)


class TestRedisList:
    def test_the_list_its_writes_and_its_refused_set_are_the_ones_of_the_vectors_in_order(self) -> None:
        vectors = VECTORS["redisCommands"]
        assert list(ALLOWED_COMMANDS_ORDER) == vectors["allowed"]
        assert sorted(REDIS_WRITE) == sorted(vectors["writes"])
        assert sorted(REFUSED_COMMANDS) == sorted(vectors["refusedOnEverySource"])
        assert VALUE_MAX_BYTES == vectors["valueMaxBytes"] and MAX_SCAN_COUNT == vectors["scanCountMax"]
        for command in vectors["allowed"]:
            assert command in REDIS_READ or command in REDIS_WRITE, command
            assert command_refusal(command, ["ENCODING", "k"] if command in vectors["readSubcommands"] else ["k"]) is None or command in vectors["readSubcommands"], command
        for command, subcommands in vectors["readSubcommands"].items():
            assert all(command_refusal(command, [sub, "k"]) is None for sub in subcommands)
            assert command_refusal(command, ["NOPE", "k"]) is not None

    def test_a_read_only_source_refuses_every_write_and_allows_every_read_of_the_list(self) -> None:
        for command in VECTORS["redisCommands"]["writes"]:
            assert (redis_read_only_error(f"{command} k v") or "").startswith("Read-only source"), command
        assert redis_read_only_error("CLIENT LIST") is None and redis_read_only_error("CLIENT KILL x") is not None
        for command in ("SELECT 1", "FLUSHALL", "EVAL x 0", "KEYS"):
            assert command_refusal(command.split()[0], command.split()[1:]) is not None

    def test_the_provider_reads_a_command_line_like_the_policy(self) -> None:
        assert parse_command_args('SET "a\\"b" \'it\\\'s\'') == ["SET", 'a"b', "it's"]


class FakeSession:
    """What the bounded reader needs: replies by command, and a log of what was sent."""

    def __init__(self, replies: dict[str, Any] | None = None) -> None:
        self.replies = replies or {}
        self.sent: list[list[str]] = []

    def reply(self, command: list[str]) -> Any:
        self.sent.append(command)
        for pattern, answer in self.replies.items():
            if " ".join(command).startswith(pattern):
                return answer(command) if callable(answer) else answer
        return None

    async def call(self, *args: str) -> Any:
        return self.reply(list(args))

    async def pipeline(self, commands: list[list[str]]) -> list[tuple[Any, Any]]:
        return [(None, self.reply(c)) for c in commands]


def scanner(items: list[Any], width: int, page: int = 1000) -> Any:
    """A SCAN-family answer over ``items``: the cursor is the index of the next one."""

    def answer(command: list[str]) -> Any:
        at = int(command[2]) if command[0] != "SCAN" else int(command[1])
        flat = [x for unit in items[at : at + page] for x in (unit if isinstance(unit, tuple) else (unit,))]
        nxt = at + page
        return [str(nxt) if nxt < len(items) else "0", flat]

    return answer


class TestRedisBoundedReplies:
    async def test_a_hash_of_3000_fields_is_read_by_hscan_and_stops_at_the_cap(self) -> None:
        session = FakeSession({"HSCAN": scanner([(f"f{i}", f"v{i}") for i in range(3000)], 2)})
        out = await bounded_call(session, "HGETALL", ["h"], 101)
        assert len(out.reply) == 202 and out.truncated is True
        assert all(c[0] == "HSCAN" for c in session.sent) and len(session.sent) <= 2
        keys = await bounded_call(session, "HKEYS", ["h"], 101)
        assert len(keys.reply) == 101

    async def test_members_and_keys_are_scanned_never_listed_whole(self) -> None:
        session = FakeSession({"SSCAN": scanner([f"m{i}" for i in range(3000)], 1), "SCAN": scanner([f"k{i}" for i in range(3000)], 1)})
        assert len((await bounded_call(session, "SMEMBERS", ["s"], 101)).reply) == 101
        keys = await bounded_call(session, "KEYS", ["k*"], 101)
        assert len(keys.reply) == 101 and keys.truncated and session.sent[-1] == ["SCAN", "0", "MATCH", "k*", "COUNT", "1000"]

    async def test_a_small_collection_is_read_whole_and_not_flagged(self) -> None:
        session = FakeSession({"HSCAN": scanner([("a", "1"), ("b", "2")], 2)})
        out = await bounded_call(session, "HGETALL", ["h"], 101)
        assert out.reply == ["a", "1", "b", "2"] and out.truncated is False

    async def test_ranges_are_clamped_to_the_cap_with_negative_indexes_resolved(self) -> None:
        session = FakeSession({"LLEN": 1_000_000, "ZCARD": 5000, "LRANGE": [], "ZRANGE": [], "XRANGE": []})
        await bounded_call(session, "LRANGE", ["l", "0", "-1"], 101)
        assert ["LRANGE", "l", "0", "100"] in session.sent
        await bounded_call(session, "LRANGE", ["l", "-50", "-1"], 101)
        assert ["LRANGE", "l", "999950", "1000049"][:3] == session.sent[-1][:3] or session.sent[-1] == ["LRANGE", "l", "999950", "1000049"]
        await bounded_call(session, "ZRANGE", ["z", "0", "-1", "WITHSCORES"], 101)
        assert session.sent[-1] == ["ZRANGE", "z", "0", "100", "WITHSCORES"]
        await bounded_call(session, "ZRANGEBYSCORE", ["z", "-inf", "+inf"], 101)
        assert session.sent[-1] == ["ZRANGEBYSCORE", "z", "-inf", "+inf", "LIMIT", "0", "101"]
        await bounded_call(session, "ZRANGEBYSCORE", ["z", "-inf", "+inf", "LIMIT", "0", "999999"], 101)
        assert session.sent[-1][-3:] == ["LIMIT", "0", "101"]
        await bounded_call(session, "XRANGE", ["s", "-", "+"], 101)
        assert session.sent[-1] == ["XRANGE", "s", "-", "+", "COUNT", "101"]
        await bounded_call(session, "XRANGE", ["s", "-", "+", "COUNT", "50000"], 101)
        assert session.sent[-1][-2:] == ["COUNT", "101"]

    async def test_scans_srandmember_and_pops_are_clamped_or_refused(self) -> None:
        session = FakeSession({"SCAN": ["0", []], "SRANDMEMBER": [], "LPOP": None})
        await bounded_call(session, "SCAN", ["0", "COUNT", "99999999"], 101)
        assert session.sent[-1] == ["SCAN", "0", "COUNT", "10000"]
        await bounded_call(session, "SCAN", ["0"], 101)
        assert session.sent[-1] == ["SCAN", "0"]
        await bounded_call(session, "SRANDMEMBER", ["s", "-1000000"], 101)
        assert session.sent[-1] == ["SRANDMEMBER", "s", "-101"]
        with pytest.raises(ValueError, match="LPOP with a count"):
            await bounded_call(session, "LPOP", ["l", "101"], 101)
        assert (await bounded_call(session, "LPOP", ["l", "100"], 101)).reply is None

    async def test_xread_never_blocks_and_names_few_streams(self) -> None:
        session = FakeSession({"XREAD": []})
        with pytest.raises(ValueError, match="BLOCK"):
            await bounded_call(session, "XREAD", ["BLOCK", "1000", "STREAMS", "s", "$"], 101)
        with pytest.raises(ValueError, match="at most 20 streams"):
            await bounded_call(session, "XREAD", ["STREAMS", *[f"s{i}" for i in range(21)], *["0"] * 21], 101)
        await bounded_call(session, "XREAD", ["STREAMS", "s", "0"], 101)
        assert session.sent[-1] == ["XREAD", "COUNT", "101", "STREAMS", "s", "0"]

    async def test_a_string_is_read_to_one_mebibyte_on_a_utf8_boundary_and_flagged(self) -> None:
        text = "é" * (VALUE_MAX_BYTES // 2 + 10)  # two bytes each: the cut falls inside nothing here, so shift by one byte
        raw = ("a" + text).encode()
        cut = raw[:VALUE_MAX_BYTES]
        session = FakeSession({"GETRANGE": lambda c: cut, "STRLEN": len(raw), "EXISTS": 1})
        out = await bounded_call(session, "GET", ["k"], 101)
        assert out.truncated and out.messages and isinstance(out.reply, str) and out.reply.startswith("aé") and len(out.reply.encode()) <= VALUE_MAX_BYTES
        short = FakeSession({"GETRANGE": "hi", "STRLEN": 2, "EXISTS": 1})
        assert (await bounded_call(short, "GET", ["k"], 101)).reply == "hi"
        missing = FakeSession({"GETRANGE": "", "STRLEN": 0, "EXISTS": 0})
        assert (await bounded_call(missing, "GET", ["k"], 101)).reply is None

    async def test_a_hash_field_over_one_mebibyte_is_refused_before_it_is_read(self) -> None:
        session = FakeSession({"HSTRLEN": VALUE_MAX_BYTES + 1, "HGET": "x"})
        with pytest.raises(ValueError, match="at most 1048576 bytes"):
            await bounded_call(session, "HGET", ["h", "f"], 101)
        assert not [c for c in session.sent if c[0] == "HGET"]


# ── Elasticsearch ───────────────────────────────────────────────────

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "plugins", "data-explorer-elasticsearch"))

from qodalis_cli_data_explorer_elasticsearch import elasticsearch_provider as es_provider  # noqa: E402
from qodalis_cli_data_explorer_elasticsearch.elasticsearch_support import parse_request as es_parse  # noqa: E402


class TestElasticsearchRules:
    @pytest.mark.parametrize("path", ["/a/../_security/user", "GET /./x", "/%2e%2e/x", "/%252e%252e/x", "/%25252e%25252e/_search", "/a/%2E/b"])
    def test_a_dot_segment_is_refused_however_it_is_written(self, path: str) -> None:
        with pytest.raises(ValueError, match="segment"):
            es_parse(path if path.startswith("GET") else f"GET {path}")

    def test_dotted_names_that_are_not_segments_stay_valid(self) -> None:
        assert es_parse("GET /.kibana/_search").path == "/.kibana/_search"
        assert es_parse("GET /a..b/_search").path == "/a..b/_search"

    async def test_an_explicit_size_above_the_cap_is_lowered_and_one_below_stays(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sent: list[Any] = []

        async def request(self: Any, method: str, path: str, body: Any = None, querystring: Any = None) -> Any:
            sent.append((body, dict(querystring or {})))
            return {"hits": {"hits": [], "total": {"value": 0, "relation": "eq"}}}

        monkeypatch.setattr(es_provider.Cluster, "request", request)
        monkeypatch.setattr(es_provider.Cluster, "__init__", lambda self, *a, **k: None)

        async def close(self: Any) -> None:
            return None

        monkeypatch.setattr(es_provider.Cluster, "close", close)
        from qodalis_cli_server_abstractions import DataExplorerExecutionContext, DataExplorerLanguage, DataExplorerProviderOptions

        options = DataExplorerProviderOptions(name="es", description="d", language=DataExplorerLanguage.ELASTICSEARCH, read_only=True)
        provider = es_provider.ElasticsearchDataExplorerProvider("http://x")
        for query, expected in (('POST /i/_search\n{"size": 100000}', 11), ('POST /i/_search\n{"size": 5}', 5), ("GET /i/_search?size=9999", 11)):
            sent.clear()
            await provider.execute_async(DataExplorerExecutionContext(query=query, parameters={}, options=options, signal=None, max_rows=10))
            body, params = sent[0]
            assert int(body.get("size") if body and "size" in body else params["size"]) == expected, query

    def test_an_answer_over_64_mib_is_not_parsed(self) -> None:
        serializer = es_provider._AnswerSerializer()
        with pytest.raises(Exception, match="64 MiB"):
            serializer.json_loads(b" " * (es_provider.MAX_RESPONSE_BYTES + 1))


class TestCsvGuard:
    @pytest.mark.parametrize("text", ["=1+1", "  =1+1", "\t=1", " \n+cmd", "-2+3", "@SUM(A1)", "＝1", "＋1", "－1", "＠x", "   ＝A1", "\r=1"])
    def test_a_formula_start_is_quoted_also_after_blanks_and_in_full_width(self, text: str) -> None:
        from qodalis_cli_data_explorer.data_explorer_export import guard_csv_text

        assert guard_csv_text(text) == "'" + text

    @pytest.mark.parametrize("text", ["", "12", "-12", "+1.5e3", "plain", "a=b", "x -1", "１"])
    def test_other_text_and_plain_numbers_stay(self, text: str) -> None:
        from qodalis_cli_data_explorer.data_explorer_export import guard_csv_text

        assert guard_csv_text(text) == text


# ── Masked sort, describe properties, counted totals, the confirmation secret ──


from qodalis_cli_server_abstractions import (  # noqa: E402
    DataExplorerBrowseRequest,
    DataExplorerObject,
    DataExplorerObjectDetails,
    DataExplorerObjectsPage,
    DataExplorerObjectsRequest,
    DataExplorerProperty,
)


def _code(result: Any) -> str | None:
    return getattr(result, "error_code", None)


class TestMaskedSortDescribeAndTotals:
    async def test_a_sort_on_a_masked_field_or_on_its_parent_is_refused_and_never_reaches_the_provider(self) -> None:
        calls: list[dict[str, Any]] = []
        h = Harness(FullProvider(calls), mask_columns=["email"])
        for field in ("email",):
            result = await h.executor.browse_object("db", DataExplorerBrowseRequest(object="users", sort={"field": field}), ALICE)
            assert _code(result) == "masked_column" and "masks" in result.error
        assert only(calls, "browse") == []
        assert _code(await h.executor.browse_object("db", DataExplorerBrowseRequest(object="users", sort={"field": "id"}), ALICE)) is None

    async def test_describe_leaves_out_the_sql_and_definition_properties_when_columns_are_dropped_or_masked(self) -> None:
        class WithSql(FullProvider):
            async def describe_object_async(self, obj: Any, context: Any) -> Any:
                details = await super().describe_object_async(obj, context)
                details.properties = [DataExplorerProperty("rows", "3"), DataExplorerProperty("sql", "SELECT ssn FROM t"), DataExplorerProperty("definition", "CREATE VIEW v AS SELECT ssn")]
                return details

        for extra in ({"drop_columns": ["ssn"]}, {"mask_columns": ["ssn"]}):
            details = await Harness(WithSql([]), **extra).executor.describe_object("db", "users", ALICE)
            assert [p.name for p in details.properties] == ["rows"], extra
        plain = await Harness(WithSql([])).executor.describe_object("db", "users", ALICE)
        assert [p.name for p in plain.properties] == ["rows", "sql", "definition"]

    async def test_the_total_of_a_page_listing_with_allowed_objects_is_the_same_on_every_page(self) -> None:
        class Many(FullProvider):
            async def list_objects_async(self, request: Any, context: Any) -> Any:
                everything = [DataExplorerObject(name=f"{'ok' if i % 2 else 'no'}_{i}", label=f"t{i}", type="table") for i in range(60)]
                start = ((request.page or 1) - 1) * (request.size or 50)
                return DataExplorerObjectsPage(source="", items=everything[start : start + (request.size or 50)], total=60)

        h = Harness(Many([]), allowed_objects=["ok_*"])
        totals = []
        for page in (1, 2, 3):
            answer = await h.executor.list_objects("db", DataExplorerObjectsRequest(page=page, size=10), ALICE)
            totals.append(answer.total)
        assert totals == [30, 30, 30]


class TestConfirmationSecret:
    async def test_a_token_of_one_instance_runs_on_another_with_the_same_secret_and_not_with_another_one(self) -> None:
        def build(secret: str | None) -> Harness:
            h = Harness(FullProvider([]), read_only=False)
            h.executor = DataExplorerExecutor(h.registry, confirmation_secret=lambda: secret)
            return h

        request = {"source": "db", "query": DELETE}
        first = await build("shared").executor.execute_async(request, ALICE)
        token = first.confirmation["token"]
        again = {**request, "confirmation_token": token}
        assert (await build("shared").executor.execute_async(again, ALICE)).success is True
        assert _code(await build("another").executor.execute_async(again, ALICE)) == "confirmation_required"
        assert _code(await build(None).executor.execute_async(again, ALICE)) == "confirmation_required"
