"""A job's ``time_zone``: the cron is evaluated in that zone (DST included), shown in job info and settable through the API
(the cases of the Node reference ``jobs-timezone.test.ts``)."""

from __future__ import annotations

import asyncio
import datetime

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from qodalis_cli_jobs import CliJobScheduler, CliJobsBuilder, InMemoryJobStorageProvider, InvalidTimeZoneError
from qodalis_cli_jobs.cli_job_scheduler import _next_occurrence, is_valid_time_zone
from qodalis_cli_server_abstractions.jobs import CliJobOptions, ICliJob

UTC = datetime.UTC


def at(text: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))


def occurrence(schedule: str, after: str, zone: str | None) -> str:
    return _next_occurrence(schedule, at(after), zone).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Nothing(ICliJob):
    async def execute_async(self, context, cancellation_event: asyncio.Event) -> None:
        return None


class TestNextOccurrenceWithATimeZone:
    def test_0900_in_chisinau_is_0700_utc_in_winter_and_0600_utc_in_summer(self):
        assert occurrence("0 9 * * *", "2026-01-10T00:00:00Z", "Europe/Chisinau") == "2026-01-10T07:00:00Z"
        assert occurrence("0 9 * * *", "2026-07-10T00:00:00Z", "Europe/Chisinau") == "2026-07-10T06:00:00Z"

    def test_across_the_dst_change_the_local_time_stays_0900(self):
        # Chisinau: UTC+2 until 2026-03-29 03:00, then UTC+3
        before = occurrence("0 9 * * *", "2026-03-28T08:00:00Z", "Europe/Chisinau")
        assert before == "2026-03-29T06:00:00Z"
        assert occurrence("0 9 * * *", before, "Europe/Chisinau") == "2026-03-30T06:00:00Z"
        # New York: forward on 2026-03-08, back on 2026-11-01
        assert occurrence("0 9 * * *", "2026-03-07T20:00:00Z", "America/New_York") == "2026-03-08T13:00:00Z"  # 09:00 EDT
        assert occurrence("0 9 * * *", "2026-03-06T20:00:00Z", "America/New_York") == "2026-03-07T14:00:00Z"  # 09:00 EST
        assert occurrence("0 9 * * *", "2026-11-01T00:00:00Z", "America/New_York") == "2026-11-01T14:00:00Z"
        assert occurrence("0 9 * * *", "2026-10-31T14:30:00Z", "America/New_York") == "2026-11-01T14:00:00Z"  # 09:00 EST

    def test_a_fixed_time_that_happens_twice_runs_once_an_hourly_cron_runs_in_both_passes(self):
        assert occurrence("30 1 * * *", "2026-10-31T12:00:00Z", "America/New_York") == "2026-11-01T05:30:00Z"  # the first 01:30
        assert occurrence("30 1 * * *", "2026-11-01T05:30:00Z", "America/New_York") == "2026-11-02T06:30:00Z"  # not the second 01:30
        assert occurrence("30 1 * * *", "2026-11-01T05:30:00.004Z", "America/New_York") == "2026-11-02T06:30:00Z"  # a timer that fired late
        assert occurrence("0 * * * *", "2026-11-01T05:00:00Z", "America/New_York") == "2026-11-01T06:00:00Z"  # 01:00 EDT, then 01:00 EST
        assert occurrence("0 * * * *", "2026-11-01T06:00:00Z", "America/New_York") == "2026-11-01T07:00:00Z"

    def test_a_time_that_does_not_exist_runs_right_after_the_change(self):
        assert occurrence("30 2 * * *", "2026-03-07T12:00:00Z", "America/New_York") == "2026-03-08T07:00:00Z"  # 02:30 does not exist: 03:00 EDT

    def test_no_zone_is_utc_as_before(self):
        assert occurrence("0 9 * * *", "2026-07-10T00:00:00Z", None) == "2026-07-10T09:00:00Z"

    def test_validates_zones(self):
        assert is_valid_time_zone("Europe/Chisinau") is True
        assert is_valid_time_zone("Mars/Phobos") is False
        assert is_valid_time_zone("") is False
        assert is_valid_time_zone(5) is False
        assert is_valid_time_zone("../etc/passwd") is False


def make() -> CliJobScheduler:
    return CliJobScheduler(InMemoryJobStorageProvider())


class TestJobTimeZoneInTheScheduler:
    async def test_register_validates_it_job_info_shows_it_for_a_cron_job_and_the_next_run_uses_it(self):
        s = make()
        with pytest.raises(ValueError, match="time_zone"):
            s.register(Nothing(), CliJobOptions(id="bad", schedule="0 9 * * *", time_zone="Mars/Phobos"))
        s.register(Nothing(), CliJobOptions(id="ny", schedule="0 9 * * *", time_zone="America/New_York"))
        s.register(Nothing(), CliJobOptions(id="plain", schedule="0 9 * * *"))
        s.register(Nothing(), CliJobOptions(id="every", interval="1h", time_zone="America/New_York"))
        await s.start()
        try:
            ny = s.registrations["ny"]
            expected = _next_occurrence("0 9 * * *", datetime.datetime.now(UTC), "America/New_York")
            assert ny.options.time_zone == "America/New_York"
            assert abs((ny.next_run_at - expected).total_seconds()) < 5
        finally:
            await s.stop()

    async def test_update_options_changes_the_zone_and_an_unknown_zone_is_refused(self):
        s = make()
        s.register(Nothing(), CliJobOptions(id="j", schedule="0 9 * * *"))
        await s.start()
        try:
            await s.update_options("j", time_zone="Asia/Tokyo")
            reg = s.registrations["j"]
            assert reg.options.time_zone == "Asia/Tokyo"
            expected = _next_occurrence("0 9 * * *", datetime.datetime.now(UTC), "Asia/Tokyo")
            assert abs((reg.next_run_at - expected).total_seconds()) < 5
            with pytest.raises(InvalidTimeZoneError):
                await s.update_options("j", time_zone="Mars/Phobos")
            assert reg.options.time_zone == "Asia/Tokyo"
            await s.update_options("j", time_zone=None)
            assert reg.options.time_zone is None
        finally:
            await s.stop()

    async def test_the_missed_run_check_at_start_reads_the_cron_in_the_zone(self):
        s = make()
        s.register(Nothing(), CliJobOptions(id="j", schedule="0 9 * * *", time_zone="Europe/Chisinau"))
        reg = s.registrations["j"]
        reg.last_run_at = at("2026-01-10T06:00:00Z")  # 08:00 in Chisinau: 09:00 local (07:00 UTC) is next
        assert s._due_on_start(reg, at("2026-01-10T06:59:00Z")) is False
        assert s._due_on_start(reg, at("2026-01-10T07:01:00Z")) is True
        reg.options.time_zone = None  # the same cron in UTC is 09:00 UTC
        assert s._due_on_start(reg, at("2026-01-10T07:01:00Z")) is False
        assert s._due_on_start(reg, at("2026-01-10T09:01:00Z")) is True


class TestJobTimeZoneOverHttp:
    async def test_put_sets_the_zone_like_schedule_and_an_invalid_one_is_400_invalid_time_zone(self):
        built = CliJobsBuilder().add_job(Nothing(), CliJobOptions(id="j", name="j", schedule="0 9 * * *")).build()
        app = FastAPI()
        app.include_router(built.router, prefix=built.prefix)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            base = built.prefix
            ok = await c.put(f"{base}/j", json={"timeZone": "Europe/Chisinau", "schedule": "30 8 * * *"})
            assert ok.status_code == 200
            job = (await c.get(f"{base}/j")).json()
            assert (job["timeZone"], job["schedule"]) == ("Europe/Chisinau", "30 8 * * *")
            bad = await c.put(f"{base}/j", json={"timeZone": "Nope/Zone"})
            assert (bad.status_code, bad.json()["code"]) == (400, "INVALID_TIME_ZONE")
            assert (await c.get(f"{base}/j")).json()["timeZone"] == "Europe/Chisinau"
            assert (await c.put(f"{base}/j", json={"description": "x"})).status_code == 200  # leaving it out keeps it
            assert (await c.get(f"{base}/j")).json()["timeZone"] == "Europe/Chisinau"
            assert (await c.put(f"{base}/j", json={"timeZone": None})).status_code == 200
            assert (await c.get(f"{base}/j")).json()["timeZone"] is None

    async def test_job_info_has_no_zone_for_an_interval_job(self):
        built = CliJobsBuilder().add_job(Nothing(), CliJobOptions(id="e", name="e", interval="1h", time_zone="Asia/Tokyo")).build()
        app = FastAPI()
        app.include_router(built.router, prefix=built.prefix)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            assert (await c.get(f"{built.prefix}/e")).json()["timeZone"] is None
