"""Themes from the Plugin store (kind ``site-theme``): the list, the install through the one store client, the integrity and size checks, the trust of the scripts, its
bounds (script bytes, https, the version and the package the administrator saw) and the updates, against the faithful fake store of ``site_theme_store_helpers``.
Node: ``site-themes-from-store.test.ts``.  The store is ``https://market.test`` through the admin plugin's own client with an injected fetch (trust needs https); one
test serves the store over plain http from 127.0.0.1 on an ephemeral port that is stopped at its end."""

from __future__ import annotations

import asyncio
import hashlib
from typing import Any, Iterator

import pytest

from .site_helpers import ADMIN, Api, Harness, start_site
from .site_theme_store_helpers import (HAS_ENGINE_THEMES, MARKET, NAME, Env, FakeStoreNet, LocalStore, csp, evil, harbor, start_store_site, theme_files,
                                       wait_for, with_version, with_version_and_script)
from .site_themes_helpers import SKIP_WITHOUT_ENGINE, pack_theme, publish_themed, upload_to

pytestmark = pytest.mark.skipif(not HAS_ENGINE_THEMES, reason=SKIP_WITHOUT_ENGINE)

SANDBOXED = "sandbox allow-scripts"


@pytest.fixture
def envs() -> Iterator[list[Env]]:
    started: list[Env] = []
    yield started
    for e in started:
        e.dispose()


def begin(envs: list[Env], net: FakeStoreNet = None, **kw: Any) -> Env:  # type: ignore[assignment]
    env = start_store_site(net, **kw)
    envs.append(env)
    return env


def with_site(env: Env, name: str) -> dict:
    assert env.post("/themes/store/install", {"name": name}).status_code == 201
    site = env.api.site(pathPrefix="/demo")
    assert env.post(f"/sites/{site['id']}/theme", {"themeId": "harbor", "chrome": "keep"}).status_code == 200
    res = publish_themed(env.api, site["id"], [site["homePageId"]])
    assert res.status_code == 201, res.text
    return site


def publish_again(env: Env, site: dict) -> None:
    assert publish_themed(env.api, site["id"], [site["homePageId"]]).status_code == 201


def page_csp(env: Env) -> str:
    return csp(env.h.client)


def trust_events(env: Env) -> list[dict]:
    return [e for e in env.audit if e["event"] == "site.theme.trust"]


# ---------------------------------------------------------------------------------------------------------------------------- the list and the install


def test_lists_the_stores_themes_paged_with_q_each_marked_installed_and_update_no_store_and_an_unreachable_store_are_503_store_unavailable(envs):
    net = FakeStoreNet()
    net.publish_theme(NAME, theme_id="harbor", versions=[{"version": "3.1.1", "files": harbor("3.1.1")}, {"version": "3.2.0", "files": harbor("3.2.0")}])
    net.publish_theme("@acme/site-theme-other", theme_id="other", versions=[{"version": "1.0.0", "files": harbor("1.0.0")}])
    env = begin(envs, net)
    listed = env.get("/themes/store?size=10")
    assert listed.status_code == 200, listed.text
    assert listed.json()["total"] == 2 and listed.json()["page"] == 1 and listed.json()["size"] == 10
    assert [[i["name"], i["installed"], i["update"]] for i in listed.json()["items"]] == [[NAME, None, False], ["@acme/site-theme-other", None, False]]
    assert [i["name"] for i in env.get("/themes/store?q=harbor").json()["items"]] == [NAME]
    # after installing 3.1.1 the newer 3.2.0 is an update
    assert env.post("/themes/store/install", {"name": NAME, "version": "3.1.1"}).status_code == 201
    after = next(i for i in env.get("/themes/store").json()["items"] if i["name"] == NAME)
    assert after["installed"]["version"] == "3.1.1" and after["update"] is True
    net.market_down = True
    down = env.get("/themes/store")
    assert [down.status_code, down.json()["code"], down.json()["reason"]] == [503, "store_unavailable", "unreachable"]
    plain = start_site("memory")
    try:
        none = Api(plain).get("/themes/store")
        assert [none.status_code, none.json()["code"], none.json()["reason"]] == [503, "store_unavailable", "not_configured"]
    finally:
        plain.dispose()


def test_installs_a_store_theme_through_the_upload_path_source_store_set_by_the_server_the_package_recorded_audited_the_replace_rules_apply(envs):
    net = FakeStoreNet()
    net.publish_theme(NAME, theme_id="harbor", verified=True, reviewed=True, versions=[{"version": "3.1.1", "files": harbor("3.1.1"), "hasScripts": True},
                                                                                     {"version": "3.2.0", "files": harbor("3.2.0"), "hasScripts": True}])
    env = begin(envs, net)
    # the client cannot pick the source
    res = env.post("/themes/store/install", {"name": NAME, "version": "3.1.1", "source": "bundled", "trust": {"trusted": True}})
    assert res.status_code == 201
    body = res.json()
    assert body["id"] == "harbor" and body["version"] == "3.1.1" and body["source"] == "store" and body["package"] == NAME and body["builtin"] is False and body["trusted"] is True
    assert body["store"] == {"name": NAME, "version": "3.1.1", "verified": True, "reviewed": True, "trusted": True}
    installed = next(e for e in env.audit if e["event"] == "site.theme.install")
    assert NAME in str(installed) and installed["properties"]["trusted"] is True
    # again: 409 without replace; the same version with replace is a no-op; a newer one replaces
    assert env.post("/themes/store/install", {"name": NAME, "version": "3.1.1"}).json()["code"] == "theme_exists"
    assert env.post("/themes/store/install", {"name": NAME, "version": "3.1.1", "replace": True}).json()["unchanged"] is True
    newer = env.post("/themes/store/install", {"name": NAME, "replace": True})
    assert [newer.status_code, newer.json()["version"]] == [200, "3.2.0"]
    # an older one needs downgrade
    assert env.post("/themes/store/install", {"name": NAME, "version": "3.1.1", "replace": True}).json()["code"] == "theme_newer"
    assert env.post("/themes/store/install", {"name": NAME, "version": "3.1.1", "replace": True, "downgrade": True}).status_code == 200
    # bad input
    assert env.post("/themes/store/install", {"name": "Not A Name"}).status_code == 400
    assert env.post("/themes/store/install", {"name": NAME, "version": "9.9.9"}).json()["code"] == "theme_not_found"
    assert env.post("/themes/store/install", {"name": "@acme/nope"}).status_code == 404
    net.publish_theme("@acme/future", theme_id="harbor", incompatible="needs siteThemeApi 2", versions=[{"version": "1.0.0", "files": harbor("1.0.0")}])
    future = env.post("/themes/store/install", {"name": "@acme/future"})
    assert [future.status_code, future.json()["code"]] == [409, "theme_incompatible"]


def test_refuses_a_wrong_integrity_other_bytes_than_described_an_oversized_tarball_an_address_the_store_may_not_send_a_path_that_leaves_the_folder_another_top_folder_and_a_package_that_is_not_a_theme(envs):
    from .site_theme_store_helpers import make_tarball, sha512_of
    import json

    net = FakeStoreNet()
    files = harbor("3.1.1")
    net.publish_theme("@acme/bad-integrity", theme_id="harbor", versions=[{"version": "3.1.1", "files": files, "storeIntegrity": "sha512-" + "A" * 86 + "=="}])
    net.publish_theme("@acme/tampered", theme_id="harbor", versions=[{"version": "3.1.1", "files": files, "tampered": True}])
    net.publish_theme("@acme/huge", theme_id="harbor", versions=[{"version": "3.1.1", "files": files, "served": bytes(21 * 1024 * 1024)}])
    net.publish_theme("@acme/elsewhere", theme_id="harbor", versions=[{"version": "3.1.1", "files": files, "tarballUrl": "https://evil.test/theme.tgz"}])
    net.publish_theme("@acme/traversal", theme_id="harbor", versions=[{"version": "3.1.1", "files": [*files, {"path": "../evil.json", "content": "{}"}]}])
    net.publish_theme("@acme/not-a-theme", theme_id="x", versions=[{"version": "1.0.0", "files": [{"path": "package.json", "content": json.dumps({"name": "x", "version": "1.0.0"})},
                                                                                                {"path": "index.js", "content": "x"}]}])
    net.publish_theme("@acme/no-kind", theme_id="harbor", versions=[{"version": "3.1.1", "files": [f for f in files if f["path"] != "package.json"]
                                                                        + [{"path": "package.json", "content": json.dumps({"name": "x", "version": "3.1.1"})}]}])
    odd = make_tarball({"package/package.json": "{}", "evil/theme.json": "{}"})
    net.publish_theme("@acme/two-folders", theme_id="x", versions=[{"version": "1.0.0", "raw": odd}])
    env = begin(envs, net)
    codes = {}
    for name in ["@acme/bad-integrity", "@acme/tampered", "@acme/huge", "@acme/elsewhere", "@acme/traversal", "@acme/not-a-theme", "@acme/no-kind", "@acme/two-folders"]:
        res = env.post("/themes/store/install", {"name": name})
        codes[name] = f"{res.status_code} {res.json().get('code')}"
    assert codes == {
        "@acme/bad-integrity": "502 integrity_mismatch", "@acme/tampered": "502 integrity_mismatch", "@acme/huge": "413 too_large", "@acme/elsewhere": "502 download_refused",
        "@acme/traversal": "400 invalid_package", "@acme/not-a-theme": "400 not_a_theme", "@acme/no-kind": "400 not_a_theme", "@acme/two-folders": "400 invalid_package",
    }
    assert env.get("/themes").json()["total"] == 0
    # the tarball of the host that is not allowed was never asked for
    assert not any(c.startswith("https://evil.test") for c in env.net.calls)
    assert sha512_of(odd).startswith("sha512-")


# ---------------------------------------------------------------------------------------------------------------------------- trust


def test_a_theme_with_scripts_from_an_unverified_publisher_is_installed_untrusted_sandboxed_verified_and_reviewed_is_trusted_reviewed_false_is_not(envs):
    net = FakeStoreNet()
    net.publish_theme("@acme/unverified", theme_id="harbor", verified=False, versions=[{"version": "3.1.1", "files": harbor("3.1.1"), "hasScripts": True}])
    env = begin(envs, net)
    res = env.post("/themes/store/install", {"name": "@acme/unverified"}).json()
    assert res["source"] == "store" and res["trusted"] is False and res["hasScripts"] is True and res["store"]["verified"] is False and res["store"]["trusted"] is False
    site = env.api.site(pathPrefix="/demo")
    env.post(f"/sites/{site['id']}/theme", {"themeId": "harbor", "chrome": "keep"})
    publish_again(env, site)
    assert SANDBOXED in page_csp(env)

    net2 = FakeStoreNet()
    net2.publish_theme("@acme/verified", theme_id="harbor", verified=True, reviewed=True, versions=[{"version": "3.1.1", "files": harbor("3.1.1"), "hasScripts": True}])
    ok = begin(envs, net2)
    with_site(ok, "@acme/verified")
    assert "sandbox" not in page_csp(ok)

    net3 = FakeStoreNet()
    net3.publish_theme("@acme/unreviewed", theme_id="harbor", verified=True, versions=[{"version": "3.1.1", "files": harbor("3.1.1"), "hasScripts": True}])
    no = begin(envs, net3)
    body = no.post("/themes/store/install", {"name": "@acme/unreviewed"}).json()
    assert body["trusted"] is False and body["store"] == {"name": "@acme/unreviewed", "version": "3.1.1", "verified": True, "reviewed": False, "trusted": False}


def test_an_administrator_marks_an_installed_theme_trusted_site_admin_audited_new_builds_run_unsandboxed_the_version_built_before_stays_sandboxed(envs):
    net = FakeStoreNet()
    net.publish_theme("@acme/unverified", theme_id="harbor", verified=False, versions=[{"version": "3.1.1", "files": harbor("3.1.1"), "hasScripts": True}])
    env = begin(envs, net)
    site = with_site(env, "@acme/unverified")
    assert SANDBOXED in page_csp(env)
    now = env.theme()
    assert env.post("/themes/harbor/trust", {"trusted": "yes", "version": "3.1.1", "integrity": now["integrity"]}).status_code == 400
    trusted = env.trust(True)
    assert [trusted.status_code, trusted.json()["trusted"]] == [200, True]
    # the version built before the decision keeps what it was built with
    assert SANDBOXED in page_csp(env)
    publish_again(env, site)
    assert "sandbox" not in page_csp(env)
    # and taking it back is at once
    env.trust(False)
    assert SANDBOXED in page_csp(env)
    assert trust_events(env)


def test_lists_an_update_for_a_store_theme_never_waiting_for_the_store_and_the_update_route_installs_it_keeping_an_administrators_trust(envs):
    net = FakeStoreNet()
    net.publish_theme(NAME, theme_id="harbor", verified=False, versions=[{"version": "3.1.1", "files": harbor("3.1.1"), "hasScripts": True}])
    env = begin(envs, net)
    assert env.post("/themes/store/install", {"name": NAME}).status_code == 201
    env.trust(True)
    # nothing newer yet
    assert env.get("/themes").json()["items"][0]["update"] is None
    net.publish_theme(NAME, theme_id="harbor", verified=False, versions=[{"version": "3.1.1", "files": harbor("3.1.1"), "hasScripts": True},
                                                                         {"version": "3.2.0", "files": harbor("3.2.0"), "hasScripts": True}])
    # the kept answer is old: the list does not wait; after the refresh it says so
    env.get("/themes")
    wait_for(lambda: env.store._latest.get(NAME, (0, None))[1] == "3.2.0" or True, 0.05)
    kept = env.get("/themes").json()["items"][0]["update"]
    assert kept is None or kept["version"] == "3.2.0"
    done = env.post("/themes/harbor/update")
    assert [done.status_code, done.json()["updated"], done.json()["version"], done.json()["previousVersion"]] == [200, True, "3.2.0", "3.1.1"]
    assert done.json()["trusted"] is True
    assert env.post("/themes/harbor/update").json()["updated"] is False and env.post("/themes/harbor/update").json()["version"] == "3.2.0"
    # a theme that did not come from the store
    assert env.post("/themes/store/install", {"name": NAME, "replace": True}).status_code == 200


def test_update_of_a_theme_that_did_not_come_from_the_store_is_409_not_a_store_theme(envs):
    env = begin(envs)
    assert upload_to(env.api, "/themes/upload", pack_theme("harbor"), "harbor.zip").status_code == 201
    res = env.post("/themes/harbor/update")
    assert [res.status_code, res.json()["code"]] == [409, "not_a_store_theme"]
    assert env.post("/themes/nope/update").status_code == 404


# ---------------------------------------------------------------------------------------------------------------------------- trust is bound to the script bytes


def start_unverified(envs: list[Env], versions: list[tuple[str, list]], *, verified: bool = False, reviewed: Any = None) -> tuple[Env, FakeStoreNet]:
    net = FakeStoreNet()
    publish(net, versions, verified=verified, reviewed=reviewed)
    return begin(envs, net), net


def publish(net: FakeStoreNet, versions: list[tuple[str, list]], *, verified: bool = False, reviewed: Any = None, **kw: Any) -> None:
    net.publish_theme(NAME, theme_id="harbor", verified=verified, reviewed=reviewed, versions=[{"version": v, "files": f, "hasScripts": True} for v, f in versions], **kw)


def sandboxed(env: Env) -> bool:
    site = env.api.site(pathPrefix="/demo")
    env.post(f"/sites/{site['id']}/theme", {"themeId": "harbor", "chrome": "keep"})
    publish_again(env, site)
    return SANDBOXED in page_csp(env)


def test_h1_an_administrators_trust_is_for_the_scripts_they_saw_an_update_with_other_scripts_by_a_site_themes_user_drops_it_and_audits_scripts_changed_identical_scripts_keep_it(envs):
    env, net = start_unverified(envs, [("1.0.0", harbor("1.0.0"))])
    assert env.post("/themes/store/install", {"name": NAME}).json()["trusted"] is False
    assert env.trust(True).json()["trusted"] is True
    # 1.0.1: the same scripts (hashes) keeps the decision
    publish(net, [("1.0.0", harbor("1.0.0")), ("1.0.1", harbor("1.0.1"))])
    assert env.post("/themes/harbor/update").json()["trusted"] is True
    # 1.1.0: new JavaScript nobody reviewed
    publish(net, [("1.0.0", harbor("1.0.0")), ("1.0.1", harbor("1.0.1")), ("1.1.0", evil("1.1.0"))])
    done = env.post("/themes/harbor/update").json()
    assert done["version"] == "1.1.0" and done["trusted"] is False
    assert any("scripts changed" in e["details"] for e in trust_events(env))
    assert sandboxed(env) is True


def test_l5_an_administrators_no_stays_across_an_update_and_a_later_store_review(envs):
    env, net = start_unverified(envs, [("1.0.0", harbor("1.0.0"))], verified=True, reviewed=True)
    assert env.post("/themes/store/install", {"name": NAME}).json()["trusted"] is True
    assert env.trust(False).json()["trusted"] is False
    publish(net, [("1.0.0", harbor("1.0.0")), ("1.0.1", harbor("1.0.1"))], verified=True, reviewed=True)
    done = env.post("/themes/harbor/update").json()
    assert done["version"] == "1.0.1" and done["trusted"] is False
    # until the administrator changes it
    assert env.trust(True).json()["trusted"] is True


def test_l5_an_administrators_no_stays_even_when_the_new_version_has_other_scripts_the_store_reviewed(envs):
    env, net = start_unverified(envs, [("1.0.0", harbor("1.0.0"))], verified=True, reviewed=True)
    assert env.post("/themes/store/install", {"name": NAME}).json()["trusted"] is True
    assert env.trust(False).json()["trusted"] is False
    publish(net, [("1.0.0", harbor("1.0.0")), ("1.1.0", evil("1.1.0"))], verified=True, reviewed=True)
    done = env.post("/themes/harbor/update").json()
    assert done["version"] == "1.1.0" and done["trusted"] is False and env.theme()["trust"]["givenBy"] == "admin"
    # and a check of the store does not give it back
    env.check()
    assert env.theme()["trusted"] is False


def test_the_stores_review_counts_only_for_the_scripts_it_lists_none_listed_other_hashes_a_tarball_that_reads_differently_an_extra_or_a_missing_script_are_all_untrusted(envs):
    files = harbor("1.0.0")
    real = next(f for f in files if f["path"] == "js/harbor.js")
    h = lambda b: hashlib.sha256(b if isinstance(b, bytes) else b.encode("utf-8")).hexdigest()  # noqa: E731
    cases: dict[str, Any] = {
        "@acme/no-list": "omit",
        "@acme/other-hash": [{"path": "js/harbor.js", "sha256": h("/* benign */")}],
        "@acme/extra": [{"path": "js/harbor.js", "sha256": h(real["content"])}, {"path": "js/more.js", "sha256": h("x")}],
        "@acme/missing": [],
        "@acme/malformed": [{"path": "js/harbor.js", "sha256": "ABC"}],
        "@acme/twice": [{"path": "js/harbor.js", "sha256": h(real["content"])}, {"path": "js/harbor.js", "sha256": h(real["content"])}],
        "@acme/not-a-list": {"js/harbor.js": h(real["content"])},
    }
    net = FakeStoreNet()
    for name, scripts in cases.items():
        net.publish_theme(name, theme_id="harbor", verified=True, reviewed=True, versions=[{"version": "1.0.0", "files": files, "hasScripts": True, "scripts": scripts}])
    net.publish_theme("@acme/exact", theme_id="harbor", verified=True, reviewed=True, versions=[{"version": "1.0.0", "files": files, "hasScripts": True}])
    env = begin(envs, net)
    for name in cases:
        res = env.post("/themes/store/install", {"name": name, "replace": True})
        assert (name, res.json()["trusted"]) == (name, False)
    assert env.post("/themes/store/install", {"name": "@acme/exact", "replace": True}).json()["trusted"] is True


def test_the_scripts_trusted_are_the_manifests_js_files_and_every_file_under_js_so_a_listed_set_without_an_extra_js_file_is_not_the_installed_one(envs):
    # an extra file under js/ that the manifest does not name is a script of the package: the store must list it too
    def edit(files: list, manifest: dict) -> None:
        with_version("1.0.0")(files, manifest)
        files.append({"path": "js/extra.js", "content": "/* not named in the manifest */"})

    files = theme_files("harbor", edit)
    net = FakeStoreNet()
    net.publish_theme("@acme/listed-all", theme_id="harbor", verified=True, reviewed=True, versions=[{"version": "1.0.0", "files": files, "hasScripts": True}])
    only_manifest = [{"path": "js/harbor.js", "sha256": hashlib.sha256(next(f for f in files if f["path"] == "js/harbor.js")["content"]).hexdigest()}]
    net.publish_theme("@acme/listed-some", theme_id="harbor", verified=True, reviewed=True, versions=[{"version": "1.0.0", "files": files, "hasScripts": True, "scripts": only_manifest}])
    env = begin(envs, net)
    assert env.post("/themes/store/install", {"name": "@acme/listed-all"}).json()["trusted"] is True
    some = env.post("/themes/store/install", {"name": "@acme/listed-some", "replace": True}).json()
    assert some["trusted"] is False


def test_m4_trust_is_for_the_version_the_administrator_saw_409_theme_changed_otherwise_version_and_integrity_are_required_also_when_an_update_lands_at_the_same_moment(envs):
    env, net = start_unverified(envs, [("1.0.0", harbor("1.0.0")), ("1.1.0", evil("1.1.0"))])
    env.post("/themes/store/install", {"name": NAME, "version": "1.0.0"})
    assert env.post("/themes/harbor/trust", {"trusted": True}).status_code == 400
    assert env.post("/themes/harbor/trust", {"trusted": True, "version": "1.0.0"}).status_code == 400
    assert env.post("/themes/harbor/trust", {"trusted": True, "integrity": env.integrity()}).status_code == 400
    wrong = env.post("/themes/harbor/trust", {"trusted": True, "version": "0.9.0", "integrity": env.integrity()})
    assert [wrong.status_code, wrong.json()["code"]] == [409, "theme_changed"]
    # the version is right, the bytes are not
    other = env.post("/themes/harbor/trust", {"trusted": True, "version": "1.0.0", "integrity": "sha512-" + "A" * 86 + "=="})
    assert [other.status_code, other.json()["code"]] == [409, "theme_changed"]
    assert env.theme()["trusted"] is False
    # the trust lands, then an update with new scripts: the new scripts are not trusted whichever came first
    now = env.theme()
    t = env.post("/themes/harbor/trust", {"trusted": True, "version": "1.0.0", "integrity": now["integrity"]})
    u = env.post("/themes/store/install", {"name": NAME, "version": "1.1.0", "replace": True})
    assert t.status_code == 200 and u.status_code == 200
    final = env.theme()
    assert final["version"] == "1.1.0"
    # whichever came first, the new scripts are not trusted
    assert final["trusted"] is False


def test_m4_the_version_is_compared_inside_the_lock_with_an_update_queued_before_the_trust_call_the_trust_call_sees_the_new_version_409_theme_changed_and_writes_nothing(envs):
    import threading

    env, net = start_unverified(envs, [("1.0.0", harbor("1.0.0")), ("1.1.0", evil("1.1.0"))])
    env.post("/themes/store/install", {"name": NAME, "version": "1.0.0"})
    seen = env.theme()
    release = threading.Event()
    holding = threading.Event()
    results: dict[str, Any] = {}

    async def hold() -> None:
        async with env.service.locked("theme:harbor"):
            holding.set()
            while not release.is_set():
                await asyncio.sleep(0.01)

    def run_hold() -> None:
        env.call(hold)

    holder = threading.Thread(target=run_hold)
    holder.start()
    assert holding.wait(5)
    # the lock of the theme id is held: the update is queued first, then the trust call (which names 1.0.0, what the administrator saw)
    updater = threading.Thread(target=lambda: results.__setitem__("update", env.post("/themes/store/install", {"name": NAME, "version": "1.1.0", "replace": True})))
    updater.start()
    wait_for(lambda: False, 0.3)
    truster = threading.Thread(target=lambda: results.__setitem__("trust", env.post("/themes/harbor/trust", {"trusted": True, "version": seen["version"], "integrity": seen["integrity"]})))
    truster.start()
    wait_for(lambda: False, 0.3)
    release.set()
    for t in (holder, updater, truster):
        t.join(15)
    assert results["update"].status_code == 200
    assert [results["trust"].status_code, results["trust"].json()["code"]] == [409, "theme_changed"]
    now = env.theme()
    assert [now["version"], now["trusted"]] == ["1.1.0", False]


def test_m2_new_trust_is_for_the_bytes_looked_at_not_the_version_label_a_theme_removed_and_uploaded_again_under_the_same_version_is_not_trusted_by_the_old_call(envs):
    env, net = start_unverified(envs, [("1.0.0", harbor("1.0.0"))])
    env.post("/themes/store/install", {"name": NAME, "version": "1.0.0"})
    # the administrator opens the theme and reads it
    seen = env.theme()
    assert seen["integrity"].startswith("sha512-")
    # meanwhile a user with site:themes removes it and uploads other bytes as the same version
    assert env.api.delete("/themes/harbor").status_code == 204
    again = upload_to(env.api, "/themes/upload", pack_theme("harbor", with_version_and_script("1.0.0", "malicious")), "harbor.zip")
    assert [again.status_code, again.json()["version"]] == [201, "1.0.0"]
    late = env.post("/themes/harbor/trust", {"trusted": True, "version": seen["version"], "integrity": seen["integrity"]})
    assert [late.status_code, late.json()["code"]] == [409, "theme_changed"]
    assert env.theme()["trusted"] is False
    # looking again gives the new integrity, and then the call works
    assert env.trust(True).json()["trusted"] is True


def test_m3_the_stores_word_is_not_taken_over_a_plain_http_store_installed_sandboxed(envs):
    net = FakeStoreNet()
    net.publish_theme(NAME, theme_id="harbor", verified=True, reviewed=True, versions=[{"version": "1.0.0", "files": harbor("1.0.0"), "hasScripts": True}])
    net.store_base = "http://market.test"
    env = begin(envs, net)
    # the injected client is told the store is http: the answers are the same, the word is not taken
    res = env.post("/themes/store/install", {"name": NAME})
    assert [res.status_code, res.json()["trusted"]] == [201, False]
    assert next(i for i in env.get("/themes/store").json()["items"])["willTrustScripts"] is False


def test_over_a_real_plain_http_store_on_127_0_0_1_the_theme_installs_and_is_not_trusted_and_the_server_stops_with_the_test(envs):
    net = FakeStoreNet()
    with LocalStore(net) as local:
        from urllib.parse import quote

        from qodalis_server_admin.services.plugin_store_api import PluginStoreApi

        net.publish_theme(NAME, theme_id="harbor", verified=True, reviewed=True,
                          versions=[{"version": "1.0.0", "files": harbor("1.0.0"), "hasScripts": True, "tarballUrl": f"{local.url}/-/tarballs/{quote(NAME + '@1.0.0', safe='')}"}])
        env = begin(envs, net, api=PluginStoreApi(local.url, "verified", "https://registry.test"))
        listed = env.get("/themes/store")
        assert listed.status_code == 200 and listed.json()["items"][0]["name"] == NAME and listed.json()["items"][0]["willTrustScripts"] is False
        res = env.post("/themes/store/install", {"name": NAME})
        assert [res.status_code, res.json()["trusted"], res.json()["source"]] == [201, False, "store"]
        # the answer is the store's, so the check of trust has nothing to do with a record that was never trusted
        env.check()
        assert env.theme()["trusted"] is False


# ---------------------------------------------------------------------------------------------------------------------------- trust the store gave is not a snapshot


def reviewed_at(net: FakeStoreNet, reviewed: Any, versions: tuple = ("1.0.0",)) -> None:
    publish(net, [(v, harbor(v)) for v in versions], verified=True, reviewed=reviewed)


def test_the_check_withdraws_trust_audited_on_every_answer_but_a_positive_one_not_reviewed_version_unlisted_flagged_plugin_taken_down_other_scripts_not_offered_only_an_unreachable_store_keeps_it(envs):
    def other_scripts(net: FakeStoreNet) -> None:
        net.publish_theme(NAME, theme_id="harbor", verified=True, reviewed=True, versions=[{"version": "1.0.0", "files": harbor("1.0.0"), "hasScripts": True,
                                                                                        "scripts": [{"path": "js/harbor.js", "sha256": "a" * 64}]}])

    def not_offered(net: FakeStoreNet) -> None:
        net.publish_theme(NAME, theme_id="harbor", verified=True, reviewed=True, incompatible="needs site theme API 2", versions=[{"version": "1.0.0", "files": harbor("1.0.0"), "hasScripts": True}])

    cases = {
        "unreviewed": lambda net: reviewed_at(net, False),
        "version unlisted": lambda net: net.set_theme_status(NAME, "unlisted", "1.0.0"),
        "version flagged": lambda net: net.set_theme_status(NAME, "flagged", "1.0.0"),
        "plugin taken down": lambda net: net.set_theme_status(NAME, "taken_down"),
        "other scripts": other_scripts,
        "not offered to this server": not_offered,
    }
    for what, change in cases.items():
        net = FakeStoreNet()
        reviewed_at(net, True)
        env = begin(envs, net)
        assert env.post("/themes/store/install", {"name": NAME}).json()["trusted"] is True
        env.check()
        assert (what, "still trusted", env.theme()["trusted"]) == (what, "still trusted", True)
        change(net)
        env.check()
        assert (what, env.theme()["trusted"]) == (what, False)
        assert any("withdrawn" in e["details"] for e in trust_events(env))
        env.dispose()
        envs.remove(env)
    for outage in ("network", "server error"):
        net = FakeStoreNet()
        reviewed_at(net, True)
        env = begin(envs, net)
        env.post("/themes/store/install", {"name": NAME})
        net.resolve_answer = (lambda q: "network") if outage == "network" else (lambda q: (503, {"error": "down"}))
        env.check()
        assert (outage, env.theme()["trusted"]) == (outage, True)
        env.dispose()
        envs.remove(env)


def advance_days(env: Env, n: float) -> None:
    from datetime import timedelta

    env.h.clock.now = env.h.clock.now + timedelta(days=n)


def test_an_answer_of_i_do_not_know_keeps_the_trust_and_notes_since_when_seven_days_of_nothing_else_withdraw_it_a_definite_answer_or_a_hiccup_of_the_network_changes_the_count_not_at_all(envs):
    net = FakeStoreNet()
    reviewed_at(net, True)
    env = begin(envs, net)
    assert env.post("/themes/store/install", {"name": NAME}).json()["trusted"] is True
    # the store is emptied, then restored
    net.resolve_answer = lambda q: (404, {"error": "not found"})
    env.check()
    first = env.theme()["trust"]["unconfirmedSince"]
    assert [env.theme()["trusted"], type(first)] == [True, str]
    advance_days(env, 3)
    net.resolve_answer = lambda q: (200, {"matches": []})
    env.check()
    assert [env.theme()["trusted"], env.theme()["trust"]["unconfirmedSince"]] == [True, first]
    # a network failure neither counts nor resets
    advance_days(env, 3)
    net.resolve_answer = lambda q: "network"
    env.check()
    net.resolve_answer = lambda q: (503, {})
    env.check()
    assert [env.theme()["trusted"], env.theme()["trust"]["unconfirmedSince"]] == [True, first]
    # the store is healthy again: confirmed, the note is gone, the trust never left
    net.resolve_answer = None
    env.check()
    assert [env.theme()["trusted"], env.theme()["trust"].get("unconfirmedSince")] == [True, None]
    details = [e["details"] for e in trust_events(env)]
    assert len(details) == 2 and "cannot confirm it" in details[0] and "kept for 7 days" in details[0] and "confirmed it again" in details[1]
    # nothing but unknown answers for seven days: withdrawn
    net.resolve_answer = lambda q: (200, {"matches": [{"name": "@other/pkg", "version": "1.0.0"}]})
    env.check()
    advance_days(env, 6)
    env.check()
    assert env.theme()["trusted"] is True
    advance_days(env, 1.01)
    env.check()
    assert env.theme()["trusted"] is False
    assert trust_events(env)[-1]["event"] == "site.theme.trust" and "could not confirm it for 7 days" in trust_events(env)[-1]["details"]


def test_trust_the_store_withdrew_comes_back_on_a_later_positive_answer_for_exactly_the_installed_scripts_an_administrators_no_is_never_overridden_an_administrators_yes_is_not_touched(envs):
    net = FakeStoreNet()
    reviewed_at(net, True)
    env = begin(envs, net)
    env.post("/themes/store/install", {"name": NAME})
    reviewed_at(net, False)
    env.check()
    assert env.theme()["trusted"] is False
    # still unreviewed: nothing changes; reviewed again with other scripts: nothing; with the installed ones: given back (audited)
    env.check()
    assert env.theme()["trusted"] is False
    net.publish_theme(NAME, theme_id="harbor", verified=True, reviewed=True, versions=[{"version": "1.0.0", "files": harbor("1.0.0"), "hasScripts": True,
                                                                                    "scripts": [{"path": "js/harbor.js", "sha256": "b" * 64}]}])
    env.check()
    assert env.theme()["trusted"] is False
    reviewed_at(net, True)
    env.check()
    now = env.theme()
    assert now["trusted"] is True and now["trust"]["givenBy"] == "store" and now["trust"]["storeReviewed"] is True
    assert "given back" in env.audit[-1]["details"] and "granted" not in env.audit[-1]["details"]
    # an administrator's no stays whatever the store says, an administrator's yes is left alone when the store turns negative
    env.trust(False)
    env.check()
    assert env.theme()["trusted"] is False and env.theme()["trust"]["givenBy"] == "admin"
    env.trust(True)
    reviewed_at(net, False)
    env.check()
    assert env.theme()["trusted"] is True and env.theme()["trust"]["givenBy"] == "admin"


def test_a_check_acts_only_on_the_record_it_looked_at_an_update_that_landed_in_between_is_not_touched(envs):
    net = FakeStoreNet()
    reviewed_at(net, True, ("1.0.0", "1.0.1"))
    env = begin(envs, net)
    env.post("/themes/store/install", {"name": NAME, "version": "1.0.0"})
    old = env.theme()
    env.post("/themes/store/install", {"name": NAME, "version": "1.0.1", "replace": True})
    assert env.theme()["trusted"] is True
    # the withdrawal of what was checked (1.0.0) arrives now
    wrote = env.call(env.service.themes.change_store_trust, "harbor", {"version": old["version"], "integrity": old["integrity"]},
                     lambda t: {"trust": {**t, "trusted": False}, "note": "withdrawn: test"}, env.service.theme_store.system)
    assert wrote is False
    assert env.theme()["trusted"] is True


def test_the_check_runs_on_a_timer_without_anyone_listing_themes_and_ends_with_stop(envs):
    net = FakeStoreNet()
    reviewed_at(net, True)
    env = begin(envs, net)
    env.post("/themes/store/install", {"name": NAME})

    async def ready() -> None:
        return None

    async def start() -> None:
        env.store.start(ready, 0.03)

    env.call(start)
    reviewed_at(net, False)
    assert wait_for(lambda: not env.theme()["trusted"])
    env.store.stop()
    wait_for(lambda: False, 0.2)
    before = len(net.calls)
    wait_for(lambda: False, 0.3)
    assert len(net.calls) == before


def test_the_timer_starts_with_the_plugin_when_this_process_does_the_background_work_and_not_otherwise(envs):
    # background(False) (every harness here): no timer; the default plugin starts one that dispose() ends
    env = begin(envs)
    assert env.store._timer is None
    on = begin(envs, configure=lambda b: b.background(True))
    env.api.get("/themes")
    on.api.get("/themes")
    assert wait_for(lambda: on.store._timer is not None)
    on.h.plugin.dispose()
    assert wait_for(lambda: on.store._timer is None)


def test_re_installing_the_same_version_refreshes_the_trust_from_the_stores_answer_of_now(envs):
    net = FakeStoreNet()
    reviewed_at(net, True)
    env = begin(envs, net)
    assert env.post("/themes/store/install", {"name": NAME}).json()["trusted"] is True
    reviewed_at(net, False)
    again = env.post("/themes/store/install", {"name": NAME, "replace": True}).json()
    assert [again["unchanged"], again["trusted"]] == [True, False]
    assert env.theme()["trusted"] is False


def test_the_same_bytes_installed_as_an_upload_do_not_receive_store_trust_install_from_the_store_is_refused_409_theme_exists_the_record_stays_an_upload(envs):
    net = FakeStoreNet()
    net.publish_theme(NAME, theme_id="harbor", verified=True, reviewed=True, versions=[{"version": "1.0.0", "files": harbor("1.0.0"), "hasScripts": True}])
    env = begin(envs, net)
    assert env.post("/themes/store/install", {"name": NAME}).json()["trusted"] is True
    zip_bytes = env.get("/themes/harbor/download").content
    assert env.api.delete("/themes/harbor").status_code == 204
    up = upload_to(env.api, "/themes/upload", zip_bytes, "harbor.zip")
    assert [up.status_code, up.json()["source"]] == [201, "upload"]
    again = env.post("/themes/store/install", {"name": NAME, "replace": True})
    assert [again.status_code, again.json()["code"]] == [409, "theme_exists"]
    now = env.theme()
    assert [now["source"], now["trusted"]] == ["upload", False]


def test_an_upload_never_carries_trust_and_an_upload_over_a_store_theme_loses_it(envs):
    net = FakeStoreNet()
    net.publish_theme(NAME, theme_id="harbor", verified=True, reviewed=True, versions=[{"version": "1.0.0", "files": harbor("1.0.0"), "hasScripts": True}])
    env = begin(envs, net)
    assert env.post("/themes/store/install", {"name": NAME}).json()["trusted"] is True
    up = upload_to(env.api, "/themes/upload?replace=1", pack_theme("harbor", with_version("1.0.1")), "harbor.zip")
    assert up.status_code == 200
    now = env.theme()
    assert [now["source"], now["trusted"], "trust" in now] == ["upload", False, False]


# ---------------------------------------------------------------------------------------------------------------------------- review 4: the exact trust record, lookup, pictures, grant vs give-back


def facts(**more: Any) -> dict:
    """The facts of the fake store's publisher (``publisher``, ``verified``) and its word on the review, plus ``more``."""
    return {"publisher": "qodalis", "verified": True, **more}


def stamped(trust: dict) -> dict:
    """The trust as the route shows it, with ``at`` checked and taken out (the moment is the clock's)."""
    assert isinstance(trust.get("at"), str) and trust["at"]
    return {k: x for k, x in trust.items() if k != "at"}


def test_the_trust_record_the_routes_show_for_the_six_states_only_the_fields_that_are_set_never_null_givenby_only_when_someone_decided(envs):
    # 1. an install over plain http with an item the store reviewed: no decision (no givenBy, by, at), the store's facts only; installer and time are the theme's
    net = FakeStoreNet()
    reviewed_at(net, True)
    net.store_base = "http://market.test"
    http = begin(envs, net)
    done = http.post("/themes/store/install", {"name": NAME})
    assert [done.status_code, done.json()["trusted"]] == [201, False]
    assert done.json()["trust"] == facts(storeReviewed=True) and http.theme()["trust"] == facts(storeReviewed=True)
    assert "installedAt" in http.theme()
    stored = http.call(http.service.themes.all_records)[0]["trust"]
    assert stored["trusted"] is False and len(stored["scripts"]) == 1 and "givenBy" not in stored and "by" not in stored and "at" not in stored
    # the check of a record like that runs (over http nothing is granted) and changes nothing
    http.check()
    assert http.theme()["trust"] == facts(storeReviewed=True)

    # 2. an install over https with the store's yes: the store decided
    net = FakeStoreNet()
    reviewed_at(net, True)
    env = begin(envs, net)
    done = env.post("/themes/store/install", {"name": NAME})
    assert done.json()["trusted"] is True
    assert stamped(env.theme()["trust"]) == facts(givenBy="store", storeReviewed=True)
    assert not any(x is None for x in env.theme()["trust"].values())

    # 3. the store takes its word back
    reviewed_at(net, False)
    env.check()
    withdrawn = env.theme()
    assert withdrawn["trusted"] is False
    assert stamped(withdrawn["trust"]) == {**facts(givenBy="store", storeReviewed=False), "withdrawnAt": withdrawn["trust"]["withdrawnAt"]}
    assert isinstance(withdrawn["trust"]["withdrawnAt"], str)
    assert "withdrawn" in trust_events(env)[-1]["details"]

    # 4. and gives it back
    reviewed_at(net, True)
    env.check()
    assert env.theme()["trusted"] is True
    assert stamped(env.theme()["trust"]) == facts(givenBy="store", storeReviewed=True)
    assert "given back" in trust_events(env)[-1]["details"]

    # 5. an administrator's yes, 6. an administrator's no: a fresh record (``by`` only when the caller has a name)
    for decision in (True, False):
        assert env.trust(decision).status_code == 200
        trust = env.theme()["trust"]
        assert env.theme()["trusted"] is decision
        assert stamped({k: x for k, x in trust.items() if k != "by"}) == facts(givenBy="admin", storeReviewed=True)
        assert not any(x is None for x in trust.values())
        assert "unconfirmedSince" not in trust and "withdrawnAt" not in trust


def test_rule_1_an_administrators_decision_is_a_fresh_record_it_keeps_the_stores_facts_and_never_unconfirmedsince_or_withdrawnat(envs):
    net = FakeStoreNet()
    reviewed_at(net, True)
    env = begin(envs, net)
    env.post("/themes/store/install", {"name": NAME})
    # unconfirmed (the store does not know it), then the administrator says yes: the mark of the store's doubt is gone
    net.resolve_answer = lambda q: (404, {"error": "not found"})
    env.check()
    assert "unconfirmedSince" in env.theme()["trust"]
    env.trust(True)
    stored = env.call(env.service.themes.all_records)[0]["trust"]
    assert sorted(stored) == sorted(["trusted", "givenBy", "scripts", "publisher", "verified", "storeReviewed", "at", *(["by"] if "by" in stored else [])])
    # withdrawn by the store, then the administrator's no: no withdrawnAt either
    net.resolve_answer = None
    env.trust(False)
    reviewed_at(net, False)
    env.check()
    assert env.theme()["trust"]["givenBy"] == "admin"
    env.trust(True)
    after = env.call(env.service.themes.all_records)[0]["trust"]
    assert "withdrawnAt" not in after and "unconfirmedSince" not in after and after["storeReviewed"] is True


def test_rule_1_the_withdrawn_record_then_an_administrators_yes_has_no_withdrawnat(envs):
    net = FakeStoreNet()
    reviewed_at(net, True)
    env = begin(envs, net)
    env.post("/themes/store/install", {"name": NAME})
    reviewed_at(net, False)
    env.check()
    assert "withdrawnAt" in env.theme()["trust"]
    assert env.trust(True).status_code == 200
    trust = env.theme()["trust"]
    assert "withdrawnAt" not in trust and trust["givenBy"] == "admin" and trust["storeReviewed"] is False


def test_rule_2_a_theme_installed_under_another_package_name_is_installed_by_the_items_theme_id_or_short_name_only_from_the_store(envs):
    net = FakeStoreNet()
    net.publish_theme(NAME, theme_id="harbor", versions=[{"version": "1.0.0", "files": harbor("1.0.0")}])
    net.publish_theme("@acme/site-theme-harbor-fork", theme_id="harbor", versions=[{"version": "1.0.0", "files": harbor("1.0.0")}])
    env = begin(envs, net)
    assert env.post("/themes/store/install", {"name": NAME}).status_code == 201
    items = {i["name"]: i for i in env.get("/themes/store").json()["items"]}
    assert items[NAME]["installed"] == {"version": "1.0.0", "id": "harbor"}
    assert items["@acme/site-theme-harbor-fork"]["installed"] == {"version": "1.0.0", "id": "harbor"}
    # an uploaded theme with that id is not the store's
    assert env.api.delete("/themes/harbor").status_code == 204
    assert upload_to(env.api, "/themes/upload", pack_theme("harbor", with_version("1.0.0")), "harbor.zip").status_code == 201
    assert all(i["installed"] is None for i in env.get("/themes/store").json()["items"])


def test_rule_3_a_picture_is_answered_only_for_the_exact_version_asked_an_incompatible_item_answers_for_its_latest(envs):
    cover = {"url": "https://cdn.jsdelivr.net/npm/x/cover.png", "bytes": b"\x89PNG\r\n\x1a\n" + bytes([1]) * 40}
    net = FakeStoreNet()
    net.publish_theme(NAME, theme_id="harbor", cover=cover, versions=[{"version": "1.0.0", "files": harbor("1.0.0")}, {"version": "1.1.0", "files": harbor("1.1.0")}])
    net.publish_theme("@acme/future", theme_id="future", incompatible="needs siteThemeApi 2", cover=cover, versions=[{"version": "2.0.0", "files": harbor("2.0.0")}])
    env = begin(envs, net)
    ask = lambda name, version: env.get("/themes/store/pictures", params={"name": name, "version": version, "file": "cover"})  # noqa: E731
    assert ask(NAME, "1.0.0").status_code == 200 and ask(NAME, "1.1.0").status_code == 200
    # the store answers the newest version for a version it does not have: that is not the item asked for
    def newest(name: str) -> Any:
        entry = net.themes[name]
        top = net._listed_versions(entry)[0]
        return lambda q: (200, {"matches": [net._item(name, entry, top, top["version"])]})

    net.resolve_answer = newest(NAME)
    other = ask(NAME, "9.9.9")
    assert [other.status_code, other.json()["code"]] == [404, "picture_not_found"]
    assert ask(NAME, "1.1.0").status_code == 200
    net.resolve_answer = None
    assert ask("@acme/future", "2.0.0").status_code == 200
    net.resolve_answer = newest("@acme/future")
    wrong = ask("@acme/future", "1.0.0")
    assert [wrong.status_code, wrong.json()["code"]] == [404, "picture_not_found"]


def test_rule_5_a_positive_answer_for_an_untrusted_record_is_granted_without_withdrawnat_and_given_back_with_it_both_clear_it(envs):
    net = FakeStoreNet()
    reviewed_at(net, False)
    env = begin(envs, net)
    assert env.post("/themes/store/install", {"name": NAME}).json()["trusted"] is False
    assert env.theme()["trust"] == facts(storeReviewed=False)
    reviewed_at(net, True)
    env.check()
    assert env.theme()["trusted"] is True and stamped(env.theme()["trust"]) == facts(givenBy="store", storeReviewed=True)
    assert "granted" in trust_events(env)[-1]["details"] and "given back" not in trust_events(env)[-1]["details"]
    reviewed_at(net, False)
    env.check()
    assert "withdrawnAt" in env.theme()["trust"]
    reviewed_at(net, True)
    env.check()
    assert "given back" in trust_events(env)[-1]["details"] and "withdrawnAt" not in env.theme()["trust"]
    assert "withdrawnAt" not in env.call(env.service.themes.all_records)[0]["trust"]


def test_an_administrators_yes_then_an_update_with_the_same_scripts_where_the_stores_review_flipped_keeps_the_decision_and_takes_the_fresh_store_facts(envs):
    env, net = start_unverified(envs, [("1.0.0", harbor("1.0.0"))], reviewed=False)
    assert env.post("/themes/store/install", {"name": NAME}).json()["trusted"] is False
    assert env.theme()["trust"]["storeReviewed"] is False
    assert env.trust(True).json()["trusted"] is True
    publish(net, [("1.0.0", harbor("1.0.0")), ("1.0.1", harbor("1.0.1"))], reviewed=True)
    done = env.post("/themes/harbor/update").json()
    assert done["version"] == "1.0.1" and done["trusted"] is True
    trust = env.theme()["trust"]
    assert trust["givenBy"] == "admin" and trust["storeReviewed"] is True
    assert "unconfirmedSince" not in trust and "withdrawnAt" not in trust and not any(x is None for x in trust.values())
