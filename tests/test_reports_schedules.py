"""Schedules as jobs, their runs and delivery (hook, messaging with attachments or links), the API/worker split and the retention
cleanup (ported from the Node reference ``reports-schedules.test.ts``)."""

from __future__ import annotations

import asyncio
import base64
import os
import shutil
from datetime import datetime, timezone
from typing import Any

import pytest

from qodalis_cli.services.cli_event_bus import CliEventBus
from qodalis_cli_reports import CliReportsBuilder, MemoryReportsStore, ReportError
from qodalis_cli_reports.service import schedule_job_id

from .messaging_helpers import FakeProvider, build as build_messaging
from .reports_schedule_helpers import FILES, FakeScheduler, Harness, schedule_body, sales_report, start

BASE = "https://qcli.test"


@pytest.fixture
async def harnesses():
    made: list[Harness] = []

    async def make(**kwargs: Any) -> Harness:
        h = await start(**kwargs)
        made.append(h)
        return h

    yield make
    for h in made:
        await h.dispose()
        shutil.rmtree(h.dir, ignore_errors=True)


def link_path(url: str) -> str:
    assert url.startswith(BASE)
    return url[len(BASE):]


class TestApi:
    async def test_without_the_jobs_plugin_they_answer_409_jobs_unavailable(self, harnesses):
        h = await harnesses(scheduler=False)
        for method, path, body in (("get", "/sales/schedules", None), ("post", "/sales/schedules", schedule_body())):
            res = await h.api(method, path, body)
            assert (res.status_code, res.json()["code"]) == (409, "jobs_unavailable")
        assert h.plugin.capabilities()["reports"]["schedules"] is False

    async def test_each_enabled_schedule_is_a_job_kept_in_step_with_the_schedule(self, harnesses):
        h = await harnesses()
        created = await h.api("post", "/sales/schedules", schedule_body())
        assert created.status_code == 201
        sid = created.json()["id"]
        assert h.plugin.capabilities()["reports"]["schedules"] is True
        job = h.scheduler.jobs[schedule_job_id(sid)]
        o = job.options
        assert (o.id, o.group, o.tags, o.schedule, o.time_zone, o.overlap_policy, o.max_retries, o.enabled) == (
            f"reports:schedule:{sid}", "reports", ["reports", "report:sales"], "0 9 * * 1", "Europe/Chisinau", "skip", 0, True)
        assert len((await h.api("get", "/sales/schedules")).json()) == 1

        await h.api("put", f"/sales/schedules/{sid}", {"cron": "30 8 * * *"})
        assert h.scheduler.updates == [(f"reports:schedule:{sid}", {"schedule": "30 8 * * *", "time_zone": "Europe/Chisinau"})]
        await h.api("put", f"/sales/schedules/{sid}", {"timeZone": "UTC"})
        assert h.scheduler.updates[-1] == (f"reports:schedule:{sid}", {"schedule": "30 8 * * *", "time_zone": "UTC"})
        await h.api("put", f"/sales/schedules/{sid}", {"enabled": False})
        assert job.paused is True
        await h.api("put", f"/sales/schedules/{sid}", {"enabled": True})
        assert job.paused is False
        # a change of the name alone touches no job option
        n = len(h.scheduler.updates)
        await h.api("put", f"/sales/schedules/{sid}", {"name": "Renamed"})
        assert len(h.scheduler.updates) == n

        assert (await h.api("delete", f"/sales/schedules/{sid}")).status_code == 204
        assert h.scheduler.jobs == {}
        events = [a["event"] for a in h.audit]
        assert {"reports.schedule.create", "reports.schedule.update", "reports.schedule.delete"} <= set(events)

        # a disabled schedule starts paused; deleting the report removes its schedules and jobs
        off = (await h.api("post", "/sales/schedules", schedule_body(enabled=False))).json()
        assert h.scheduler.jobs[schedule_job_id(off["id"])].paused is True
        await h.api("delete", "/sales")
        assert h.scheduler.jobs == {}

    async def test_validates_the_schedule(self, harnesses):
        h = await harnesses()

        async def bad(over: dict, code: str, path: str | None = None) -> None:
            res = await h.api("post", "/sales/schedules", schedule_body(**over))
            body = res.json()
            assert (res.status_code, body["code"]) == (400, code), over
            if path:
                assert body["path"] == path, over

        await bad({"name": ""}, "invalid_definition", "name")
        await bad({"cron": "* * * *"}, "invalid_definition", "cron")
        await bad({"cron": "99 9 * * 1"}, "invalid_definition", "cron")
        await bad({"timeZone": "Mars/Phobos"}, "invalid_definition", "timeZone")
        await bad({"formats": []}, "invalid_definition", "formats")
        await bad({"formats": ["pdf"]}, "format_unavailable")
        await bad({"params": {"range": "someday"}}, "invalid_parameter")
        await bad({"delivery": {"kind": "sms"}}, "invalid_definition", "delivery.kind")
        await bad({"delivery": {"kind": "messaging", "channel": "fax", "to": ["a@b.co"]}}, "invalid_definition", "delivery.channel")
        await bad({"delivery": {"kind": "messaging", "channel": "email", "to": []}}, "invalid_definition", "delivery.to")
        assert (await h.api("get", "/sales/schedules/nope")).status_code in (404, 405)
        assert (await h.api("put", "/sales/schedules/nope", {})).json()["code"] == "not_found"
        assert (await h.api("post", "/sales/schedules/nope/run-now")).json()["code"] == "not_found"
        assert (await h.api("post", "/nope/schedules", schedule_body())).json()["code"] == "not_found"
        # every channel the contract names is accepted
        for channel in ("email", "sms", "push", "chat"):
            ok = await h.api("post", "/sales/schedules", schedule_body(delivery={"kind": "messaging", "channel": channel, "to": ["x"]}))
            assert ok.status_code == 201, channel
            assert ok.json()["delivery"] == {"kind": "messaging", "channel": channel, "to": ["x"], "attach": False}

    async def test_a_schedule_of_another_report_is_not_found(self, harnesses):
        h = await harnesses()
        await h.api("post", "/", sales_report(id="other", title="Other"))
        sid = (await h.api("post", "/sales/schedules", schedule_body())).json()["id"]
        assert (await h.api("put", f"/other/schedules/{sid}", {"name": "x"})).json()["code"] == "not_found"
        assert (await h.api("delete", f"/other/schedules/{sid}")).json()["code"] == "not_found"


class TestRealScheduler:
    async def test_the_jobs_of_the_jobs_plugin_follow_the_schedule(self, harnesses):
        from qodalis_cli_jobs import CliJobsBuilder

        jobs = CliJobsBuilder().build()
        h = await harnesses(scheduler=False, configure=lambda b, _h: b.use_jobs(jobs.scheduler))
        await jobs.scheduler.start()
        try:
            sid = (await h.api("post", "/sales/schedules", schedule_body())).json()["id"]
            job_id = schedule_job_id(sid)
            reg = jobs.scheduler.registrations[job_id]
            assert (reg.options.group, reg.options.tags, reg.options.time_zone, reg.status) == ("reports", ["reports", "report:sales"], "Europe/Chisinau", "active")
            await h.api("put", f"/sales/schedules/{sid}", {"cron": "30 8 * * *", "timeZone": "UTC"})
            assert (reg.options.schedule, reg.options.time_zone) == ("30 8 * * *", "UTC")
            await h.api("put", f"/sales/schedules/{sid}", {"enabled": False})
            assert reg.status == "paused"
            await h.api("put", f"/sales/schedules/{sid}", {"enabled": True})
            assert reg.status == "active"
            # a trigger runs the report through the real scheduler
            await jobs.scheduler.trigger(job_id)
            for _ in range(100):
                if (await h.api("get", "/sales/schedules")).json()[0]["lastStatus"]:
                    break
                await asyncio.sleep(0.02)
            assert (await h.api("get", "/sales/schedules")).json()[0]["lastStatus"] == "completed"
            await h.api("delete", f"/sales/schedules/{sid}")
            assert job_id not in jobs.scheduler.registrations
            off = (await h.api("post", "/sales/schedules", schedule_body(enabled=False))).json()
            assert jobs.scheduler.registrations[schedule_job_id(off["id"])].status == "paused"
            # enabling it later starts the job
            await h.api("put", f"/sales/schedules/{off['id']}", {"enabled": True})
            assert jobs.scheduler.registrations[schedule_job_id(off["id"])].status == "active"
        finally:
            await jobs.scheduler.stop()


class TestRuns:
    async def test_a_scheduled_run_resolves_presets_now_in_the_zone_keeps_rows_makes_each_format_and_records_the_outcome(self, harnesses):
        h = await harnesses()
        s = (await h.api("post", "/sales/schedules", schedule_body())).json()
        h.clock.now = datetime(2026, 12, 21, 7, 0, tzinfo=timezone.utc)
        props = await h.scheduler.run(schedule_job_id(s["id"]))
        assert props["status"] == "completed"
        run_id = str(props["runId"])
        run = (await h.api("get", f"/sales/runs/{run_id}")).json()
        assert (run["trigger"], run["rowsKept"], run["user"], run["timeZone"]) == ("schedule", True, "schedule:Weekly", "Europe/Chisinau")
        assert run["params"]["range"] == {"from": "2026-12-14T22:00:00.000Z", "to": "2026-12-21T22:00:00.000Z"}
        assert sorted(f["format"] for f in run["files"]) == ["csv", "html"]
        assert os.path.exists(os.path.join(h.dir, "files", run_id, "sales-2026-12-21-0900.html"))
        stored = (await h.api("get", "/sales/schedules")).json()[0]
        assert (stored["lastRunId"], stored["lastStatus"], stored["lastRunAt"]) == (run_id, "completed", "2026-12-21T07:00:00.000Z")
        # run-now does the same inline
        now = await h.api("post", f"/sales/schedules/{s['id']}/run-now")
        assert (now.status_code, now.json()["trigger"]) == (200, "schedule")
        assert any(a["event"] == "reports.schedule.run" for a in h.audit)

    async def test_a_failed_run_fails_the_job_and_records_it(self, harnesses):
        h = await harnesses()
        s = (await h.api("post", "/sales/schedules", schedule_body())).json()
        h.fail = "db down"
        with pytest.raises(ReportError, match="db down"):
            await h.scheduler.run(schedule_job_id(s["id"]))
        stored = (await h.api("get", "/sales/schedules")).json()[0]
        assert stored["lastStatus"] == "failed" and stored["lastRunId"]

    async def test_run_now_answers_run_failed_500_and_delivery_failed_502(self, harnesses):
        class Hook:
            def deliver(self, run: Any, files: Any, schedule: Any) -> None:
                raise RuntimeError("mail relay down")

        h = await harnesses(configure=lambda b, _h: b.use_delivery(Hook()))
        s = (await h.api("post", "/sales/schedules", schedule_body())).json()
        h.fail = "db down"
        r = await h.api("post", f"/sales/schedules/{s['id']}/run-now")
        assert r.status_code == 500 and r.json()["code"] == "run_failed" and "db down" in r.json()["error"]
        h.fail = None
        hooked = (await h.api("post", "/sales/schedules", schedule_body(delivery={"kind": "hook"}))).json()
        r = await h.api("post", f"/sales/schedules/{hooked['id']}/run-now")
        assert r.status_code == 502 and r.json()["code"] == "delivery_failed" and "mail relay down" in r.json()["error"]

    async def test_partial_is_not_a_failure(self, harnesses):
        report = sales_report(id="mix", title="Mix")
        report["datasets"].append({"id": "bad", "source": {"provider": "code", "source": "mix.bad"}})

        def configure(b: CliReportsBuilder, _h: Harness) -> None:
            def bad(_p: Any, _c: Any) -> Any:
                raise RuntimeError("one dataset down")

            b.add_data_source("mix.bad", bad)

        h = await harnesses(configure=configure, definition=report)
        s = (await h.api("post", "/mix/schedules", schedule_body(formats=["json"]))).json()
        props = await h.scheduler.run(schedule_job_id(s["id"]))
        assert props["status"] == "partial"
        assert (await h.api("get", "/mix/schedules")).json()[0]["lastStatus"] == "partial"

    async def test_a_schedule_whose_report_is_gone_fails_the_job_and_records_it(self, harnesses):
        h = await harnesses()
        s = (await h.api("post", "/sales/schedules", schedule_body())).json()
        await h.service.store.delete_definition("sales")  # behind the service's back: no cascade
        with pytest.raises(ReportError, match="does not exist"):
            await h.scheduler.run(schedule_job_id(s["id"]))
        stored = await h.service.store.get_schedule(s["id"])
        assert stored["lastStatus"] == "failed" and stored["lastRunId"] is None
        with pytest.raises(ReportError, match="does not exist"):
            await h.service.run_schedule("missing-schedule")


class TestHookDelivery:
    async def test_the_host_gets_the_run_the_files_and_the_schedule(self, harnesses):
        delivered: list[tuple] = []

        class Hook:
            def deliver(self, run: Any, files: Any, schedule: Any) -> None:
                delivered.append((run, files, schedule))

        h = await harnesses(configure=lambda b, _h: b.use_delivery(Hook()).public_base_url(BASE))
        s = (await h.api("post", "/sales/schedules", schedule_body(delivery={"kind": "hook"}))).json()
        assert h.plugin.capabilities()["reports"]["delivery"] == ["hook"]
        await h.scheduler.run(schedule_job_id(s["id"]))
        assert len(delivered) == 1
        run, files, schedule = delivered[0]
        assert schedule["id"] == s["id"] and run["trigger"] == "schedule"
        assert [(f.format, f.name) for f in files] == [("csv", "sales-2026-12-19-1230.csv"), ("html", "sales-2026-12-19-1230.html")]
        assert "Day,Amount" in files[0].bytes.decode()
        assert files[0].size == len(files[0].bytes) and files[0].content_type.startswith("text/csv")
        assert files[1].url.startswith(f"{BASE}{FILES}/")
        # the link in the delivery works
        res = await h.client.get(link_path(files[1].url))
        assert res.status_code == 200 and "text/html" in res.headers["content-type"]

    async def test_an_async_hook_is_awaited(self, harnesses):
        seen: list[str] = []

        class Hook:
            async def deliver(self, run: Any, files: Any, schedule: Any) -> None:
                await asyncio.sleep(0)
                seen.append(schedule["name"])

        h = await harnesses(configure=lambda b, _h: b.use_delivery(Hook()))
        s = (await h.api("post", "/sales/schedules", schedule_body(delivery={"kind": "hook"}))).json()
        await h.scheduler.run(schedule_job_id(s["id"]))
        assert seen == ["Weekly"]

    async def test_a_hook_that_throws_records_delivery_failed(self, harnesses):
        class Hook:
            def deliver(self, run: Any, files: Any, schedule: Any) -> None:
                raise RuntimeError("mail relay down")

        h = await harnesses(configure=lambda b, _h: b.use_delivery(Hook()))
        s = (await h.api("post", "/sales/schedules", schedule_body(delivery={"kind": "hook"}))).json()
        with pytest.raises(ReportError, match="mail relay down"):
            await h.scheduler.run(schedule_job_id(s["id"]))
        assert (await h.api("get", "/sales/schedules")).json()[0]["lastStatus"] == "delivery_failed"

    async def test_a_hook_schedule_without_a_registered_hook_fails_the_job_and_delivery_none_only_stores(self, harnesses):
        h = await harnesses()
        s = (await h.api("post", "/sales/schedules", schedule_body(delivery={"kind": "hook"}))).json()
        with pytest.raises(ReportError, match="delivery hook"):
            await h.scheduler.run(schedule_job_id(s["id"]))
        assert (await h.api("get", "/sales/schedules")).json()[0]["lastStatus"] == "delivery_failed"
        await h.api("put", f"/sales/schedules/{s['id']}", {"delivery": None})
        assert (await h.scheduler.run(schedule_job_id(s["id"])))["status"] == "completed"


async def messaging_env(harnesses: Any, supports: bool, **options: Any):
    provider = FakeProvider("p1")
    provider.attachments = supports  # type: ignore[attr-defined]
    plugin = build_messaging("memory", None, provider, **options)
    await plugin.start()
    h = await harnesses(messaging=plugin.service, configure=lambda b, _h: b.public_base_url(BASE))
    return h, provider, plugin.service


class TestMessagingDelivery:
    async def test_attaches_the_files_when_the_provider_supports_attachments(self, harnesses):
        h, p, service = await messaging_env(harnesses, True)
        s = (await h.api("post", "/sales/schedules", schedule_body(delivery={"kind": "messaging", "channel": "email", "to": ["ana@example.com"], "attach": True}))).json()
        caps = h.plugin.capabilities()["reports"]
        assert caps["delivery"] == ["messaging"] and caps["attachments"] is True
        await h.scheduler.run(schedule_job_id(s["id"]))
        await service.tick()
        assert len(p.sent) == 1
        sent = p.sent[0]
        assert (sent.channel, sent.to, sent.subject) == ("email", ["ana@example.com"], "Sales — 2026-12-19")
        assert "Total: 15" in sent.text
        assert "sales-2026-12-19-1230.csv" in sent.text
        assert "https://" not in sent.text
        assert [(a.name, a.content_type) for a in sent.attachments] == [("sales-2026-12-19-1230.csv", "text/csv"), ("sales-2026-12-19-1230.html", "text/html")]
        assert "2026-12-14T10:00:00Z,10" in base64.b64decode(sent.attachments[0].content).decode()
        # the template is registered once and visible in the messaging service
        assert ("reports.run.delivered", "email", "en") in service.defaults and ("reports.run.delivered", "chat", "en") in service.defaults

    async def test_sends_signed_links_when_the_provider_cannot_send_attachments(self, harnesses):
        h, p, service = await messaging_env(harnesses, False)
        s = (await h.api("post", "/sales/schedules", schedule_body(delivery={"kind": "messaging", "channel": "email", "to": ["ana@example.com"], "attach": True}))).json()
        assert h.plugin.capabilities()["reports"]["attachments"] is False
        await h.scheduler.run(schedule_job_id(s["id"]))
        await service.tick()
        sent = p.sent[0]
        assert list(sent.attachments or []) == []
        import re

        links = re.findall(rf"{re.escape(BASE)}/api/qcli/reports/files/\S+", sent.text)
        assert len(links) == 2
        assert (await h.client.get(link_path(links[0]))).status_code == 200

    async def test_attach_false_sends_links_even_when_attachments_are_supported(self, harnesses):
        h, p, service = await messaging_env(harnesses, True)
        s = (await h.api("post", "/sales/schedules", schedule_body(delivery={"kind": "messaging", "channel": "email", "to": ["ana@example.com"], "attach": False}))).json()
        await h.scheduler.run(schedule_job_id(s["id"]))
        await service.tick()
        sent = p.sent[0]
        assert list(sent.attachments or []) == [] and sent.text.count(f"{BASE}/api/qcli/reports/files/") == 2

    async def test_user_recipients_go_to_the_user_one_send_each_and_addresses_in_one_send(self, harnesses):
        provider = FakeProvider("p1")
        resolved: list[tuple] = []

        def resolver(user_id: str, channel: str) -> list[str]:
            resolved.append((user_id, channel))
            return [f"{user_id}@example.com"]

        plugin = build_messaging("memory", None, provider, set_recipient_resolver=resolver)
        await plugin.start()
        h = await harnesses(messaging=plugin.service, configure=lambda b, _h: b.public_base_url(BASE))
        s = (await h.api("post", "/sales/schedules", schedule_body(delivery={"kind": "messaging", "channel": "email", "to": ["user:u1", "lead@example.com", "user:u2", "ops@example.com"], "attach": False}))).json()
        await h.scheduler.run(schedule_job_id(s["id"]))
        await plugin.service.tick()
        assert resolved == [("u1", "email"), ("u2", "email")]
        assert sorted(tuple(m.to) for m in provider.sent) == [("lead@example.com", "ops@example.com"), ("u1@example.com",), ("u2@example.com",)]

    async def test_the_send_calls_carry_the_template_and_user_id(self, harnesses):
        calls: list[dict] = []

        class Spy:
            async def send(self, message: dict) -> None:
                calls.append(message)

            def supports_attachments(self, channel: str) -> bool:
                return False

            def register_template(self, template: Any) -> None:
                calls.append({"registered": (template.key, template.channel)})

        h = await harnesses(messaging=Spy(), configure=lambda b, _h: b.public_base_url(BASE))
        s = (await h.api("post", "/sales/schedules", schedule_body(delivery={"kind": "messaging", "channel": "chat", "to": ["user:u1", "@room", "user:u2"], "attach": False}))).json()
        await h.scheduler.run(schedule_job_id(s["id"]))
        sends = [c for c in calls if "registered" not in c]
        assert [(c["channel"], c.get("to"), c.get("userId"), c["template"]) for c in sends] == [
            ("chat", ["@room"], None, "reports.run.delivered"), ("chat", None, "u1", "reports.run.delivered"), ("chat", None, "u2", "reports.run.delivered")]
        assert [c["registered"] for c in calls if "registered" in c] == [("reports.run.delivered", "email"), ("reports.run.delivered", "chat")]
        data = sends[0]["data"]
        assert data["report"] == {"id": "sales", "title": "Sales"} and data["attached"] is False
        assert data["stats"] == [{"label": "Total", "value": "15"}]

    async def test_a_missing_messaging_plugin_fails_the_delivery(self, harnesses):
        h = await harnesses()
        s = (await h.api("post", "/sales/schedules", schedule_body(delivery={"kind": "messaging", "channel": "email", "to": ["a@b.co"], "attach": False}))).json()
        with pytest.raises(ReportError, match="messaging plugin"):
            await h.scheduler.run(schedule_job_id(s["id"]))
        assert (await h.api("get", "/sales/schedules")).json()[0]["lastStatus"] == "delivery_failed"

    async def test_without_a_public_base_url_and_no_request_the_text_has_no_links_and_it_warns_once(self, harnesses, caplog):
        provider = FakeProvider("p1")
        provider.attachments = False  # type: ignore[attr-defined]
        plugin = build_messaging("memory", None, provider)
        await plugin.start()
        h = await harnesses(messaging=plugin.service)
        s = (await h.api("post", "/sales/schedules", schedule_body(delivery={"kind": "messaging", "channel": "email", "to": ["ana@example.com"], "attach": False}))).json()
        with caplog.at_level("WARNING"):
            await h.scheduler.run(schedule_job_id(s["id"]))
            await h.scheduler.run(schedule_job_id(s["id"]))
        await plugin.service.tick()
        assert len(provider.sent) == 2
        for sent in provider.sent:
            assert "http" not in sent.text and "sales-2026-12-19-1230.csv" in sent.text
        assert len([r for r in caplog.records if "publicBaseUrl" in r.getMessage()]) == 1

    async def test_the_capture_provider_keeps_the_attachments(self, harnesses):
        from qodalis_cli_messaging import CliMessagingBuilder

        from .test_messaging_store import make_store

        plugin = CliMessagingBuilder().use_store(make_store("memory")).tick_seconds(0).discover_provider_packages(False).dev_provider("capture").build()
        await plugin.start()
        h = await harnesses(messaging=plugin.service)
        s = (await h.api("post", "/sales/schedules", schedule_body(delivery={"kind": "messaging", "channel": "email", "to": ["ana@example.com"], "attach": True}))).json()
        await h.scheduler.run(schedule_job_id(s["id"]))
        await plugin.service.tick()
        from qodalis_cli_messaging.service import SYSTEM_CALLER

        items = (await plugin.service.list_capture(SYSTEM_CALLER))["items"]
        assert len(items) == 1
        assert [a["name"] for a in items[0]["attachments"]] == ["sales-2026-12-19-1230.csv", "sales-2026-12-19-1230.html"]


class TestSplitApiAndWorker:
    async def test_only_the_process_with_background_work_registers_the_jobs_and_it_reloads_on_the_event(self, harnesses):
        store = MemoryReportsStore()
        bus = CliEventBus()
        h = await harnesses(configure=lambda b, _h: b.use_store(store).background(False).set_event_bus(bus))
        worker_scheduler = FakeScheduler()
        worker = CliReportsBuilder().use_store(store).use_jobs(worker_scheduler).set_console_dir(False).set_event_bus(bus).build()
        await worker.start()
        worker.service.attach_event_bus(bus)
        try:
            s = (await h.api("post", "/sales/schedules", schedule_body())).json()
            assert h.scheduler.jobs == {}
            assert list(worker_scheduler.jobs) == [schedule_job_id(s["id"])]
            # a code-only API process keeps its own definitions; the worker finds the report by the stored schedule only
            await h.api("delete", f"/sales/schedules/{s['id']}")
            assert worker_scheduler.jobs == {}
            # a reload (the 5-minute timer does the same call) picks up a change made while no event arrived,
            # and removes the job of a schedule that is gone
            late = {**s, "id": "late"}
            await store.save_schedule(late)
            await worker.service.sync_jobs()
            assert list(worker_scheduler.jobs) == [schedule_job_id("late")]
            await store.delete_schedule("late")
            await worker.service.sync_jobs()
            assert worker_scheduler.jobs == {}
        finally:
            worker.dispose()

    async def test_the_worker_registers_the_stored_schedules_when_it_starts(self, harnesses):
        store = MemoryReportsStore()
        h = await harnesses(configure=lambda b, _h: b.use_store(store).background(False))
        s = (await h.api("post", "/sales/schedules", schedule_body())).json()
        scheduler = FakeScheduler()
        worker = CliReportsBuilder().use_store(store).use_jobs(scheduler).set_console_dir(False).build()
        try:
            await worker.start()
            for _ in range(50):
                if scheduler.jobs:
                    break
                await asyncio.sleep(0.01)
            assert list(scheduler.jobs) == [schedule_job_id(s["id"])]
        finally:
            worker.dispose()

    async def test_without_background_no_cleanup_runs_and_no_event_is_followed(self, harnesses):
        store = MemoryReportsStore()
        bus = CliEventBus()
        h = await harnesses(configure=lambda b, _h: b.use_store(store).background(False))
        h.service.attach_event_bus(bus)
        assert bus._subscriptions == []  # type: ignore[attr-defined]
        assert h.service._tasks == []  # noqa: SLF001
        await h.api("get", "/sales/export?format=json")
        h.clock.now = datetime(2027, 3, 1, tzinfo=timezone.utc)
        await h.service.start()
        await asyncio.sleep(0.05)
        assert (await h.api("get", "/sales/runs")).json()["total"] == 1  # nobody cleaned it up

    async def test_attach_event_bus_replaces_the_previous_subscription_and_dispose_drops_it(self, harnesses):
        bus = CliEventBus()
        h = await harnesses()
        h.service.attach_event_bus(bus)
        h.service.attach_event_bus(bus)
        assert len(bus._subscriptions) == 1  # type: ignore[attr-defined]
        h.service.dispose()
        assert bus._subscriptions == []  # type: ignore[attr-defined]


class TestRetention:
    async def test_the_cleanup_drops_the_runs_and_the_files_older_than_the_retention(self, harnesses):
        h = await harnesses(retention_days=1)
        assert (await h.api("get", "/sales/export?format=json")).status_code == 200
        run_id = (await h.api("get", "/sales/runs")).json()["items"][0]["id"]
        assert os.path.isdir(os.path.join(h.dir, "files", run_id))
        h.clock.now = datetime(2026, 12, 21, tzinfo=timezone.utc)
        assert await h.service.cleanup() == 1
        assert (await h.api("get", "/sales/runs")).json()["total"] == 0
        assert not os.path.exists(os.path.join(h.dir, "files", run_id))
        assert await h.service.cleanup() == 0

    async def test_the_cleanup_also_runs_at_start(self, harnesses):
        h = await harnesses(retention_days=1)
        await h.api("get", "/sales/export?format=json")
        h.clock.now = datetime(2026, 12, 21, tzinfo=timezone.utc)
        h.service._started = False  # noqa: SLF001 - start again as a fresh process would
        await h.service.start()
        for _ in range(50):
            if (await h.api("get", "/sales/runs")).json()["total"] == 0:
                break
            await asyncio.sleep(0.01)
        assert (await h.api("get", "/sales/runs")).json()["total"] == 0
