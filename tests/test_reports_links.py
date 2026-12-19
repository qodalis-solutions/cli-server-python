"""Signed download links (contract decision 16): absolute from the request or ``public_base_url``, tamper and expiry, bounds on the
lifetime, constant-time comparison, no sign-in, files made on demand from kept rows.  Ported from the Node ``reports-links`` tests."""

from __future__ import annotations

import base64
import hmac
import os
import re
from types import SimpleNamespace

import pytest

from qodalis_cli_reports import service as service_module

from .reports_helpers import ADMIN, EVERYTHING, FILES, build_plugin, client_of, sample_report


async def start(tmp_path, **options):
    h = build_plugin(str(tmp_path), **options)
    c = client_of(h.plugin, headers=EVERYTHING)
    await c.__aenter__()
    assert (await c.post(ADMIN, json=sample_report())).status_code == 201
    return SimpleNamespace(h=h, c=c, clock=h.clock, dir=str(tmp_path), service=h.service)


@pytest.fixture()
async def env(tmp_path):
    e = await start(tmp_path)
    yield e
    await e.c.__aexit__(None, None, None)


async def exported_run(env, fmt="csv") -> str:
    await env.c.get(f"{ADMIN}/sales/export?format={fmt}")
    return (await env.c.get(f"{ADMIN}/sales/runs")).json()["items"][0]["id"]


async def make_link(env, headers=None, **body) -> dict:
    run_id = await exported_run(env)
    res = await env.c.post(f"{ADMIN}/sales/runs/{run_id}/link", headers={**EVERYTHING, **(headers or {})}, json={"format": "csv", **body})
    assert res.status_code == 201, res.text
    return res.json()


def path_of(url: str) -> str:
    return re.sub(r"^https?://[^/]+", "", url)


def b64u(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


# ------------------------------------------------------------ absolute URLs


async def test_the_link_is_built_from_the_request_origin_and_works(env):
    link = await make_link(env, {"Host": "qcli.example.com:8443"})
    assert re.fullmatch(r"http://qcli\.example\.com:8443/api/qcli/reports/files/[\w.-]+", link["url"])
    local = await make_link(env)
    assert re.fullmatch(r"http://test/api/qcli/reports/files/[\w.-]+", local["url"])
    assert (await env.c.get(path_of(local["url"]), headers={"X-User": "", "X-Perms": ""})).status_code == 200


@pytest.fixture()
def trusted_proxy():
    from qodalis_cli.services.cli_command_executor_service import set_trust_proxy

    set_trust_proxy(True)
    yield
    set_trust_proxy(False)


async def test_untrusted_forwarded_headers_are_ignored(env):
    link = await make_link(env, {"Host": "real.example.com", "X-Forwarded-Proto": "https", "X-Forwarded-Host": "evil.example.com"})
    assert link["url"].startswith("http://real.example.com/api/qcli/reports/files/")


async def test_forwarded_proto_and_host_win_over_the_host_header(env, trusted_proxy):
    link = await make_link(env, {"X-Forwarded-Proto": "https", "X-Forwarded-Host": "cli.example.com"})
    assert link["url"].startswith("https://cli.example.com/api/qcli/reports/files/")
    # the first of a comma-separated list, as a proxy chain sends it
    chained = await make_link(env, {"X-Forwarded-Proto": "https, http", "X-Forwarded-Host": "edge.example.com, inner:8000"})
    assert chained["url"].startswith("https://edge.example.com/api/")


@pytest.mark.parametrize("proto,host,origin", [
    ("https", "cli.example.com:443", "https://cli.example.com"),
    ("http", "cli.example.com:80", "http://cli.example.com"),
    ("https", "cli.example.com:8443", "https://cli.example.com:8443"),
    ("http", "cli.example.com:443", "http://cli.example.com:443"),
])
async def test_the_default_port_of_the_scheme_is_dropped(env, proto, host, origin, trusted_proxy):
    link = await make_link(env, {"X-Forwarded-Proto": proto, "X-Forwarded-Host": host})
    assert link["url"].startswith(f"{origin}/api/qcli/reports/files/")


async def test_public_base_url_wins_over_the_request(tmp_path):
    env = await start(tmp_path, public_base_url="https://public.example.com/")
    try:
        link = await make_link(env, {"Host": "internal:8047", "X-Forwarded-Host": "other.example.com"})
        assert re.fullmatch(r"https://public\.example\.com/api/qcli/reports/files/[\w.-]+", link["url"])
        assert (await env.c.get(path_of(link["url"]))).status_code == 200
    finally:
        await env.c.__aexit__(None, None, None)


async def test_the_token_has_two_base64url_parts_and_the_url_ends_with_it(env):
    link = await make_link(env)
    payload, sig = link["token"].split(".")
    assert re.fullmatch(r"[A-Za-z0-9_-]+", payload) and re.fullmatch(r"[A-Za-z0-9_-]+", sig)
    assert link["url"].endswith(f"{FILES}/{link['token']}")
    run_id, fmt, expiry = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)).decode().split(".")
    assert (fmt, int(expiry)) == ("csv", int(env.clock.now().timestamp()) + 24 * 3600) and len(run_id) > 10


# ------------------------------------------------------------ tamper, expiry, bounds


async def test_a_tampered_token_is_404_not_found(env):
    link = await make_link(env)
    payload, sig = link["token"].split(".")
    run_id = (await env.c.get(f"{ADMIN}/sales/runs")).json()["items"][0]["id"]
    forged_payload = b64u(f"{run_id}.csv.9999999999")
    other_format = b64u(f"{run_id}.json.{int(env.clock.now().timestamp()) + 3600}")
    for token in (f"{payload}.{sig[:-2]}AA", f"{forged_payload}.{sig}", f"{other_format}.{sig}", "garbage", f"{payload}.", f".{sig}", f"{payload}.{sig}.x", f"{payload}.{sig[:5]}", f"{b64u('x')}.{sig}"):
        res = await env.c.get(f"{FILES}/{token}")
        assert (res.status_code, res.json()["code"]) == (404, "not_found"), token
    assert (await env.c.get(path_of(link["url"]))).status_code == 200


async def test_a_token_signed_with_another_secret_is_refused(tmp_path):
    a = await start(tmp_path / "a", secret="one")
    b = await start(tmp_path / "b", secret="two")
    try:
        link = await make_link(a)
        assert (await a.c.get(path_of(link["url"]))).status_code == 200
        assert (await b.c.get(path_of(link["url"]))).status_code == 404
    finally:
        await a.c.__aexit__(None, None, None)
        await b.c.__aexit__(None, None, None)


async def test_an_expired_link_is_410_link_expired_and_a_bad_signature_is_404_even_when_expired(env):
    link = await make_link(env, expiresInHours=2)
    assert link["expiresAt"] == "2026-12-19T12:30:00.000Z"
    env.clock.set("2026-12-19T12:30:00Z")
    assert (await env.c.get(path_of(link["url"]))).status_code == 200
    env.clock.set("2026-12-19T12:30:01Z")
    expired = await env.c.get(path_of(link["url"]))
    assert (expired.status_code, expired.json()["code"]) == (410, "link_expired")
    payload, sig = link["token"].split(".")
    assert (await env.c.get(f"{FILES}/{payload}.{sig[:-2]}AA")).status_code == 404


async def test_expires_in_hours_defaults_to_24_and_is_at_most_the_retention_times_24(env):
    run_id = await exported_run(env)
    default = (await env.c.post(f"{ADMIN}/sales/runs/{run_id}/link", json={"format": "csv"})).json()
    assert default["expiresAt"] == "2026-12-20T10:30:00.000Z"
    top = await env.c.post(f"{ADMIN}/sales/runs/{run_id}/link", json={"format": "csv", "expiresInHours": 30 * 24})
    assert top.status_code == 201 and top.json()["expiresAt"] == "2027-01-18T10:30:00.000Z"
    for bad in (30 * 24 + 1, 24 * 31, 0, -1, "x", True, [1]):
        res = await env.c.post(f"{ADMIN}/sales/runs/{run_id}/link", json={"format": "csv", "expiresInHours": bad})
        assert (res.status_code, res.json()["code"], res.json()["parameter"]) == (400, "invalid_parameter", "expiresInHours"), bad
    assert (await env.c.post(f"{ADMIN}/sales/runs/{run_id}/link", json={"format": "csv", "expiresInHours": 0.5})).json()["expiresAt"] == "2026-12-19T11:00:00.000Z"


async def test_a_short_retention_lowers_both_the_default_and_the_maximum(tmp_path):
    env = await start(tmp_path, settings={"run_retention_days": 1})
    try:
        run_id = await exported_run(env)
        assert (await env.c.post(f"{ADMIN}/sales/runs/{run_id}/link", json={"format": "csv", "expiresInHours": 24})).status_code == 201
        assert (await env.c.post(f"{ADMIN}/sales/runs/{run_id}/link", json={"format": "csv", "expiresInHours": 25})).json()["code"] == "invalid_parameter"
        assert (await env.c.post(f"{ADMIN}/sales/runs/{run_id}/link", json={"format": "csv"})).json()["expiresAt"] == "2026-12-20T10:30:00.000Z"
    finally:
        await env.c.__aexit__(None, None, None)


async def test_the_signature_is_compared_in_constant_time(env, monkeypatch):
    link = await make_link(env)
    calls = []
    real = hmac.compare_digest

    def spy(a, b):
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(service_module.hmac, "compare_digest", spy)
    assert (await env.c.get(path_of(link["url"]))).status_code == 200
    assert len(calls) == 1 and calls[0][0] == calls[0][1] == link["token"].split(".")[1].encode()
    payload, sig = link["token"].split(".")
    await env.c.get(f"{FILES}/{payload}.{sig[:-2]}AA")
    assert len(calls) == 2 and calls[1][0] != calls[1][1]


def test_the_service_compares_with_hmac_compare_digest_and_never_with_equals():
    import inspect

    source = inspect.getsource(service_module.ReportsService.file_by_token)
    assert "hmac.compare_digest" in source and "== parts[1]" not in source and "parts[1] ==" not in source


# ------------------------------------------------------------ the file behind a link


async def test_the_link_needs_no_sign_in_through_the_files_router_and_downloads_the_file(env):
    link = await make_link(env)
    # a client with no headers at all: the admin API refuses it, the link serves
    async with client_of(env.h.plugin) as anonymous:
        assert (await anonymous.get(f"{ADMIN}/sales")).status_code == 401
        res = await anonymous.get(path_of(link["url"]))
    assert res.status_code == 200
    assert res.headers["content-type"] == "text/csv; charset=utf-8"
    assert res.headers["content-disposition"].startswith('attachment; filename="sales-2026-12-19-1030.csv"')
    assert res.content.decode("utf-8").startswith("﻿Day,Amount\r\n")
    assert res.headers["cache-control"] == "private, no-store"


async def test_the_file_is_made_on_demand_from_the_kept_rows(env):
    run_id = await exported_run(env, "csv")
    calls = len(env.h.explorer.calls)
    assert [f["format"] for f in (await env.c.get(f"{ADMIN}/sales/runs/{run_id}")).json()["files"]] == ["csv"]
    assert not os.path.exists(os.path.join(env.dir, "files", run_id, "sales-2026-12-19-1030.html"))
    link = await make_link_for(env, run_id, "html")
    res = await env.c.get(path_of(link["url"]))
    assert res.status_code == 200 and "<title>Sales</title>" in res.text
    assert res.headers["content-type"] == "text/html; charset=utf-8"
    assert len(env.h.explorer.calls) == calls  # no new query
    assert sorted(f["format"] for f in (await env.c.get(f"{ADMIN}/sales/runs/{run_id}")).json()["files"]) == ["csv", "html"]
    assert os.path.exists(os.path.join(env.dir, "files", run_id, "sales-2026-12-19-1030.html"))
    # a token of a format that exists nowhere is made on demand too, and one the plugin lacks is refused when making the link
    token = env.service.make_token(run_id, "json", int(env.clock.now().timestamp()) + 60)
    assert (await env.c.get(f"{FILES}/{token}")).headers["content-type"] == "application/json; charset=utf-8"
    bad = await env.c.post(f"{ADMIN}/sales/runs/{run_id}/link", json={"format": "pdf"})
    assert (bad.status_code, bad.json()["code"]) == (400, "format_unavailable")


async def make_link_for(env, run_id: str, fmt: str) -> dict:
    res = await env.c.post(f"{ADMIN}/sales/runs/{run_id}/link", json={"format": fmt})
    assert res.status_code == 201, res.text
    return res.json()


async def test_a_link_for_a_run_without_kept_rows_is_404(env):
    run = (await env.c.post(f"{ADMIN}/sales/run", json={})).json()
    res = await env.c.post(f"{ADMIN}/sales/runs/{run['id']}/link", json={"format": "csv"})
    assert (res.status_code, res.json()["code"]) == (404, "not_found")
    # and a signed token made by hand for it serves nothing either
    token = env.service.make_token(run["id"], "csv", int(env.clock.now().timestamp()) + 60)
    served = await env.c.get(f"{FILES}/{token}")
    assert (served.status_code, served.json()["code"]) == (404, "not_found")


async def test_a_link_of_a_deleted_run_or_report_is_404(env):
    link = await make_link(env)
    await env.c.delete(f"{ADMIN}/sales")
    res = await env.c.get(path_of(link["url"]))
    assert (res.status_code, res.json()["code"]) == (404, "not_found")


async def test_links_of_unknown_runs_and_invalid_bodies(env):
    assert (await env.c.post(f"{ADMIN}/sales/runs/nope/link", json={"format": "csv"})).status_code == 404
    assert (await env.c.post(f"{ADMIN}/nope/runs/x/link", json={"format": "csv"})).status_code == 404
    run_id = await exported_run(env)
    assert (await env.c.post(f"{ADMIN}/sales/runs/{run_id}/link", json={})).json()["code"] == "format_unavailable"
    # a token naming a run id with path characters is not served
    token = env.service.make_token("../etc", "csv", int(env.clock.now().timestamp()) + 60)
    assert (await env.c.get(f"{FILES}/{token}")).status_code == 404
