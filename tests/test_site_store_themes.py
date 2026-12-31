"""The theme, action-press and version-source parts of the store contract (memory, SQLite and the real databases when configured)."""

from __future__ import annotations

import pytest

from qodalis_server_site.model import StoreConflictError

from .test_site_store import commit, form, media, page, site, store, submission, t, version, vfile  # noqa: F401


def theme(id_="aurora", ver="1.0.0", name="Aurora", **kw):
    base = {"id": id_, "version": ver, "name": name, "author": "Qodalis", "description": "A calm theme", "source": "bundled", "package": None,
            "integrity": "sha256-x", "manifest": {"id": id_, "version": ver}, "hasScripts": False, "size": 12, "installedAt": t(1), "installedBy": None}
    base.update(kw)
    return base


def tfile(path, content="body{}"):
    return {"path": path, "contentType": "text/css", "size": len(content), "hash": "h-" + path, "content": content}


async def test_theme_install_replace_conflict_and_files(store):
    await store.save_theme(theme(), [tfile("/theme.css"), tfile("/a/b.css", "é")], replace=False)
    got = await store.get_theme("aurora")
    assert got == theme()
    with pytest.raises(StoreConflictError):
        await store.save_theme(theme(ver="2.0.0"), [], replace=False)
    assert [f["path"] for f in await store.list_theme_files("aurora")] == ["/a/b.css", "/theme.css"]
    assert all("content" not in f for f in await store.list_theme_files("aurora"))
    assert (await store.get_theme_file("aurora", "/a/b.css"))["content"] == "é"
    assert await store.get_theme_file("aurora", "/none") is None
    await store.save_theme(theme(ver="2.0.0", hasScripts=True), [tfile("/theme.css", "new")], replace=True)
    assert (await store.get_theme("aurora"))["version"] == "2.0.0" and (await store.get_theme("aurora"))["hasScripts"] is True
    assert [f["content"] for f in await store.read_theme_files("aurora")] == ["new"]
    assert await store.get_theme("nope") is None


async def test_theme_listing_search_paging_and_usage(store):
    for i, n in enumerate(["Zen", "Alpha", "Mid"]):
        await store.save_theme(theme(f"t{i}", name=n, description="x_y" if n == "Mid" else "plain"), [])
    page1 = await store.list_themes(None, 0, 2)
    assert [x["name"] for x in page1["items"]] == ["Alpha", "Mid"] and page1["total"] == 3
    assert [x["id"] for x in (await store.list_themes("X_Y", 0, 10))["items"]] == ["t2"]  # the underscore is not a wildcard
    assert (await store.list_themes("%", 0, 10))["total"] == 0
    assert [x["name"] for x in await store.all_themes()] == ["Alpha", "Mid", "Zen"]
    await store.save_site(site("S1", name="B", themeId="t0", themeVersion="1.0.0", themeScheme="dark"), create=True)
    await store.save_site(site("S2", name="A", themeId="t0"), create=True)
    assert await store.theme_usage() == {"t0": 2}
    assert [s["id"] for s in await store.sites_using_theme("t0")] == ["S2", "S1"]
    got = await store.get_site("S1")
    assert (got["themeId"], got["themeVersion"], got["themeScheme"]) == ("t0", "1.0.0", "dark")
    assert await store.delete_theme("t0", unless_used=True) is False and await store.get_theme("t0")
    assert await store.delete_theme("t1", unless_used=True) is True and await store.get_theme("t1") is None
    assert await store.delete_theme("t0") is True and await store.read_theme_files("t0") == []


async def test_site_new_columns_roundtrip_and_default(store):
    await store.save_site(site("S1"), create=True)
    s = await store.get_site("S1")
    if store.kind == "database":  # the memory store hands back what the service saved; the SQL mapper fills the defaults of a row of before
        assert (s["themeId"], s["maintenance"], s["texts"], s["scripts"], s["consent"], s["actions"]) == (None, None, {}, [], {}, [])
    full = site("S2", maintenance={"message": "back soon"}, texts={"a": "b"}, scripts=[{"id": "x"}], consent={"accept": "Ok"}, actions=[{"id": "A1"}])
    await store.save_site(full, create=True)
    s2 = await store.get_site("S2")
    assert (s2["maintenance"], s2["texts"], s2["scripts"], s2["consent"], s2["actions"]) == ({"message": "back soon"}, {"a": "b"}, [{"id": "x"}], {"accept": "Ok"}, [{"id": "A1"}])


async def test_form_moderation_media_decorative_and_submission_data_and_status_lists(store):
    await store.save_site(site(), create=True)
    await store.save_form({**form(), "moderation": False}, create=True)
    assert (await store.get_form("F1"))["moderation"] is False
    await store.save_form(form("F2"), create=True)
    assert (await store.get_form("F2"))["moderation"] is True
    await store.save_media({**media("M1"), "decorative": True}, create=True)
    await store.save_media(media("M2"), create=True)
    assert (await store.get_media("M1"))["decorative"] is True and (await store.get_media("M2"))["decorative"] is False
    for i, st in enumerate(["new", "read", "spam"], 1):
        await store.save_submission(submission(f"U{i}", created=i, status=st))
    assert (await store.list_submissions("F1", ["new", "spam"], 0, 10))["total"] == 2
    assert (await store.list_submissions("F1", "read", 0, 10))["total"] == 1
    assert (await store.list_submissions("F1", None, 0, 10))["total"] == 3
    await store.set_submission_data("U1", {"email": "x@y.z"})
    assert (await store.get_submission("U1"))["data"] == {"email": "x@y.z"}


async def test_a_version_keeps_what_it_was_built_with_the_theme_source_and_script_hashes_and_the_identity_of_each_owner_script(store):
    await store.save_site(site(), create=True)
    await store.save_page(page(), create=True, keep_revisions=5)
    meta = {"themeSource": "bundled", "themeTrusted": True, "themeScripts": ["0123456789abcdef0123"], "scriptIds": ["a" * 20, "b" * 20],
            "scriptLabels": {"a" * 20: {"id": "ga", "name": "GA", "kind": "preset"}, "b" * 20: {"id": "chat", "name": "Chat", "kind": "external"}}}
    v = version("V1", "S1", 1, themeId="aurora", themeVersion="1.0.0", scriptHosts=["cdn.example.com"], **meta)
    await store.commit_publish(commit("S1", v))
    assert await store.get_version("V1") == v
    # an untrusted source says so; a version with nothing recorded has none of the keys
    v2 = version("V2", "S1", 2, themeSource="upload", themeTrusted=False)
    await store.commit_publish(commit("S1", v2))
    assert await store.get_version("V2") == v2
    await store.commit_publish(commit("S1", version("V3", "S1", 3)))
    assert not {"themeSource", "themeTrusted", "themeScripts", "scriptIds", "scriptLabels"} & set(await store.get_version("V3"))


async def test_versions_keep_theme_script_hosts_encoding_and_source(store):
    await store.save_site(site(), create=True)
    await store.save_page(page(), create=True, keep_revisions=5)
    v = version("V1", "S1", 1, themeId="aurora", themeVersion="1.0.0", scriptHosts=["cdn.example.com"])
    files = [vfile("/"), {**vfile("/a.png"), "contentType": "image/png", "content": "AAEC", "encoding": "base64"}]
    await store.commit_publish({**commit("S1", v, files), "source": '{"k":1}'})
    assert await store.get_version("V1") == v
    assert await store.get_version_source("V1") == '{"k":1}'
    assert (await store.get_version_file("V1", "/a.png"))["encoding"] == "base64" and "encoding" not in await store.get_version_file("V1", "/")
    v2 = version("V2", "S1", 2)
    await store.commit_publish(commit("S1", v2))
    assert "themeId" not in await store.get_version("V2") and await store.get_version_source("V2") is None
    await store.commit_publish({**commit("S1", version("V3", "S1", 3), keep=1), "source": "s3"})
    assert await store.get_version("V1") is None and await store.get_version_source("V1") is None  # pruned with its source
    await store.delete_version("V2") if await store.get_version("V2") else None
    await store.set_active_version("S1", None, "2026-12-14T10:00:30.000Z")  # V3 is the live one: the store does not delete it
    await store.delete_version("V3")
    assert await store.get_version_source("V3") is None


async def test_action_presses_count_refusals_and_are_removed_with_the_site(store):
    await store.save_site(site(), create=True)
    assert await store.press_stats("S1", "A1", t(0)) == {"total": 0, "last7Days": 0, "lastAt": None, "refused": 0, "lastRefused": None}
    await store.add_press({"id": "P1", "siteId": "S1", "actionId": "A1", "at": t(5), "ipHash": "h"})
    await store.add_press({"id": "P2", "siteId": "S1", "actionId": "A1", "at": t(9), "ipHash": None})
    await store.add_refusals("S1", "A1", 3, t(10), "rate_limited")
    await store.add_refusals("S1", "A2", 1, t(11), "disabled")  # a refusal first makes the row
    assert await store.press_stats("S1", "A1", t(6)) == {"total": 2, "last7Days": 1, "lastAt": t(9), "refused": 3,
                                                          "lastRefused": {"at": t(10), "reason": "rate_limited"}}
    a2 = await store.press_stats("S1", "A2", t(0))
    assert (a2["total"], a2["refused"], a2["lastAt"]) == (0, 1, None)
    await store.add_press({"id": "P3", "siteId": "S1", "actionId": "A2", "at": t(12), "ipHash": "h"})
    assert (await store.press_stats("S1", "A2", t(0)))["total"] == 1
    await store.purge_presses(t(8))
    s1 = await store.press_stats("S1", "A1", t(0))
    assert (s1["total"], s1["last7Days"]) == (2, 1)  # the counters stay, only old accepted presses go
    await store.delete_presses("S1", "A1")
    assert (await store.press_stats("S1", "A1", t(0)))["total"] == 0 and (await store.press_stats("S1", "A2", t(0)))["total"] == 1
    await store.delete_site("S1")
    assert (await store.press_stats("S1", "A2", t(0)))["total"] == 0
