"""The setup wizard of a server plugin installed from the Plugin store (admin plugin): ``setup`` written at install and
listed, the plan and entries before and after the plugin loads, answers kept until it loads (a typed secret in the
vault, never in the file) and written through its settings after, validation errors, finish and skip, grants through the
users plugin's group service, cleanup on removal, and the audit event.  No network, no pip."""

from __future__ import annotations

import json
import os
import sys
from typing import Any, Optional

import pytest

from .server_plugin_helpers import FakeServerNet, forget_fixture_modules
from .setup_wizard_helpers import (
    PROBE_PACKAGE,
    SETUP_BLOCK,
    make_probe_wheel,
    probe_manifest,
)
from .test_server_plugin_marketplace import BASE, Host

PLAIN_PACKAGE = "acme-server-plugin-plain"


def _forget() -> None:
    for name in [m for m in sys.modules if m.startswith("acme_server_plugin_")]:
        del sys.modules[name]
    forget_fixture_modules()


@pytest.fixture(autouse=True)
def _clean_modules():
    _forget()
    yield
    _forget()


@pytest.fixture
def start(tmp_path: Any):
    hosts: list[Host] = []

    def make(data: str = "data", **kwargs: Any) -> Host:
        host = Host(str(tmp_path / data), **kwargs)
        hosts.append(host)
        return host

    yield make
    for h in reversed(hosts):
        if h not in closed:
            h.close()


closed: list[Host] = []


def seeded() -> FakeServerNet:
    net = FakeServerNet()
    net.publish(
        "probe", package=PROBE_PACKAGE, wheel=lambda v: make_probe_wheel(v, manifest=probe_manifest(setup=SETUP_BLOCK)),
    )
    net.publish(
        "plain", package=PLAIN_PACKAGE,
        wheel=lambda v: make_probe_wheel(
            v, package=PLAIN_PACKAGE, name="plain", manifest={"config": {"entries": [{"key": "days", "type": "number", "default": 3}]}},
        ),
    )
    return net


def installed_json(h: Host) -> list[dict[str, Any]]:
    with open(os.path.join(h.dir, "installed.json")) as f:
        return json.load(f)["plugins"]


def answers_file(h: Host) -> str:
    return os.path.join(h.dir, "setup-answers.json")


SETUP = f"{BASE}/installed/probe/setup"


def get(h: Host, url: str, user: Optional[str] = None, **headers: str) -> Any:
    return h.client.get(url, headers={**h.auth(user), **headers})


def put(h: Host, body: dict[str, Any], user: Optional[str] = None, url: str = SETUP) -> Any:
    return h.client.put(url, headers=h.auth(user), json=body)


def post(h: Host, url: str, body: Optional[dict[str, Any]] = None, user: Optional[str] = None) -> Any:
    return h.client.post(url, headers=h.auth(user), json=body or {})


def call(h: Host, fn: Any, *args: Any) -> Any:
    return h.client.portal.call(fn, *args)


def entry(body: dict[str, Any], key: str) -> dict[str, Any]:
    return next(e for e in body["entries"] if e["key"] == key)


def install(start: Any, net: Optional[FakeServerNet] = None, **kwargs: Any) -> tuple[Host, Any]:
    kwargs.setdefault("lifespan", True)
    h = start(net=net or seeded(), **kwargs)
    res = h.install({"name": "probe"})
    assert res.status_code == 202, res.text
    return h, res


# --------------------------------------------------------------------------- state


def test_setup_is_written_at_install_for_a_plugin_with_setup_on_the_result_and_the_list_a_plugin_without_has_none(start):
    h, res = install(start)
    assert res.json()["setup"] == "pending"
    record = installed_json(h)[0]
    assert record["setup"]["state"] == "pending" and record["setup"]["by"] == "admin"
    assert set(record["setup"]) == {"state", "at", "by"}
    plain = h.install({"name": "plain"})
    assert plain.status_code == 202
    assert "setup" not in plain.json()
    listed = {p["name"]: p for p in h.get("/installed").json()}
    assert listed["probe"]["setup"] == "pending"
    assert "setup" not in listed["plain"]
    no_setup = get(h, f"{BASE}/installed/plain/setup")
    assert no_setup.status_code == 404 and no_setup.json()["code"] == "no-setup"
    assert get(h, f"{BASE}/installed/nothing/setup").status_code == 404


def test_a_record_from_before_the_wizard_has_none(start):
    h, _ = install(start)
    records = [{k: v for k, v in r.items() if k != "setup"} for r in installed_json(h)]
    with open(os.path.join(h.dir, "installed.json"), "w") as f:
        json.dump({"plugins": records}, f)
    assert get(h, SETUP).status_code == 404


def test_a_package_without_qodalis_json_has_no_setup_a_broken_or_oversized_one_is_ignored_and_never_fails_the_install(start):
    net = FakeServerNet()
    net.publish("bare", package="acme-server-plugin-bare", wheel=lambda v: make_probe_wheel(v, package="acme-server-plugin-bare", name="bare"))
    net.publish("broken", package="acme-server-plugin-broken", wheel=lambda v: make_probe_wheel(
        v, package="acme-server-plugin-broken", name="broken", manifest_bytes=b"{not json"))
    net.publish("list", package="acme-server-plugin-list", wheel=lambda v: make_probe_wheel(
        v, package="acme-server-plugin-list", name="list", manifest_bytes=b"[1]"))
    net.publish("huge", package="acme-server-plugin-huge", wheel=lambda v: make_probe_wheel(
        v, package="acme-server-plugin-huge", name="huge", manifest_bytes=b'{"x":"' + b"a" * (257 * 1024) + b'"}'))
    h = start(net=net)
    for name in ("bare", "broken", "list", "huge"):
        res = h.install({"name": name})
        assert res.status_code == 202, res.text
        assert "setup" not in res.json()
        assert get(h, f"{BASE}/installed/{name}/setup").status_code == 404


def test_a_malformed_setup_block_is_ignored_the_settings_still_count(start):
    net = FakeServerNet()
    net.publish("probe", package=PROBE_PACKAGE, wheel=lambda v: make_probe_wheel(v, manifest=probe_manifest(setup={"intro": 3, "docs": "http://x"})))
    h = start(net=net)
    assert h.install({"name": "probe"}).json()["setup"] == "pending"
    view = get(h, SETUP).json()
    assert "intro" not in view and "docs" not in view
    assert [s["id"] for s in view["steps"]] == ["connections", "secrets", "settings"]


# --------------------------------------------------------------------------- the plan before the plugin loads


def test_lists_the_steps_the_entries_with_their_defaults_what_is_missing_and_the_intro_in_the_request_language(start):
    h, _ = install(start)
    res = get(h, SETUP)
    assert res.status_code == 200
    body = res.json()
    assert body["name"] == "probe" and body["state"] == "pending"
    assert body["intro"] == "Probe needs a region." and body["docs"] == "https://example.com/probe"
    assert body["steps"] == [
        {"id": "connections", "keys": ["cache"]},
        {"id": "secrets", "keys": ["apiKey"]},
        {"id": "settings", "keys": ["region", "days", "debug"]},
    ]
    assert body["missing"] == ["apiKey", "region"]
    assert (body["applied"], body["preload"], body["restartRequired"]) == (False, True, True)
    assert [e["key"] for e in body["entries"]] == ["cache", "apiKey", "region", "days", "debug"]
    assert entry(body, "days")["value"] == 3 and entry(body, "days")["type"] == "number"
    api_key = entry(body, "apiKey")
    assert (api_key["value"], api_key["isSet"], api_key["sensitive"]) == (None, False, True)
    # the password-signed Console has no users plugin: no permissions step
    assert "permissions" not in body
    ro = get(h, SETUP, **{"Accept-Language": "ro-RO,ro;q=0.9"})
    assert ro.json()["intro"] == "Probe are nevoie de o regiune."


# --------------------------------------------------------------------------- answers before the plugin loads


def test_validates_against_the_manifest_unknown_keys_types_rules_connections(start):
    h, _ = install(start)
    res = put(h, {"values": {"region": "EUROPE", "days": 50, "nope": 1, "cache": "ghost-redis", "debug": "yes"}})
    assert res.status_code == 400
    errors = res.json()["errors"]
    assert sorted(errors) == ["cache", "days", "debug", "nope", "region"]
    assert errors["nope"] == "unknown setting"
    assert errors["cache"] == "there is no connection ghost-redis"
    assert not os.path.exists(answers_file(h))
    # 'none' is fine for an optional connection, empty is the default connection
    assert put(h, {"values": {"cache": "none"}}).status_code == 200
    assert put(h, {"values": {"cache": ""}}).status_code == 200


def test_keeps_plain_answers_in_the_file_and_a_typed_secret_in_the_vault_owned_by_the_plugin_never_in_the_file(start):
    h, _ = install(start, lifespan=True)
    res = put(h, {"values": {"region": "eu", "days": 5, "apiKey": "sk-very-secret"}})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["missing"] == []
    assert entry(body, "region")["value"] == "eu"
    assert (entry(body, "apiKey")["value"], entry(body, "apiKey")["isSet"]) == (None, True)
    text = open(answers_file(h)).read()
    assert "sk-very-secret" not in text
    assert json.loads(text)["plugins"]["probe"] == {
        "region": {"value": "eu"}, "days": {"value": 5}, "apiKey": {"secret": "setup:probe:apiKey"},
    }
    vault = h.result.builder.secrets
    assert call(h, vault.get, "setup:probe:apiKey") == "sk-very-secret"
    assert call(h, vault.describe, "setup:probe:apiKey").owner == "probe"
    # null clears an answer
    assert put(h, {"values": {"days": None}}).status_code == 200
    assert "days" not in json.loads(open(answers_file(h)).read())["plugins"]["probe"]


def test_keeps_a_reference_to_a_saved_secret_and_refuses_one_that_does_not_exist(start):
    h, _ = install(start, lifespan=True)
    call(h, h.result.builder.secrets.set, "shared-key", "abc")
    assert put(h, {"values": {"apiKey": {"secretRef": "ghost"}}}).status_code == 400
    ok = put(h, {"values": {"apiKey": {"secretRef": "shared-key"}}})
    assert ok.status_code == 200
    key = entry(ok.json(), "apiKey")
    assert key["isSet"] is True and key["secretRef"] == "shared-key"


def test_answers_409_vault_read_only_and_keeps_nothing_of_the_step_when_the_vault_cannot_be_written(start):
    h, _ = install(start, lifespan=True)
    from qodalis_server_abstractions.secrets import SecretNoKeyError

    async def refuse(*args: Any, **kwargs: Any) -> Any:
        raise SecretNoKeyError("the secrets vault is read-only")

    h.result.builder.secrets.set = refuse
    res = put(h, {"values": {"region": "eu", "apiKey": "x"}})
    assert res.status_code == 409
    assert res.json()["code"] == "vault-read-only"
    assert not os.path.exists(answers_file(h))


def test_finish_400_listing_the_missing_keys_then_done_once_nothing_is_missing_it_never_reverts(start):
    h, _ = install(start)
    missing = put(h, {"values": {"region": "eu"}, "finish": True})
    assert missing.status_code == 400
    assert missing.json() == {"error": "setup-incomplete", "code": "setup-incomplete", "missing": ["apiKey"]}
    assert installed_json(h)[0]["setup"]["state"] == "pending"
    done = put(h, {"values": {"apiKey": "k"}, "finish": True})
    assert done.status_code == 200 and done.json()["state"] == "done"
    assert installed_json(h)[0]["setup"]["state"] == "done"
    assert post(h, f"{SETUP}/skip").json()["state"] == "done"
    assert {p["name"]: p for p in h.get("/installed").json()}["probe"]["setup"] == "done"


def test_skip_marks_it_skipped_once(start):
    h, _ = install(start)
    res = post(h, f"{SETUP}/skip")
    assert res.status_code == 200 and res.json()["state"] == "skipped"
    record = installed_json(h)[0]["setup"]
    assert record["state"] == "skipped" and record["by"] == "admin"
    # answers can still be saved; a finished one then turns it done
    assert put(h, {"values": {"region": "eu", "apiKey": "k"}, "finish": True}).json()["state"] == "done"


def test_audits_every_save_with_the_keys_changed_and_never_a_value(start):
    h, _ = install(start)
    assert put(h, {"values": {"region": "eu", "apiKey": "sk-very-secret"}}).status_code == 200
    assert post(h, f"{SETUP}/skip").status_code == 200
    entries = [a for a in h.audit if a.event == "server.plugin.setup"]
    assert len(entries) == 2
    assert (entries[0].target, entries[0].actor) == ("probe", "admin")
    assert entries[0].properties["name"] == "probe" and entries[0].properties["keys"] == ["region", "apiKey"]
    assert "sk-very-secret" not in json.dumps([vars(a) for a in h.audit], default=str)


def test_the_routes_need_plugins_install(start):
    h, _ = install(start, users={"bare": ["admin:access"]})
    assert get(h, SETUP, user="bare").status_code == 403
    assert put(h, {"values": {}}, user="bare").status_code == 403
    assert post(h, f"{SETUP}/skip", user="bare").status_code == 403


# --------------------------------------------------------------------------- a required connection


def test_a_required_connection_is_missing_while_empty_whether_or_not_a_default_exists_a_name_or_none_is_a_value(start):
    entries = [
        {"key": "db", "type": "connection", "default": None, "required": True, "connection": {"kind": "sql"}},
        {"key": "cache", "type": "connection", "default": None, "required": True, "connection": {"kind": "redis", "optional": True}},
    ]
    net = FakeServerNet()
    net.publish("conn", package="acme-server-plugin-conn", wheel=lambda v: make_probe_wheel(
        v, package="acme-server-plugin-conn", name="conn", manifest=probe_manifest(entries)))
    h = start(net=net, lifespan=True)
    assert h.install({"name": "conn"}).status_code == 202
    url = f"{BASE}/installed/conn/setup"
    assert get(h, url).json()["missing"] == ["db", "cache"]
    fin = put(h, {"finish": True}, url=url)
    assert fin.status_code == 400
    assert fin.json() == {"error": "setup-incomplete", "code": "setup-incomplete", "missing": ["db", "cache"]}
    # as the plugin's own check: an empty required connection is missing even when a default exists; a name or none is a value
    from qodalis_server_abstractions.connections import QdConnectionInput

    connections = h.result.builder.connections
    call(h, connections.create, QdConnectionInput(name="main", type="sqlite", settings={"file": os.path.join(h.data_dir, "m.db")}))
    assert get(h, url).json()["missing"] == ["db", "cache"]
    assert put(h, {"values": {"db": "main", "cache": "none"}}, url=url).status_code == 200
    done = put(h, {"finish": True}, url=url)
    assert done.status_code == 200 and done.json()["state"] == "done"


# --------------------------------------------------------------------------- across the restart


def test_the_kept_answers_are_applied_when_the_plugin_loads_one_restart_and_the_wizard_then_writes_through_its_settings(start):
    net = seeded()
    h, _ = install(start, net, lifespan=True)
    assert put(h, {"values": {"region": "eu", "apiKey": "sk-live", "days": 4}}).status_code == 200
    h.close()
    closed.append(h)
    _forget()
    nxt = start(data="data", net=net, lifespan=True)
    state = next(s for s in nxt.result.server_plugins.states() if s.name == "probe")
    assert state.status == "loaded"
    assert not os.path.exists(answers_file(nxt))
    assert call(nxt, nxt.result.builder.secrets.describe, "setup:probe:apiKey") is None
    view = get(nxt, SETUP).json()
    assert (view["applied"], view["missing"], view["restartRequired"]) == (True, [], False)
    assert entry(view, "region")["value"] == "eu"
    assert entry(view, "apiKey")["isSet"] is True
    # after load: written through the provider, nothing kept
    res = put(nxt, {"values": {"days": 7}})
    assert res.status_code == 200
    assert entry(res.json(), "days")["value"] == 7
    assert not os.path.exists(answers_file(nxt))
    bad = put(nxt, {"values": {"days": 70}})
    assert bad.status_code == 400 and "days" in bad.json()["errors"]


# --------------------------------------------------------------------------- an early plugin


def test_an_early_plugin_takes_no_answers_before_its_first_load(start):
    net = FakeServerNet()
    net.publish("early", package="acme-server-plugin-early", wheel=lambda v: make_probe_wheel(
        v, package="acme-server-plugin-early", name="early", manifest=probe_manifest(order=20)))
    h = start(net=net)
    assert h.install({"name": "early"}).status_code == 202
    url = f"{BASE}/installed/early/setup"
    view = get(h, url).json()
    assert view["preload"] is False and view["applied"] is False
    res = put(h, {"values": {"region": "eu"}}, url=url)
    assert res.status_code == 409 and res.json()["code"] == "needs-load"
    assert not os.path.exists(answers_file(h))


# --------------------------------------------------------------------------- removal


def test_removing_the_plugin_deletes_its_kept_answers_and_its_setup_secrets(start):
    h, _ = install(start, lifespan=True)
    assert put(h, {"values": {"region": "eu", "apiKey": "sk-live"}}).status_code == 200
    assert os.path.exists(answers_file(h))
    assert h.remove("probe").status_code == 202
    assert not os.path.exists(answers_file(h))
    assert call(h, h.result.builder.secrets.describe, "setup:probe:apiKey") is None


def test_updating_keeps_where_the_wizard_stands(start):
    net = seeded()
    net.publish(
        "probe", package=PROBE_PACKAGE, versions=["1.0.0", "1.1.0"],
        wheel=lambda v: make_probe_wheel(v, manifest=probe_manifest(setup=SETUP_BLOCK)),
    )
    h = start(net=net, lifespan=True)
    assert h.install({"name": "probe", "version": "1.0.0"}).status_code == 202
    assert post(h, f"{SETUP}/skip").json()["state"] == "skipped"
    res = h.update("probe", {"version": "1.1.0"})
    assert res.status_code == 202, res.text
    assert res.json()["setup"] == "skipped"
    assert installed_json(h)[0]["setup"]["state"] == "skipped"


# --------------------------------------------------------------------------- grants


def with_users(start: Any) -> Host:
    h = start(net=seeded(), users={
        "installer": ["admin:access", "plugins:install", "groups:update", "groups:read", "probe:read"],
        "bare": ["admin:access", "plugins:install", "probe:read"],
        "poor": ["admin:access", "plugins:install", "groups:update", "groups:read"],
    })
    res = h.client.post(f"{BASE.replace('/server/marketplace', '')}/groups", headers=h.auth(), json={"name": "viewers", "permissions": ["admin:access"]})
    assert res.status_code == 201, res.text
    assert h.install({"name": "probe"}).status_code == 202
    return h


def group_permissions(h: Host, name: str) -> list[str]:
    return h.client.get(f"{BASE.replace('/server/marketplace', '')}/groups/{name}", headers=h.auth()).json()["permissions"]


def test_offers_the_permissions_step_only_to_a_caller_who_may_grant_groups_update_and_the_permission_itself(start):
    h = with_users(start)
    full = get(h, SETUP, user="installer").json()
    assert [s["id"] for s in full["steps"]] == ["connections", "secrets", "settings", "permissions"]
    (permission,) = full["permissions"]
    assert (permission["name"], permission["description"]) == ("probe:read", "See probe")
    # the groups that hold it now (the test users' own) and the preselected ones (ghosts does not exist)
    assert set(permission["groups"]) == {"installers", "bares"}
    assert permission["suggested"] == ["viewers"]
    names = [g["name"] for g in full["groups"]]
    assert "viewers" in names and "admin" not in names
    for user in ("bare", "poor"):
        view = get(h, SETUP, user=user).json()
        assert "permissions" not in [s["id"] for s in view["steps"]]
        assert "permissions" not in view


def test_adds_the_permission_to_the_groups_keeping_the_ones_they_hold(start):
    h = with_users(start)
    res = put(h, {"grants": {"probe:read": ["viewers"]}}, user="installer")
    assert res.status_code == 200, res.text
    assert sorted(group_permissions(h, "viewers")) == ["admin:access", "probe:read"]
    assert "viewers" in res.json()["permissions"][0]["groups"]
    entry_ = next(a for a in h.audit if a.event == "server.plugin.setup") if h.audit else None
    # the users plugin's own audit store takes the events of a protected server
    if entry_ is not None:
        assert entry_.properties["grants"] == ["probe:read->viewers"]


def test_refuses_a_permission_the_plugin_does_not_ask_for_one_the_caller_lacks_a_missing_groups_update_and_the_admin_group(start):
    h = with_users(start)
    assert put(h, {"grants": {"other:write": ["viewers"]}}, user="installer").status_code == 400
    assert put(h, {"grants": {"probe:read": ["admin"]}}, user="installer").status_code == 400
    assert put(h, {"grants": {"probe:read": ["viewers"]}}, user="bare").status_code == 403
    assert put(h, {"grants": {"probe:read": ["viewers"]}}, user="poor").status_code == 400
    assert put(h, {"grants": {"probe:read": ["ghosts"]}}, user="installer").status_code == 404
    assert group_permissions(h, "viewers") == ["admin:access"]


def test_groups_the_host_manages_leave_the_permissions_step_out_and_a_put_with_grants_is_501(start):
    h = with_users(start)
    h.users.auth_service.options.read_only_groups = True
    view = get(h, SETUP, user="installer").json()
    assert "permissions" not in [s["id"] for s in view["steps"]]
    assert "permissions" not in view and "groups" not in view
    res = put(h, {"grants": {"probe:read": ["viewers"]}}, user="installer")
    assert res.status_code == 501
    assert group_permissions(h, "viewers") == ["admin:access"]
    # answers without grants still save
    assert put(h, {"values": {"region": "eu"}}, user="installer").status_code == 200


def test_a_corrupt_or_oversized_manifest_entry_never_fails_the_install(start, monkeypatch):
    import zipfile

    net = FakeServerNet()
    net.publish("big", package="acme-server-plugin-big", wheel=lambda v: make_probe_wheel(
        v, package="acme-server-plugin-big", name="big", manifest_bytes=b'{"x":"' + b"a" * (300 * 1024) + b'"}'))
    net.publish("bad", package="acme-server-plugin-bad", wheel=lambda v: make_probe_wheel(
        v, package="acme-server-plugin-bad", name="bad", manifest=probe_manifest()))
    h = start(net=net)
    real_open = zipfile.ZipFile.open

    def broken(self: Any, name: Any, *a: Any, **k: Any) -> Any:
        # only the server's manifest reader fails (pip's unzip in the fake keeps working)
        if getattr(name, "filename", name).endswith("qodalis.json") and sys._getframe(1).f_globals.get("__name__", "").endswith("plugin_manifest"):
            raise zipfile.BadZipFile("corrupt entry")
        return real_open(self, name, *a, **k)

    monkeypatch.setattr(zipfile.ZipFile, "open", broken)
    for name in ("big", "bad"):
        res = h.install({"name": name})
        assert res.status_code == 202, res.text
        assert "setup" not in res.json()
        assert get(h, f"{BASE}/installed/{name}/setup").status_code == 404
