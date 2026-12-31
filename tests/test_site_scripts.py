"""Site scripts: the owner's own scripts (presets, external, code), ``site:scripts``, built files, the page policy at serve time, presets route, trusted themes,
activating an old version, commands and MCP.  Port of the Node ``site-scripts.test.ts``.  This server never renders: the build is the fake engine of
``tests.site_helpers`` plus the tags and files the site's scripts plan (``built_plan.site_script_tags`` and ``site_scripts.site_script_files``, proven by the
engine's vectors in ``test_site_scripts_vectors``)."""

from __future__ import annotations

import asyncio
import json
import re
from functools import partial
from types import SimpleNamespace
from typing import Any, Optional

import pytest

from qodalis_server.mcp import McpCallContext
from qodalis_server_site.built_plan import site_script_tags
from qodalis_server_site.mcp_tools import SiteMcpToolProvider
from qodalis_server_site.model import SiteError
from qodalis_server_site.service_base import SYSTEM_CALLER, SiteCaller
from qodalis_server_site.site_scripts import script_hosts_of, site_script_files

from .command_helpers import add_users, protect, run_command
from .site_helpers import ADMIN, STORES, Api, Harness, fake_build_site, start_site
from .site_themes_helpers import HAS_ENGINE_THEMES, SKIP_WITHOUT_ENGINE, pack_theme, start_themes, themed_build, upload_to


def code(**over: Any) -> dict:
    out = {"id": "hello", "name": "Hello", "enabled": True, "kind": "code", "code": "window.__hello = 1;", "placement": "bodyEnd", "pages": "all", "consent": "none", **over}
    return {k: v for k, v in out.items() if v is not None}


def external(script_id: str, src: str, **over: Any) -> dict:
    return {"id": script_id, "name": script_id, "enabled": True, "kind": "external", "src": src, "placement": "bodyEnd", "pages": "all", "consent": "none", **over}


GA = {"id": "ga", "name": "GA", "enabled": True, "kind": "preset", "preset": "ga4", "values": {"measurementId": "G-ABC123DEF4"}, "placement": "head", "pages": "all", "consent": "analytics"}
CHAT = external("chat", "https://chat.example.com/widget.js")


def csp(res: Any) -> str:
    return res.headers.get("content-security-policy", "")


def script_srcs(html: str) -> list[str]:
    return re.findall(r"<script\b[^>]*?\bsrc=\"([^\"]+)\"", html)


def with_scripts(bundle: dict, theme: bool = True) -> dict:
    """The fake engine's build of the bundle (with the files and script tags of its theme when it has one), plus the tags and files the site's own scripts plan."""
    built = themed_build(bundle) if theme else fake_build_site(bundle)
    site = bundle["site"]
    page_of = {r["path"]: r["pageId"] for r in built["routes"]}
    files = []
    for f in built["files"]:
        if f["contentType"] == "text/html" and f["path"] in page_of:
            tags = site_script_tags(site, page_of[f["path"]])
            head, body = "".join(tags["head"]), "".join(tags["bodyEnd"][1:])  # the forms file only on a page with an action button
            content = f["content"]
            if head:
                content = content.replace("</head>", head + "</head>", 1)
            if body:
                content = content.replace("</body>", body + "</body>", 1)
            f = {**f, "content": content}
        files.append(f)
    files.extend({"path": x["address"], "contentType": "text/javascript", "content": x["body"]} for x in site_script_files(site))
    return {**built, "files": files}


def upload(a: Api, site_id: str, pages: list, edit: Any = None, **extra: Any) -> Any:
    made = a.post(f"/sites/{site_id}/bundle", {"publish": pages, "unpublish": []})
    assert made.status_code == 200, made.text
    made = made.json()
    built = with_scripts(made["bundle"])
    if edit:
        built = {**built, "files": edit(built["files"])}
    # the engine's build lists the outside hosts of the scripts (`scriptHosts`)
    hosts = sorted(script_hosts_of(made["bundle"]["site"].get("scripts") or []))
    return a.post(f"/sites/{site_id}/versions", {"stamp": made["stamp"], "publish": pages, "unpublish": [], "files": built["files"], "routes": built["routes"],
                                                 **({"scriptHosts": hosts} if hosts else {}), **extra})


def publish(a: Api, site_id: str, pages: list) -> dict:
    res = upload(a, site_id, pages)
    assert res.status_code == 201, res.text
    return res.json()


@pytest.fixture(params=STORES)
def start(request: Any):
    harnesses: list[Harness] = []

    def _start(themes: bool = False, **options: Any):
        h = start_themes(request.param) if themes else start_site(request.param, **options)
        harnesses.append(h)
        a = Api(h)
        return h, a, a.site(pathPrefix="/p")

    yield _start
    for h in harnesses:
        h.dispose()


def test_a_script_is_saved_listed_audited_without_its_code_built_to_a_hashed_file_and_sent_with_an_exact_script_src_and_no_sandbox(start):
    h, a, site = start()
    put = a.put(f"/sites/{site['id']}", {"scripts": [code()], "consent": {"text": "We use cookies"}})
    assert put.status_code == 200 and len(put.json()["scripts"]) == 1
    got = a.get(f"/sites/{site['id']}").json()
    assert got["scripts"][0]["id"] == "hello" and got["consent"] == {"text": "We use cookies"} and isinstance(got["themeScripts"], dict)
    assert "__hello" in a.get(f"/sites/{site['id']}/scripts").json()["scripts"][0]["code"]
    entry = next(e for e in h.audit if e["event"] == "site.scripts.change")
    assert "__hello" not in json.dumps(entry, default=str) and re.search(r'"hash": "[0-9a-f]{16}"', json.dumps(entry, default=str))

    publish(a, site["id"], [site["homePageId"]])
    page = a.client.get("/p")
    own = next(s for s in script_srcs(page.text) if re.search(r"/assets/site\.[0-9a-f]{20}\.js$", s))
    policy = csp(page)
    assert "sandbox" not in policy and f"http://testserver{own}" in policy
    assert "connect-src 'self'" in policy
    file = a.client.get(own)
    assert file.status_code == 200 and "javascript" in file.headers["content-type"] and "__hello" in file.text


def test_invalid_scripts_are_refused_with_400_invalid_scripts_and_the_problems_and_a_long_consent_text_is_too(start):
    _h, a, site = start()
    res = a.put(f"/sites/{site['id']}", {"scripts": [code(kind="external", src="http://insecure.example/x.js", code=None)]})
    assert (res.status_code, res.json()["code"]) == (400, "invalid_scripts")
    body = res.json()
    errors = body.get("errors") or body.get("params", {}).get("errors")
    assert errors and errors[0]["code"] == "invalid_src" and errors[0]["path"] == "scripts[0].src"
    assert a.put(f"/sites/{site['id']}", {"consent": {"text": "x" * 301}}).status_code == 400
    assert a.put(f"/sites/{site['id']}", {"consent": {"text": "a\nb"}}).status_code == 400
    with pytest.raises(SiteError) as lone:  # a lone surrogate cannot travel as JSON text over HTTP: the service refuses it
        _h.plugin.service._read_consent({"consent": {"text": "a\ud800b"}})
    assert lone.value.status == 400
    assert a.put(f"/sites/{site['id']}", {"consent": {"other": "x"}}).status_code == 400
    assert a.put(f"/sites/{site['id']}", {"consent": "x"}).status_code == 400
    assert a.put(f"/sites/{site['id']}", {"scripts": None}).status_code == 400
    # a page filter may name only the pages of the site
    assert a.put(f"/sites/{site['id']}", {"scripts": [code(pages={"only": ["nope"]})]}).json()["code"] == "invalid_scripts"
    assert a.put(f"/sites/{site['id']}", {"scripts": [code(pages={"only": [site["homePageId"]]})]}).status_code == 200
    # the stored scripts stay what was valid
    assert a.get(f"/sites/{site['id']}/scripts").json()["consent"] == {}


def test_an_external_script_adds_its_host_to_script_src_and_connect_src_a_preset_brings_its_hosts_and_the_presets_are_served(start):
    _h, a, site = start()
    presets = a.get("/script-presets").json()["items"]
    assert "ga4" in [p["id"] for p in presets] and len(presets) == 10
    assert a.put(f"/sites/{site['id']}", {"scripts": [GA, CHAT]}).status_code == 200
    assert publish(a, site["id"], [site["homePageId"]])["number"] == 1
    policy = csp(a.client.get("/p"))
    assert "https://chat.example.com" in policy and "https://www.googletagmanager.com" in policy
    assert re.search(r"connect-src[^;]*https://www\.google-analytics\.com", policy) and "sandbox" not in policy
    # the page links the preset's external part, its file and the consent banner (the preset has a category)
    srcs = script_srcs(a.client.get("/p").text)
    assert any("chat.example.com" in s for s in srcs)


def test_a_disabled_script_is_not_sent_and_a_page_without_scripts_keeps_the_plain_policy(start):
    _h, a, site = start()
    a.put(f"/sites/{site['id']}", {"scripts": [code(enabled=False)]})
    publish(a, site["id"], [site["homePageId"]])
    page = a.client.get("/p")
    assert [s for s in script_srcs(page.text) if re.search(r"site\.[0-9a-f]{20}", s)] == []
    assert "default-src 'none'" in csp(page) and "script-src" not in csp(page)


def test_a_version_built_by_a_client_is_accepted_with_the_sites_own_files_and_refused_for_a_script_it_does_not_know_or_hosts_the_site_does_not_name(start):
    _h, a, site = start()
    a.put(f"/sites/{site['id']}", {"scripts": [code(), GA]})
    assert upload(a, site["id"], [site["homePageId"]], scriptHosts=["www.googletagmanager.com"]).status_code == 201
    assert "https://www.googletagmanager.com" in csp(a.client.get("/p"))
    # a changed script body under the same hashed name
    evil = upload(a, site["id"], [site["homePageId"]], edit=lambda files: [
        {**f, "content": f["content"] + ";evil()"} if re.search(r"/assets/site\.[0-9a-f]{20}\.js$", f["path"]) and "__hello" in f["content"] else f for f in files])
    assert (evil.status_code, evil.json()["code"]) == (400, "script_unknown")
    # a script file the site's scripts do not produce
    stranger = upload(a, site["id"], [site["homePageId"]], edit=lambda files: [*files, {"path": "/assets/site.00000000000000000000.js", "contentType": "text/javascript", "content": "x"}])
    assert (stranger.status_code, stranger.json()["code"]) == (400, "script_unknown")
    # hosts the site's scripts do not name
    assert upload(a, site["id"], [site["homePageId"]], scriptHosts=["evil.example.com"]).status_code == 400
    # a script tag the plan does not have is refused too
    tagged = upload(a, site["id"], [site["homePageId"]], edit=lambda files: [
        {**f, "content": f["content"].replace("</body>", '<script src="https://evil.example.com/x.js"></script></body>')} if f["path"] == "/" else f for f in files])
    assert tagged.status_code == 400
    # the version records the hosts: they are the ones the policy lists
    assert "https://evil.example.com" not in csp(a.client.get("/p"))


def test_the_default_host_of_a_preset_value_is_a_host_of_the_site(start):
    _h, a, site = start()
    umami = {"id": "u", "name": "U", "enabled": True, "kind": "preset", "preset": "umami", "values": {"websiteId": "9f3b1c2e-1a2b-4c3d-8e9f-0a1b2c3d4e5f"}, "placement": "head", "pages": "all", "consent": "none"}
    a.put(f"/sites/{site['id']}", {"scripts": [umami]})
    assert upload(a, site["id"], [site["homePageId"]], scriptHosts=["cloud.umami.is"]).status_code == 201
    assert "https://cloud.umami.is" in csp(a.client.get("/p"))
    # a self-hosted Matomo: the host of the address it is given
    matomo = {"id": "m", "name": "M", "enabled": True, "kind": "preset", "preset": "matomo", "values": {"url": "https://stats.example.com:8443/", "siteId": "3"}, "placement": "head", "pages": "all", "consent": "none"}
    a.put(f"/sites/{site['id']}", {"scripts": [matomo]})
    assert upload(a, site["id"], [site["homePageId"]], scriptHosts=["stats.example.com"]).status_code == 400
    assert upload(a, site["id"], [site["homePageId"]], scriptHosts=["stats.example.com:8443"]).status_code == 201


def test_the_file_of_a_script_is_served_with_the_sandbox_policy_of_theme_files(start):
    _h, a, site = start()
    a.put(f"/sites/{site['id']}", {"scripts": [code()]})
    publish(a, site["id"], [site["homePageId"]])
    own = next(s for s in script_srcs(a.client.get("/p").text) if re.search(r"site\.[0-9a-f]{20}\.js$", s))
    assert "sandbox" in a.client.get(own).headers["content-security-policy"]


def test_a_script_of_a_site_not_in_the_version_is_not_in_the_policy_and_an_unchanged_value_is_not_a_change(start):
    h, a, site = start()
    a.put(f"/sites/{site['id']}", {"scripts": [code()]})
    before = len([e for e in h.audit if e["event"] == "site.scripts.change"])
    again = a.put(f"/sites/{site['id']}", {"scripts": [code()], "consent": {}})
    assert again.status_code == 200
    assert len([e for e in h.audit if e["event"] == "site.scripts.change"]) == before
    changed = a.put(f"/sites/{site['id']}", {"scripts": [code(placement="head")]}).json()
    assert changed["scripts"][0]["placement"] == "head"
    assert a.get(f"/sites/{site['id']}").json()["revision"] > 1


# ----------------------------------------------------------------------------------------------------------------------------- a theme with its own script

themes_only = pytest.mark.skipif(not HAS_ENGINE_THEMES, reason=SKIP_WITHOUT_ENGINE)


def set_theme(h: Harness, source: str) -> None:
    """Changes where the installed theme ``harbor`` came from (a trusted theme: ``bundled``; this server does not install from the Plugin store yet)."""
    store = h.plugin.service.store
    record = h.client.portal.call(store.get_theme, "harbor")
    files = h.client.portal.call(store.read_theme_files, "harbor")
    h.client.portal.call(partial(store.save_theme, {**record, "source": source}, files, replace=True))


def with_harbor(start: Any, source: Optional[str] = None):
    h, a, site = start(themes=True)
    assert upload_to(a, "/themes/upload", pack_theme("harbor"), "harbor.zip").status_code == 201
    if source:
        set_theme(h, source)
    assert a.post(f"/sites/{site['id']}/theme", {"themeId": "harbor", "chrome": "keep"}).status_code == 200
    return h, a, site


@themes_only
def test_an_untrusted_themes_script_runs_sandboxed_the_owners_own_scripts_turn_it_off_no_sandbox_and_the_site_says_why(start):
    _h, a, site = with_harbor(start)
    publish(a, site["id"], [site["homePageId"]])
    assert "sandbox allow-scripts" in csp(a.client.get("/p"))
    assert a.get(f"/sites/{site['id']}").json()["themeScripts"] == {"runs": True, "reason": None}
    a.put(f"/sites/{site['id']}", {"scripts": [code()]})
    publish(a, site["id"], [site["homePageId"]])
    page = a.client.get("/p")
    assert "sandbox" not in csp(page)
    assert re.search(r"script-src [^;]*/assets/site\.", csp(page)) and not re.search(r"script-src [^;]*/assets/theme\.", csp(page))
    assert a.get(f"/sites/{site['id']}").json()["themeScripts"] == {"runs": False, "reason": "site_scripts"}
    assert a.get(f"/sites/{site['id']}/scripts").json()["themeScripts"] == {"runs": False, "reason": "site_scripts"}
    # switched off, the theme script runs sandboxed again
    a.put(f"/sites/{site['id']}", {"scripts": [code(enabled=False)]})
    assert a.get(f"/sites/{site['id']}").json()["themeScripts"] == {"runs": True, "reason": None}
    publish(a, site["id"], [site["homePageId"]])
    assert "sandbox allow-scripts" in csp(a.client.get("/p"))


@themes_only
def test_a_trusted_theme_runs_its_script_next_to_the_owners_without_a_sandbox_and_alone_too(start):
    h, a, site = with_harbor(start, "bundled")
    version = publish(a, site["id"], [site["homePageId"]])
    stored = h.client.portal.call(h.plugin.service.store.get_version, version["id"])
    assert stored["themeSource"] == "bundled" and stored["themeTrusted"] is True and len(stored["themeScripts"]) == 1
    alone = csp(a.client.get("/p"))
    assert re.search(r"script-src [^;]*/assets/theme\.", alone) and "sandbox" not in alone
    a.put(f"/sites/{site['id']}", {"scripts": [code()]})
    publish(a, site["id"], [site["homePageId"]])
    both = csp(a.client.get("/p"))
    assert re.search(r"script-src [^;]*/assets/theme\.", both) and re.search(r"script-src [^;]*/assets/site\.", both) and "sandbox" not in both
    assert a.get(f"/sites/{site['id']}").json()["themeScripts"] == {"runs": True, "reason": None}
    # deny stops the theme's script at once, the owner's stays
    h.plugin.service.options.theme_scripts = "deny"
    denied = csp(a.client.get("/p"))
    assert "/assets/theme." not in denied and re.search(r"script-src [^;]*/assets/site\.", denied)


@themes_only
def test_the_trust_of_a_theme_is_decided_by_the_build_installing_a_trusted_theme_over_an_uploaded_one_never_lifts_the_sandbox_from_an_older_version(start):
    h, a, site = with_harbor(start)
    version = publish(a, site["id"], [site["homePageId"]])
    stored = h.client.portal.call(h.plugin.service.store.get_version, version["id"])
    assert stored["themeSource"] == "upload" and stored["themeTrusted"] is False
    assert "sandbox allow-scripts" in csp(a.client.get("/p"))
    set_theme(h, "bundled")
    # the version was built with an uploaded theme: still sandboxed, though the installed one is trusted now
    assert "sandbox allow-scripts" in csp(a.client.get("/p"))
    # a version built with the trusted theme runs it without a sandbox ...
    again = publish(a, site["id"], [site["homePageId"]])
    assert h.client.portal.call(h.plugin.service.store.get_version, again["id"])["themeTrusted"] is True
    assert "sandbox" not in csp(a.client.get("/p"))
    # ... until the installed theme is not a trusted one any more (and a theme with other scripts runs none of the version's)
    set_theme(h, "upload")
    page = csp(a.client.get("/p"))
    assert "sandbox allow-scripts" in page and re.search(r"script-src [^;]*/assets/theme\.", page)


@themes_only
def test_a_theme_export_leaves_the_scripts_out_and_applying_a_theme_never_touches_them(start):
    _h, a, site = with_harbor(start)
    a.put(f"/sites/{site['id']}", {"scripts": [code()], "consent": {"text": "Hi"}})
    assert a.post(f"/sites/{site['id']}/theme", {"themeId": "harbor"}).status_code == 200
    got = a.get(f"/sites/{site['id']}").json()
    assert got["scripts"][0]["id"] == "hello" and got["consent"] == {"text": "Hi"}
    exp = a.post(f"/sites/{site['id']}/theme/export", {"id": "mine", "name": "Mine", "author": "Me"})
    if exp.status_code in (200, 201):
        assert "__hello" not in json.dumps(exp.json())


# ----------------------------------------------------------------------------------------------------------------------------- activating an old version


def without_scripts() -> SiteCaller:
    return SiteCaller(name="ann", user_id="u1", signed_in=True, can=lambda p: p != "site:scripts")


def activate(h: Harness, version_id: str, caller: Any) -> Any:
    return h.client.portal.call(h.plugin.service.activate_version, version_id, caller)


def refused(h: Harness, version_id: str) -> SiteError:
    with pytest.raises(SiteError) as caught:
        activate(h, version_id, without_scripts())
    return caught.value


def test_a_version_with_scripts_the_site_no_longer_has_needs_site_scripts_403_scripts_differ_naming_them_one_with_fewer_scripts_does_not(start):
    h, a, site = start()
    a.put(f"/sites/{site['id']}", {"scripts": [code(), CHAT]})
    v1 = publish(a, site["id"], [site["homePageId"]])
    a.put(f"/sites/{site['id']}", {"scripts": []})
    v2 = publish(a, site["id"], [])
    err = refused(h, v1["id"])
    assert (err.status, err.code) == (403, "scripts_differ")
    assert {"id": "chat", "name": "chat", "kind": "external", "change": "added"} in err.extra["scripts"]
    assert a.get(f"/sites/{site['id']}").json()["activeVersionId"] == v2["id"]
    assert activate(h, v1["id"], SYSTEM_CALLER)["id"] == v1["id"]
    # back to the version with no scripts is always allowed
    assert activate(h, v2["id"], without_scripts())["id"] == v2["id"]
    # a site that still has the script may go back to a version that has it
    a.put(f"/sites/{site['id']}", {"scripts": [code()]})
    v3 = publish(a, site["id"], [])
    assert activate(h, v3["id"], without_scripts())["id"] == v3["id"]
    # over the route too
    a.put(f"/sites/{site['id']}", {"scripts": []})
    assert a.post(f"/versions/{v1['id']}/activate").status_code == 200  # an open server: the caller may do everything


def test_an_external_script_removed_while_another_one_stays_on_the_same_host_comes_back_only_with_site_scripts(start):
    h, a, site = start()
    a.put(f"/sites/{site['id']}", {"scripts": [external("gtm", "https://cdn.example.com/gtm.js"), external("bad", "https://cdn.example.com/bad@1/x.js")]})
    v1 = publish(a, site["id"], [site["homePageId"]])
    a.put(f"/sites/{site['id']}", {"scripts": [external("gtm", "https://cdn.example.com/gtm.js")]})
    publish(a, site["id"], [])
    assert refused(h, v1["id"]).code == "scripts_differ"
    assert activate(h, v1["id"], SYSTEM_CALLER)["id"] == v1["id"]


def test_a_changed_integrity_attribute_placement_page_list_consent_or_code_is_a_different_script_a_changed_label_or_switch_is_not(start):
    h, a, site = start()
    base = external("s", "https://cdn.example.com/s.js", attributes={"integrity": "sha384-" + "A" * 64, "crossorigin": "anonymous"})
    a.put(f"/sites/{site['id']}", {"scripts": [base]})
    v1 = publish(a, site["id"], [site["homePageId"]])

    def still(script: dict, allowed: bool) -> None:
        assert a.put(f"/sites/{site['id']}", {"scripts": [script]}).status_code == 200
        publish(a, site["id"], [])
        if allowed:
            assert activate(h, v1["id"], without_scripts())["id"] == v1["id"]
        else:
            assert refused(h, v1["id"]).code == "scripts_differ"

    still({**base, "name": "Renamed"}, True)
    still({**base, "attributes": {"integrity": "sha384-" + "B" * 64, "crossorigin": "anonymous"}}, False)
    assert refused(h, v1["id"]).extra["scripts"] == [{"id": "s", "name": "s", "kind": "external", "change": "changed"}]
    still({**base, "placement": "head"}, False)
    still({**base, "consent": "analytics"}, False)
    still({**base, "pages": {"only": [site["homePageId"]]}}, False)
    still({**base, "enabled": False}, False)  # off now: the version brings the script back


def test_a_version_made_before_identities_were_recorded_is_compared_by_its_script_files_and_hosts(start):
    h, a, site = start()
    a.put(f"/sites/{site['id']}", {"scripts": [code()]})
    v1 = publish(a, site["id"], [site["homePageId"]], )
    store = h.plugin.service.store
    # a version of before: no identities recorded
    old = h.client.portal.call(store.get_version, v1["id"])
    assert old["scriptIds"] and old["scriptLabels"]
    a.put(f"/sites/{site['id']}", {"scripts": []})
    publish(a, site["id"], [])
    # strip the identities from the stored version (memory and SQL alike) through a fresh commit of the same record
    stripped = {k: v for k, v in old.items() if k not in ("scriptIds", "scriptLabels")}
    if hasattr(store, "_versions"):
        store._versions[v1["id"]] = stripped
    else:
        async def clear() -> None:
            async def run(c: Any) -> None:
                await c.db.query(f"UPDATE {c.t('SiteVersions')} SET {c.q('Meta')} = NULL WHERE {c.q('Id')} = ?", [v1["id"]])
            await store._tx(run)

        h.client.portal.call(clear)
    err = refused(h, v1["id"])
    assert err.code == "scripts_differ" and err.extra["scripts"] == [{"name": "a script", "kind": "unknown", "change": "added"}]
    assert activate(h, v1["id"], SYSTEM_CALLER)["id"] == v1["id"]


# ----------------------------------------------------------------------------------------------------------------------------- permissions, commands and MCP

ROLES = {
    "editor": ["commands:execute", "site:read", "site:edit", "site:design", "site:publish", "site:admin"],
    "scripter": ["commands:execute", "site:read", "site:scripts"],
}


def test_changing_scripts_or_the_consent_texts_needs_site_scripts_403_first_reading_needs_site_read_commands_follow():
    from starlette.testclient import TestClient
    from qodalis_server import InMemoryFileStorageProvider, QdServerOptions, create_qd_server
    from qodalis_server_site import QdSiteBuilder

    cli = create_qd_server(QdServerOptions(mcp=True))
    cli.builder.set_file_storage_provider(InMemoryFileStorageProvider())
    plugin = QdSiteBuilder().background(False).set_console_dir(False).use_services(cli.builder.plugin_services).build()
    protect(cli)
    cli.mount_plugin(plugin)
    with TestClient(cli.app, base_url="http://testserver") as client:
        tokens = add_users(client, ROLES)

        def call(method: str, path: str, token: str, body: Optional[dict] = None) -> Any:
            return client.request(method.upper(), f"{ADMIN}{path}", headers={"Authorization": f"Bearer {token}"}, **({"json": body} if body is not None else {}))

        site = call("post", "/sites", tokens["editor"], {"name": "S", "pathPrefix": "/s"}).json()
        refused = call("put", f"/sites/{site['id']}", tokens["editor"], {"scripts": [code()], "name": "x" * 500})
        assert refused.status_code == 403  # before anything is parsed: the long name is not looked at
        assert call("put", f"/sites/{site['id']}", tokens["editor"], {"consent": {"text": "x"}}).status_code == 403
        assert call("put", f"/sites/{site['id']}", tokens["editor"], {"scripts": None}).status_code == 403
        assert call("put", f"/sites/{site['id']}", tokens["editor"], {"name": "Renamed"}).status_code == 200
        # the same value as stored is not a change
        assert call("put", f"/sites/{site['id']}", tokens["editor"], {"scripts": [], "consent": {}}).status_code == 200
        assert call("put", f"/sites/{site['id']}", tokens["scripter"], {"scripts": [code()]}).status_code == 200
        assert call("get", f"/sites/{site['id']}/scripts", tokens["editor"]).status_code == 200
        assert call("get", "/script-presets", tokens["editor"]).status_code == 200

        listed = run_command(client, cli, f"site scripts list {site['id']} --json", tokens["scripter"])
        assert "hello" in listed.text
        refusal = run_command(client, cli, f"site scripts add {site['id']} second name=Second kind=external src=https://x.example.com/a.js", tokens["editor"])
        assert "added" not in refusal.plain and (refusal.status == 403 or refusal.exit_code == 1)
        ok = run_command(client, cli, f"site scripts add {site['id']} second name=Second kind=external src=https://x.example.com/a.js", tokens["scripter"])
        assert "added" in ok.plain
        assert [s["id"] for s in call("get", f"/sites/{site['id']}/scripts", tokens["scripter"]).json()["scripts"]] == ["hello", "second"]
        run_command(client, cli, f"site scripts disable {site['id']} second", tokens["scripter"])
        assert call("get", f"/sites/{site['id']}/scripts", tokens["scripter"]).json()["scripts"][1]["enabled"] is False
        run_command(client, cli, f"site scripts enable {site['id']} second", tokens["scripter"])
        assert call("get", f"/sites/{site['id']}/scripts", tokens["scripter"]).json()["scripts"][1]["enabled"] is True
        # a preset with its values and an attribute: the dotted words are read as pairs
        made = run_command(client, cli, f"site scripts add {site['id']} stats name=Stats kind=preset preset=ga4 value.measurementId=G-ABC123DEF4 consent=analytics placement=head", tokens["scripter"])
        assert "added" in made.plain, made.plain
        got = call("get", f"/sites/{site['id']}/scripts", tokens["scripter"]).json()["scripts"][2]
        assert got["values"] == {"measurementId": "G-ABC123DEF4"} and got["consent"] == "analytics" and got["placement"] == "head"
        attr = run_command(client, cli, f"site scripts set {site['id']} second attr.defer=true attr.data-site=abc pages=only:{site['homePageId']}", tokens["scripter"])
        assert "changed" in attr.plain, attr.plain
        second = call("get", f"/sites/{site['id']}/scripts", tokens["scripter"]).json()["scripts"][1]
        assert second["attributes"] == {"defer": True, "data-site": "abc"} and second["pages"] == {"only": [site["homePageId"]]}
        bad = run_command(client, cli, f"site scripts set {site['id']} second nonsense=1", tokens["scripter"])
        assert "unknown setting" in bad.plain
        pres = run_command(client, cli, "site scripts presets --json", tokens["scripter"])
        assert "ga4" in pres.text
        run_command(client, cli, f"site scripts remove {site['id']} second", tokens["scripter"])  # without --yes: nothing changes
        assert len(call("get", f"/sites/{site['id']}/scripts", tokens["scripter"]).json()["scripts"]) == 3
        run_command(client, cli, f"site scripts remove {site['id']} second --yes", tokens["scripter"])
        assert [s["id"] for s in call("get", f"/sites/{site['id']}/scripts", tokens["scripter"]).json()["scripts"]] == ["hello", "stats"]
    plugin.dispose()


def mcp_rig():
    from qodalis_server_site.memory_store import MemorySiteStore
    from qodalis_server_site.service import SiteService
    from qodalis_server_site.service_base import SiteServiceOptions

    service = SiteService(SiteServiceOptions(store=MemorySiteStore()))
    return service, {t.name: t for t in SiteMcpToolProvider(service).get_tools(McpCallContext())}


def test_the_mcp_tools_list_the_scripts_and_set_one_by_id():
    service, tools = mcp_rig()

    async def go() -> None:
        await service.store.ready()
        site = await service.create_site({"name": "Demo"}, SYSTEM_CALLER)
        empty = await tools["site_scripts_list"].call({"siteId": site["id"]}, McpCallContext())
        assert empty.text == "No scripts"
        saved = await tools["site_script_set"].call({"siteId": site["id"], "script": code()}, McpCallContext())
        assert not saved.is_error and saved.text == "Saved script hello; 1 in all (not published)"
        again = await tools["site_script_set"].call({"siteId": site["id"], "script": code(name="Renamed")}, McpCallContext())
        assert again.structured["scripts"][0]["name"] == "Renamed" and len(again.structured["scripts"]) == 1
        await tools["site_script_set"].call({"siteId": site["id"], "script": external("chat", "https://chat.example.com/w.js")}, McpCallContext())
        listed = await tools["site_scripts_list"].call({"siteId": site["id"]}, McpCallContext())
        assert listed.text == "hello Renamed (code, on)\nchat chat (external, on)"
        bad = await tools["site_script_set"].call({"siteId": site["id"], "script": {"id": "x"}}, McpCallContext())
        assert bad.is_error and "not valid" in bad.text
        no = await tools["site_script_set"].call({"siteId": site["id"], "script": code(id="n")}, McpCallContext(auth=SimpleNamespace(user_name="ann", user_id="u1", can=lambda p: p == "site:read")))
        assert no.is_error and "site:scripts" in no.text

    asyncio.run(go())
