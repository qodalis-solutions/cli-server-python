"""Each Docker host is in the health list from the start (``docker:<host>``): unknown until the engine answered once, failing when it cannot be reached (contract 37)."""

from __future__ import annotations

import asyncio
import re

from .docker_helpers import DOCKER, start_docker


def _entry(h, host: str = "local"):
    return next((s for s in h.cli.service_health.state() if s["id"] == f"docker:{host}"), None)


def test_the_local_host_is_unknown_at_start_ok_once_the_engine_answered_failing_when_it_cannot_be_reached_and_ok_again_after():
    h = start_docker()
    try:
        entry = _entry(h)
        assert (entry["id"], entry["name"], entry["state"]) == ("docker:local", "Docker: local", "unknown") and entry["description"]
        assert h.client.get(f"{DOCKER}/containers").status_code == 200
        assert _entry(h)["state"] == "ok"
        good = h.settings.endpoint
        h.settings.endpoint = "tcp://127.0.0.1:1"
        h.client.get(f"{DOCKER}/containers")
        entry = _entry(h)
        assert entry["state"] == "failing" and re.search(r"cannot reach Docker", entry["lastError"])
        assert "service:docker:local" in [i["id"] for i in asyncio.run(h.cli.attention.get())["items"]]
        h.settings.endpoint = good
        assert h.client.get(f"{DOCKER}/containers").status_code == 200
        assert _entry(h)["state"] == "ok"
    finally:
        h.close()


def test_an_engine_that_answers_with_an_error_is_reachable_and_the_entry_stays_ok():
    h = start_docker(engine={"fail_requests": [{"method": "GET", "path": re.compile(r"^/containers/json"), "status": 500, "message": "boom"}]})
    try:
        h.client.get(f"{DOCKER}/containers")
        assert _entry(h)["state"] == "ok"
    finally:
        h.close()


def test_the_entry_leaves_the_list_when_the_plugin_stops():
    h = start_docker()
    try:
        h.plugin.dispose()
        assert _entry(h) is None
    finally:
        h.close()


def test_a_request_that_timed_out_after_the_engine_connected_does_not_flip_the_entry_to_failing():
    """Contract 38: only a failed connection means "cannot reach Docker"; a slow answer is a slow answer."""
    h = start_docker(engine={"hang": re.compile(r"^/images/json$")}, settings={"timeout_seconds": 1})
    try:
        assert h.client.get(f"{DOCKER}/containers").status_code == 200
        assert _entry(h)["state"] == "ok"
        res = h.client.get(f"{DOCKER}/images")
        assert (res.status_code, res.json()) == (502, {"error": "cannot reach Docker at local: timed out"})
        assert _entry(h)["state"] == "ok"
    finally:
        h.close()


def test_a_request_that_could_not_connect_still_flips_the_entry_to_failing_whatever_the_error():
    h = start_docker()
    try:
        h.settings.hosts = {"dead": {"endpoint": "tcp://127.0.0.1:1"}}
        assert h.client.get(f"{DOCKER}/containers?host=dead").status_code == 502
        assert _entry(h, "dead")["state"] == "failing"
    finally:
        h.close()


def test_a_host_removed_from_the_settings_leaves_the_list_at_the_next_read_of_the_settings_without_any_request():
    h = start_docker(settings={"hosts": {"other": {"endpoint": "tcp://127.0.0.1:1"}}})
    try:
        assert _entry(h, "other")["state"] == "unknown"
        h.settings.hosts = {}
        h.plugin.service.host_configs()  # what the sampler's watch does every few seconds
        assert _entry(h, "other") is None and _entry(h) is not None
        # a late report from a request still running on the removed host does not bring it back
        h.cli.service_health.report_ok("docker:other")
        assert _entry(h, "other") is None
    finally:
        h.close()
