"""Server health: the app info on /status and `admin status`, the outside-services registry (states, 24 h counts,
ordering, the cut error), the needs-attention aggregation (ordering, a throwing and a slow contributor, the cache),
the built-in contributors (failing services, failing jobs), the `attention` command and the routes' permissions."""

from __future__ import annotations

import asyncio
import datetime

import pytest
from fastapi.testclient import TestClient

from .command_helpers import add_users, protect, run_command
from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_admin import AdminBuildDeps, CliAdminBuilder
from qodalis_cli_jobs import CliJobsBuilder
from qodalis_cli_server_abstractions import (
    CliAppInfo,
    CliAttentionItem,
    CliAttentionService,
    CliServiceHealth,
    ICliAttentionProvider,
)
from qodalis_cli_server_abstractions.jobs import JobExecution

V1 = "/api/v1/qcli"


class Clock:
    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


# --------------------------------------------------------------------------------------------- app info


def test_app_info_from_the_options_and_environment_fallbacks():
    app = CliAppInfo.resolve(CliAppInfo(name="RateBell", version="1.6.0", built_at="2026-12-01T10:00:00Z"), {})
    assert app.to_dict("S") == {"name": "RateBell", "version": "1.6.0", "builtAt": "2026-12-01T10:00:00.000Z", "startedAt": "S"}
    env = {"QCLI_APP_VERSION": "2.0.1", "QCLI_APP_BUILT_AT": "2026-12-02T00:00:00Z"}
    assert CliAppInfo.resolve(None, env).to_dict() == {
        "name": None, "version": "2.0.1", "builtAt": "2026-12-02T00:00:00.000Z", "startedAt": None,
    }
    # The option wins over the environment; a dict of fields works too
    assert CliAppInfo.resolve({"name": "X", "version": "9"}, env).version == "9"
    assert CliAppInfo.resolve(None, {}).to_dict() == {"name": None, "version": None, "builtAt": None, "startedAt": None}


def _server(app=None, **kwargs):
    result = create_cli_server(CliServerOptions(app=app, **kwargs))
    admin = CliAdminBuilder().set_credentials("admin", "pass").set_jwt_secret("secret-for-server-health-tests-xx").build(
        AdminBuildDeps(registry=result.registry, event_socket_manager=result.event_socket_manager, builder=result.builder),
    )
    admin.log_buffer.uninstall_handler()
    result.mount_plugin(admin)
    return result, admin


def _token(client: TestClient) -> dict[str, str]:
    res = client.post(f"{V1}/auth/login", json={"username": "admin", "password": "pass"})
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['token']}"}


def test_built_at_is_an_instant_with_milliseconds_and_z_and_unparseable_is_none():
    def at(value):
        return CliAppInfo.resolve(None, {"QCLI_APP_BUILT_AT": value}).to_dict()["builtAt"]

    assert at("2026-12-01T10:00:00+02:00") == "2026-12-01T08:00:00.000Z"
    assert at("2026-12-01T10:00:00.1234567Z") == "2026-12-01T10:00:00.123Z"
    assert at("2026-12-01T10:00:00") == "2026-12-01T10:00:00.000Z"
    assert at("2026-12-01") == "2026-12-01T00:00:00.000Z"
    assert at("yesterday-ish") is None
    assert CliAppInfo.resolve(CliAppInfo(built_at="not a date"), {}).built_at is None
    assert CliAppInfo.resolve(CliAppInfo(built_at=datetime.datetime(2026, 12, 1, 10, tzinfo=datetime.timezone.utc)), {}).built_at \
        == "2026-12-01T10:00:00.000Z"


def test_status_has_the_app_block_from_the_options(monkeypatch):
    monkeypatch.delenv("QCLI_APP_VERSION", raising=False)
    result, _ = _server(CliAppInfo(name="RateBell", version="1.6.0", built_at="2026-12-01T10:00:00Z"))
    with TestClient(result.app) as client:
        body = client.get(f"{V1}/status", headers=_token(client)).json()
    assert body["app"]["name"] == "RateBell" and body["app"]["version"] == "1.6.0"
    assert body["app"]["builtAt"] == "2026-12-01T10:00:00.000Z"
    assert body["app"]["startedAt"] == body["startedAt"]


def test_status_app_defaults_to_nulls_and_reads_the_environment(monkeypatch):
    monkeypatch.delenv("QCLI_APP_VERSION", raising=False)
    monkeypatch.delenv("QCLI_APP_BUILT_AT", raising=False)
    result, _ = _server()
    with TestClient(result.app) as client:
        app = client.get(f"{V1}/status", headers=_token(client)).json()["app"]
    assert (app["name"], app["version"], app["builtAt"]) == (None, None, None)
    monkeypatch.setenv("QCLI_APP_VERSION", "3.1.4")
    monkeypatch.setenv("QCLI_APP_BUILT_AT", "2026-12-03T08:00:00Z")
    result, _ = _server()
    with TestClient(result.app) as client:
        app = client.get(f"{V1}/status", headers=_token(client)).json()["app"]
    assert (app["version"], app["builtAt"]) == ("3.1.4", "2026-12-03T08:00:00.000Z")


def test_the_status_command_prints_the_app(monkeypatch):
    monkeypatch.delenv("QCLI_APP_VERSION", raising=False)
    result, _ = _server(CliAppInfo(name="RateBell", version="1.6.0", built_at="2026-12-01T10:00:00Z"))
    with TestClient(result.app) as client:
        out = run_command(client, result, "admin status")
    assert "App: RateBell 1.6.0" in out.plain
    assert "Built: 2026-12-01T10:00:00.000Z" in out.plain


# ------------------------------------------------------------------------------------- service health


def test_service_states_and_transitions():
    clock = Clock()
    health = CliServiceHealth(clock)
    health.register("mail", "Mail", "Sends the e-mails")
    [mail] = health.state()
    assert (mail["state"], mail["lastOkAt"], mail["lastFailureAt"], mail["lastError"]) == ("unknown", None, None, None)
    assert (mail["description"], mail["failuresInRow"], mail["checks24h"], mail["failures24h"]) == ("Sends the e-mails", 0, 0, 0)
    health.report_ok("mail")
    clock.now += 10
    health.report_failure("mail", "smtp down")
    clock.now += 10
    health.report_failure("mail", RuntimeError("still down"))
    [mail] = health.state()
    assert mail["state"] == "failing" and mail["failuresInRow"] == 2 and mail["lastError"] == "still down"
    assert mail["lastOkAt"] == "2027-01-15T08:00:00.000Z" and mail["lastFailureAt"] == "2027-01-15T08:00:20.000Z"
    assert (mail["checks24h"], mail["failures24h"]) == (3, 2)
    health.report_ok("mail")
    [mail] = health.state()
    assert mail["state"] == "ok" and mail["failuresInRow"] == 0
    assert mail["lastError"] == "still down"  # kept: the last failure's


def test_reporting_an_unknown_id_registers_it_with_the_id_as_name():
    health = CliServiceHealth()
    health.report_failure("push", "no token")
    [push] = health.state()
    assert push["id"] == "push" and push["name"] == "push" and push["state"] == "failing"
    health.register("push", "Push", "FCM")  # registering later names it, state stays
    [push] = health.state()
    assert (push["name"], push["description"], push["state"]) == ("Push", "FCM", "failing")


def test_the_error_is_cut_to_500_characters():
    health = CliServiceHealth()
    health.report_failure("x", "e" * 900)
    assert len(health.state()[0]["lastError"]) == 500


def test_counts_roll_over_24_hours_in_hourly_buckets():
    clock = Clock(1_800_000_000.0 - (1_800_000_000.0 % 3600))
    health = CliServiceHealth(clock)
    health.report_failure("a", "x")
    clock.now += 3600 * 23 + 60  # the 24th hour: still counted
    health.report_ok("a")
    assert (health.state()[0]["checks24h"], health.state()[0]["failures24h"]) == (2, 1)
    clock.now += 3600  # the first bucket is now 24 hours old: dropped
    assert (health.state()[0]["checks24h"], health.state()[0]["failures24h"]) == (1, 0)
    health.report_ok("a")
    assert health.state()[0]["checks24h"] == 2


def test_services_are_ordered_failing_first_then_by_name():
    health = CliServiceHealth()
    health.register("z", "Zeta")
    health.report_ok("b")
    health.register("a", "alpha")
    health.report_failure("w", "bad")
    health.report_failure("c", "bad")
    assert [s["id"] for s in health.state()] == ["c", "w", "a", "b", "z"]


def test_service_health_is_thread_safe():
    import threading

    health = CliServiceHealth()
    threads = [threading.Thread(target=lambda: [health.report_ok("s") for _ in range(200)]) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert health.state()[0]["checks24h"] == 1600


# ------------------------------------------------------------------------------------------- attention


class Fixed(ICliAttentionProvider):
    def __init__(self, source, *items):
        self.source = source
        self.items = list(items)
        self.calls = 0

    async def get(self):
        self.calls += 1
        return list(self.items)


class Throwing(ICliAttentionProvider):
    source = "broken"

    async def get(self):
        raise RuntimeError("nope")


class Slow(ICliAttentionProvider):
    source = "slow"

    async def get(self):
        await asyncio.sleep(5)
        return []


def item(id, level, time=None, **kw):
    return CliAttentionItem(id=id, level=level, title=id, time=time, **kw)


async def test_attention_orders_errors_first_then_newest_first_and_fills_the_source():
    service = CliAttentionService()
    service.register(Fixed(
        "one",
        item("w-old", "warning", "2026-12-17T09:00:00.000Z"),
        item("e-old", "error", "2026-12-17T08:00:00.000Z"),
        item("w-none", "warning"),
    ))
    service.register(Fixed("two", item("e-new", "error", "2026-12-17T10:00:00.000Z"), item("w-new", "warning", "2026-12-17T10:30:00.000Z")))
    result = await service.get()
    assert [i["id"] for i in result["items"]] == ["e-new", "e-old", "w-new", "w-old", "w-none"]
    assert {i["id"]: i["source"] for i in result["items"]}["e-new"] == "two"
    assert result["generatedAt"].endswith("Z")


async def test_attention_item_json_omits_unset_optionals_and_keeps_camel_case():
    service = CliAttentionService()
    service.register(Fixed("s", CliAttentionItem(id="a", level="warning", title="T", detail="D", count=3,
                                                 time="2026-12-17T10:00:00.000Z", path="/jobs/a"),
                           CliAttentionItem(id="b", level="error", title="B")))
    items = {i["id"]: i for i in (await service.get())["items"]}
    assert items["a"] == {"id": "a", "level": "warning", "title": "T", "detail": "D", "count": 3,
                          "time": "2026-12-17T10:00:00.000Z", "path": "/jobs/a", "source": "s"}
    assert items["b"] == {"id": "b", "level": "error", "title": "B", "source": "s"}


async def test_a_throwing_and_a_slow_contributor_are_skipped_and_listed():
    service = CliAttentionService(timeout=0.05)
    service.register(Throwing())
    service.register(Slow())
    service.register(Fixed("ok", item("e", "error")))
    items = (await service.get())["items"]
    assert [i["id"] for i in items][0] == "e"
    skipped = {i["title"]: i for i in items[1:]}
    assert set(skipped) == {"broken could not be checked", "slow could not be checked"}
    assert all(i["level"] == "warning" for i in skipped.values())
    assert {i["source"] for i in skipped.values()} == {"broken", "slow"}


async def test_the_result_is_cached_for_30_seconds():
    clock = Clock()
    provider = Fixed("p", item("a", "error"))
    service = CliAttentionService(clock=clock)
    service.register(provider)
    first = await service.get()
    clock.now += 29
    assert await service.get() is first and provider.calls == 1
    clock.now += 2
    await service.get()
    assert provider.calls == 2
    await service.get(refresh=True)
    assert provider.calls == 3


async def test_the_services_contributor_lists_one_error_per_failing_service():
    result = create_cli_server()
    health = result.service_health
    health.register("mail", "Mail")
    health.report_failure("mail", "smtp down")
    health.report_ok("push")
    health.report_failure("telegram", "401")
    items = (await result.attention.get(refresh=True))["items"]
    assert sorted(i["title"] for i in items) == ["Mail failing", "telegram failing"]
    mail = next(i for i in items if i["id"] == "service:mail")
    assert (mail["level"], mail["detail"], mail["source"]) == ("error", "smtp down", "services")
    assert mail["time"].endswith("Z")
    health.report_ok("mail")
    health.report_ok("telegram")
    assert (await result.attention.get(refresh=True))["items"] == []


async def test_the_jobs_contributor_lists_failing_jobs_worst_first_with_the_console_path():
    from qodalis_cli_jobs.jobs_attention import JobsAttentionProvider

    result = create_cli_server()
    jobs = CliJobsBuilder().build(event_bus=result.event_bus)
    scheduler = jobs.scheduler
    now = datetime.datetime.now(datetime.timezone.utc)

    def run(job_id, status, minutes_ago, name=None):
        return JobExecution(
            id=f"{job_id}-{status}-{minutes_ago}", job_id=job_id, job_name=name or job_id, status=status,
            started_at=now - datetime.timedelta(minutes=minutes_ago), duration=1,
        )

    storage_runs = [
        run("sync/rates", "failed", 5, "Sync rates"), run("sync/rates", "failed", 50, "Sync rates"),
        run("sync/rates", "completed", 90, "Sync rates"),
        run("cleanup", "failed", 30), run("cleanup", "completed", 10), run("cleanup", "completed", 20),
        run("healthy", "completed", 15),
        run("old", "failed", 60 * 30),  # older than 24 hours
    ]

    async def query(q):
        return [r for r in storage_runs if q.since is None or r.started_at >= q.since], len(storage_runs)

    scheduler.query_executions = query  # type: ignore[assignment]
    items = await JobsAttentionProvider(scheduler).get()
    assert [i.id for i in items] == ["jobs:sync/rates", "jobs:cleanup"]  # success rate 1/3 before 2/3
    first = items[0].to_dict()
    assert first["level"] == "warning" and first["title"] == "Sync rates" and first["count"] == 2
    assert first["path"] == "/jobs/sync%2Frates" and first["source"] == "jobs"
    assert first["detail"] == "2 failed runs in the last 24 hours"
    assert items[1].count == 1 and items[1].detail == "1 failed run in the last 24 hours"
    assert first["time"].endswith("Z")


async def test_the_jobs_contributor_keeps_the_five_worst():
    from qodalis_cli_jobs.jobs_attention import JobsAttentionProvider

    scheduler = CliJobsBuilder().build().scheduler
    now = datetime.datetime.now(datetime.timezone.utc)
    runs = [
        JobExecution(id=f"j{n}-f", job_id=f"j{n}", job_name=f"j{n}", status="failed",
                     started_at=now - datetime.timedelta(minutes=n), duration=1)
        for n in range(8)
    ]

    async def query(q):
        return runs, len(runs)

    scheduler.query_executions = query  # type: ignore[assignment]
    assert len(await JobsAttentionProvider(scheduler).get()) == 5


async def test_the_jobs_contributor_reads_at_most_5000_runs():
    from qodalis_cli_jobs.jobs_attention import MAX_RUNS, JobsAttentionProvider

    scheduler = CliJobsBuilder().build().scheduler
    now = datetime.datetime.now(datetime.timezone.utc)
    asked: list[int] = []

    async def query(q):
        # A large table: every page is full, the total far over the cap
        asked.append(q.limit)
        page = [
            JobExecution(id=f"r{q.offset + n}", job_id="busy", job_name="busy", status="failed",
                         started_at=now - datetime.timedelta(seconds=1), duration=1)
            for n in range(q.limit)
        ]
        return page, 1_000_000

    scheduler.query_executions = query  # type: ignore[assignment]
    items = await JobsAttentionProvider(scheduler).get()
    assert sum(asked) == MAX_RUNS == 5000
    assert items[0].count == MAX_RUNS


def test_mounting_the_jobs_plugin_registers_its_contributor_once():
    from qodalis_cli_jobs.jobs_attention import JobsAttentionProvider

    result = create_cli_server()
    jobs = CliJobsBuilder().build(event_bus=result.event_bus)
    result.mount_plugin(jobs)
    jobs.on_mount(result)  # a second mount hook call must not add it again
    assert sum(isinstance(p, JobsAttentionProvider) for p in result.attention.providers) == 1


# ------------------------------------------------------------------------------- routes and command


def test_the_routes_return_services_and_attention():
    result, _ = _server()
    result.service_health.register("mail", "Mail", "E-mails")
    result.service_health.report_failure("mail", "smtp down")
    result.service_health.report_ok("push")
    with TestClient(result.app) as client:
        h = _token(client)
        services = client.get(f"{V1}/status/services", headers=h)
        attention = client.get(f"{V1}/attention", headers=h)
    assert services.status_code == 200
    items = services.json()["items"]
    # failing first, then by name; ``events``, ``cache`` and what the admin plugin's update check reads are listed from the start (contract 37)
    assert [s["id"] for s in items] == ["mail", "cache", "events", "plugin-store", "push", "pypi-registry"]
    assert set(items[0]) == {"id", "name", "description", "state", "lastOkAt", "lastFailureAt", "lastError",
                             "failuresInRow", "since", "checks24h", "failures24h"}
    body = attention.json()
    assert set(body) == {"items", "generatedAt"}
    assert body["items"][0]["title"] == "Mail failing"


def test_the_routes_need_sign_in():
    result, _ = _server()
    with TestClient(result.app) as client:
        assert client.get(f"{V1}/status/services").status_code == 401
        assert client.get(f"{V1}/attention").status_code == 401


def test_the_routes_and_the_command_need_admin_access_on_a_protected_server():
    result = create_cli_server()
    users = protect(result)
    admin = CliAdminBuilder().set_credentials("admin", "pass").set_jwt_secret("secret-for-server-health-tests-xx").set_users_plugin(users).build(
        AdminBuildDeps(registry=result.registry, event_socket_manager=result.event_socket_manager, builder=result.builder),
    )
    admin.log_buffer.uninstall_handler()
    result.mount_plugin(admin)
    result.service_health.report_failure("mail", "down")
    with TestClient(result.app) as client:
        tokens = add_users(client, {"runner": ["commands:execute"], "admin": ["commands:execute", "admin:access"]})
        bearer = {u: {"Authorization": f"Bearer {t}"} for u, t in tokens.items()}
        for path in ("/status/services", "/attention"):
            assert client.get(f"{V1}{path}").status_code == 401
            assert client.get(f"{V1}{path}", headers=bearer["runner"]).status_code == 403
            assert client.get(f"{V1}{path}", headers=bearer["admin"]).status_code == 200
        assert run_command(client, result, "attention", tokens["runner"]).status == 403
        out = run_command(client, result, "attention", tokens["admin"])
        assert out.status == 200 and "Mail" not in out.plain and "mail failing" in out.plain


def test_the_attention_command_lists_items_or_says_nothing():
    result = create_cli_server()
    with TestClient(result.app) as client:
        assert "Nothing needs attention." in run_command(client, result, "attention").plain
        result.service_health.report_failure("mail", "smtp down")
        result.attention.invalidate()
        out = run_command(client, result, "attention").plain
    assert "mail failing" in out and "smtp down" in out and "error" in out


def test_since_is_when_the_entry_entered_its_current_state():
    clock = Clock()
    health = CliServiceHealth(clock)
    health.register("db", "Database")
    [db] = health.state()
    assert db["since"] == "2027-01-15T08:00:00.000Z"
    clock.now += 1
    health.report_ok("db")
    clock.now += 1
    health.report_ok("db")
    assert health.state()[0]["since"] == "2027-01-15T08:00:01.000Z"
    clock.now += 1
    health.report_failure("db", "down")
    clock.now += 1
    health.report_failure("db", "still down")
    assert health.state()[0]["since"] == "2027-01-15T08:00:03.000Z"
