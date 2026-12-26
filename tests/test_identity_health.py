"""Each sign-in provider is in the health list from the start (``identity:<id>``): unknown until its first profile read, failing when it cannot be read (contract 37)."""

from __future__ import annotations

import asyncio

import pytest

from .identity_helpers import FakeProfile, Harness, email

OCTOCAT = FakeProfile(583231, "octocat", "The Octocat", "https://avatars.githubusercontent.com/u/583231", [email("Octo@Example.com")])


@pytest.fixture()
def make():
    made: list[Harness] = []

    def build(**o):
        h = Harness(**o)
        made.append(h)
        return h

    yield build
    for h in made:
        h.close()


def _entry(h: Harness):
    return next((s for s in h.cli.service_health.state() if s["id"] == "identity:github"), None)


def test_the_provider_is_unknown_at_start_ok_after_a_profile_was_read_failing_when_the_exchange_failed_and_ok_again_after(make):
    h = make(sign_up=True)
    entry = _entry(h)
    assert (entry["id"], entry["name"], entry["description"], entry["state"]) == ("identity:github", "Sign-in: GitHub", "GitHub sign-in", "unknown")
    h.fake.token_error = {"error": "server_error"}
    h.sign_in(OCTOCAT)
    assert _entry(h)["state"] == "failing"
    assert "service:identity:github" in [i["id"] for i in h.run(h.cli.attention.get)["items"]]
    h.fake.token_error = None
    h.sign_in(OCTOCAT)
    assert _entry(h)["state"] == "ok"


def test_a_refusal_by_the_person_does_not_fail_the_provider(make):
    h = make()
    started = h.begin()
    h.callback(started.cookie, f"?error=access_denied&state={started.state}")
    assert _entry(h)["state"] == "unknown"


def test_the_entry_leaves_the_list_when_the_plugin_stops(make):
    h = make()
    assert _entry(h) is not None
    h.identity.dispose()
    assert _entry(h) is None
