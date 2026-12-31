"""Themes, step 2 (Node: site-themes-install.test.ts): install and manage.  Upload a package (zip), check it, store it; list, show, files, download, remove,
replace.  The rules are in "Themes rules" of the Node plugin's CHOICES.md.  The packages are the engine repo's own themes, changed where a test needs it."""

from __future__ import annotations

import base64
import json
from typing import Any, Iterator

import pytest

from qodalis_server_site.theme_zip import read_zip
from qodalis_server_site.themes import compare_versions

from .site_helpers import ADMIN, STORES, Api, start_site
from .site_themes_helpers import HAS_ENGINE_THEMES, SKIP_WITHOUT_ENGINE, edit_json, pack_theme, start_themes, upload_to, with_version

needs_engine = pytest.mark.skipif(not HAS_ENGINE_THEMES, reason=SKIP_WITHOUT_ENGINE)


def test_compare_versions_orders_semantic_versions_pre_releases_below_their_release():
    assert compare_versions("1.2.3", "1.2.3") == 0
    assert compare_versions("1.2.3", "1.10.0") < 0
    assert compare_versions("2.0.0", "1.99.99") > 0
    assert compare_versions("1.0.0-rc.1", "1.0.0") < 0
    assert compare_versions("1.0.0-rc.2", "1.0.0-rc.10") < 0
    assert compare_versions("1.0.0-alpha", "1.0.0-1") > 0
    assert compare_versions("1.0.0+build5", "1.0.0") == 0
    assert compare_versions("1.0.0-alpha", "1.0.0-alpha.1") < 0
    assert compare_versions("1.0.0-beta", "1.0.0-alpha") > 0


@pytest.fixture(params=STORES)
def env(request: Any) -> Iterator[tuple[Any, Api]]:
    h = start_themes(request.param)
    try:
        yield h, Api(h)
    finally:
        h.dispose()


@needs_engine
def test_uploads_a_package_201_with_the_item_list_show_files_download_answer_from_what_was_stored(env):
    h, a = env
    data = pack_theme("harbor")
    res = upload_to(a, "/themes/upload", data)
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["id"] == "harbor" and body["name"] == "Harbor" and body["source"] == "upload" and body["hasScripts"] is True
    assert body["usedBy"] == 0 and body["update"] is None and body["builtin"] is False and isinstance(body["warnings"], list)
    assert body["cover"] == f"{ADMIN}/themes/harbor/files/screenshots/cover.png"
    assert body["size"] == len(data)

    listed = a.get("/themes")
    assert listed.status_code == 200 and listed.json()["total"] == 1
    assert listed.json()["items"][0]["id"] == "harbor" and listed.json()["items"][0]["version"] == body["version"]

    show = a.get("/themes/harbor")
    assert show.status_code == 200
    s = show.json()
    assert s["manifest"]["id"] == "harbor" and s["integrity"].startswith("sha512-") and s["sites"] == []
    assert "theme.json" in [f["path"] for f in s["files"]]
    assert all(len(f["hash"]) == 64 for f in s["files"])
    assert s["contents"]["pages"] > 0 and s["screenshots"][0] == body["cover"]

    download = a.get("/themes/harbor/download")
    assert download.status_code == 200
    assert download.headers["content-type"] == "application/zip"
    assert download.headers["content-disposition"] == f'attachment; filename="harbor-{body["version"]}.zip"'
    # the files come back out of the archive, packed again from what was stored (the plugin's writer is deterministic)
    assert download.content == data
    assert sorted(f["path"] for f in read_zip(download.content)["files"]) == sorted(f["path"] for f in s["files"])


@needs_engine
def test_serves_only_the_files_a_browser_may_be_sent_sandboxed_and_never_sniffed_the_rest_is_404(env):
    h, a = env
    upload_to(a, "/themes/upload", pack_theme("harbor"))
    cover = a.get("/themes/harbor/files/screenshots/cover.png")
    assert cover.status_code == 200
    assert cover.headers["content-type"] == "image/png"
    assert cover.headers["x-content-type-options"] == "nosniff"
    assert cover.headers["content-security-policy"] == "sandbox; default-src 'none'; style-src 'unsafe-inline'"
    assert cover.headers["cache-control"] == "private, no-cache"
    etag = cover.headers["etag"]
    assert len(etag) == 34 and etag[0] == '"'
    assert a.get("/themes/harbor/files/screenshots/cover.png", headers={"If-None-Match": etag}).status_code == 304
    assert a.get("/themes/harbor/files/screenshots/cover.png", headers={"If-None-Match": f"W/{etag}, \"x\""}).status_code == 304
    css = a.get("/themes/harbor/files/css/harbor.css")
    assert (css.status_code, css.headers["content-type"]) == (200, "text/css; charset=utf-8")
    assert a.get("/themes/harbor/files/js/harbor.js").headers["content-type"] == "text/javascript; charset=utf-8"
    for path in ["theme.json", "package.json", "blocks/opening-hours.html", "parts/header.json", "licenses/OFL.txt", "css/missing.css", "../theme.json", "%2e%2e/theme.json", "README.md"]:
        assert a.get(f"/themes/harbor/files/{path}").status_code == 404, path
    assert a.get("/themes/nope/files/screenshots/cover.png").status_code == 404


@needs_engine
def test_check_a_good_package_is_ok_with_its_manifest_the_files_are_not_installed(env):
    h, a = env
    res = upload_to(a, "/themes/check", pack_theme("harbor"))
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True and body["manifest"]["id"] == "harbor" and body["errors"] == [] and isinstance(body["warnings"], list)
    assert "replaces" not in body
    assert a.get("/themes").json()["total"] == 0
    upload_to(a, "/themes/upload", pack_theme("harbor"))
    again = upload_to(a, "/themes/check", pack_theme("harbor", with_version("9.0.0"))).json()
    assert again["replaces"]["id"] == "harbor" and again["replaces"]["source"] == "upload" and again["replaces"]["usedBy"] == 0


@needs_engine
def test_check_a_bad_package_is_an_answer_with_the_codes_files_and_lines_never_an_exception_a_file_that_is_not_a_zip_too(env):
    h, a = env
    bad = upload_to(a, "/themes/check", pack_theme("harbor", lambda files, m: files.append({"path": "extra/evil.js", "content": "alert(1)"})))
    assert bad.status_code == 200
    assert bad.json()["ok"] is False and len(bad.json()["errors"]) > 0
    first = bad.json()["errors"][0]
    assert isinstance(first["path"], str) and isinstance(first["code"], str) and isinstance(first["message"], str)
    not_zip = upload_to(a, "/themes/check", b"this is not a zip file at all")
    assert not_zip.status_code == 200
    assert not_zip.json()["ok"] is False and not_zip.json()["manifest"] is None
    assert [(e["path"], e["code"]) for e in not_zip.json()["errors"]] == [("", "invalid_archive")]
    none = a.client.post(f"{ADMIN}/themes/check")
    assert (none.status_code, none.json()["code"], none.json()["field"]) == (400, "required", "file")


@needs_engine
def test_upload_of_a_bad_package_is_400_invalid_package_with_every_error_and_installs_nothing(env):
    h, a = env
    res = upload_to(a, "/themes/upload", pack_theme("harbor", lambda files, m: files.append({"path": "extra/evil.js", "content": "alert(1)"})))
    assert res.status_code == 400
    body = res.json()
    assert body["code"] == "invalid_package" and body["field"] == "file"
    assert all(e["message"] and isinstance(e["path"], str) for e in body["errors"])
    assert a.get("/themes").json()["total"] == 0
    not_zip = upload_to(a, "/themes/upload", b"nope")
    assert (not_zip.status_code, not_zip.json()["code"], not_zip.json()["errors"][0]["code"]) == (400, "invalid_package", "invalid_archive")


@needs_engine
def test_an_installed_id_is_409_theme_exists_replace_with_a_newer_version_is_200_older_is_409_theme_newer_unless_downgrade(env):
    h, a = env
    v1 = upload_to(a, "/themes/upload", pack_theme("harbor", with_version("1.0.0"))).json()
    assert v1["version"] == "1.0.0"
    dup = upload_to(a, "/themes/upload", pack_theme("harbor", with_version("1.1.0")))
    assert dup.status_code == 409
    assert dup.json()["code"] == "theme_exists" and dup.json()["installed"] == {"id": "harbor", "version": "1.0.0", "source": "upload"}
    up = upload_to(a, "/themes/upload?replace=1", pack_theme("harbor", with_version("1.1.0")))
    assert up.status_code == 200 and up.json()["version"] == "1.1.0" and up.json()["previousVersion"] == "1.0.0"
    assert a.get("/themes/harbor").json()["version"] == "1.1.0"
    older = upload_to(a, "/themes/upload?replace=1", pack_theme("harbor", with_version("1.0.5")))
    assert (older.status_code, older.json()["code"]) == (409, "theme_newer")
    assert a.get("/themes/harbor").json()["version"] == "1.1.0"
    down = upload_to(a, "/themes/upload?replace=1&downgrade=1", pack_theme("harbor", with_version("1.0.5")))
    assert (down.status_code, down.json()["version"]) == (200, "1.0.5")
    same = upload_to(a, "/themes/upload?replace=true", pack_theme("harbor", with_version("1.0.5")))
    # the same package again changes nothing and is not audited as an update
    assert (same.status_code, same.json().get("unchanged")) == (200, True)
    assert a.get("/themes").json()["total"] == 1
    assert [e["event"] for e in h.audit if str(e["event"]).startswith("site.theme.")] == ["site.theme.install", "site.theme.update", "site.theme.update"]


@needs_engine
def test_lists_paginated_as_items_total_with_q_a_bad_page_or_size_is_400(env):
    h, a = env
    for theme_id in ["harbor", "lumen", "quill"]:
        assert upload_to(a, "/themes/upload", pack_theme(theme_id)).status_code == 201
    first = a.get("/themes?page=1&size=2").json()
    assert first["total"] == 3 and [t["id"] for t in first["items"]] == ["harbor", "lumen"]
    assert [t["id"] for t in a.get("/themes?page=2&size=2").json()["items"]] == ["quill"]
    q = a.get("/themes?q=QUILL").json()
    assert q["total"] == 1 and q["items"][0]["id"] == "quill"
    assert a.get("/themes?size=0").status_code == 400
    assert a.get("/themes?page=x").status_code == 400


def theme_version(h: Any, theme_id: str) -> str:
    """The version of the theme in the events of the harness (the removed one is gone from the store)."""
    return next(e["data"]["version"] for e in h.events if e["type"] == "site:theme-installed" and e["data"]["themeId"] == theme_id)


async def use_theme(h: Any, site_id: str, theme_id: str) -> None:
    store = h.plugin.store
    record = await store.get_site(site_id)
    await store.save_site({**record, "themeId": theme_id, "themeVersion": "3.1.1", "revision": record["revision"] + 1}, create=False)


@needs_engine
def test_removes_a_theme_204_audited_a_missing_one_is_404_a_theme_a_site_uses_is_409_theme_in_use_with_the_sites(env):
    h, a = env
    upload_to(a, "/themes/upload", pack_theme("harbor"))
    upload_to(a, "/themes/upload", pack_theme("lumen"))
    site = a.site(name="Shop", pathPrefix="/shop")
    h.client.portal.call(use_theme, h, site["id"], "harbor")
    used = a.delete("/themes/harbor")
    assert used.status_code == 409
    assert used.json()["code"] == "theme_in_use" and used.json()["sites"] == [{"id": site["id"], "name": "Shop"}] and used.json()["total"] == 1
    shown = a.get("/themes/harbor").json()
    assert shown["sites"] == [{"id": site["id"], "name": "Shop"}] and shown["usedBy"] == 1
    assert next(t for t in a.get("/themes").json()["items"] if t["id"] == "harbor")["usedBy"] == 1
    assert a.get("/themes/harbor/sites?page=1&size=1").json() == {"total": 1, "items": [{"id": site["id"], "name": "Shop"}]}
    assert a.delete("/themes/lumen").status_code == 204
    assert a.get("/themes/lumen").status_code == 404
    assert a.delete("/themes/lumen").status_code == 404
    assert a.delete("/themes/base").json()["code"] == "theme_builtin"
    assert any(e["event"] == "site.theme.remove" and e["target"] == "theme:lumen" for e in h.audit)
    types = [e["type"] for e in h.events if str(e["type"]).startswith("site:theme-")]
    assert types == ["site:theme-installed", "site:theme-installed", "site:theme-removed"]
    theme_events = [e for e in h.events if str(e["type"]).startswith("site:theme-")]
    assert theme_events[-1]["data"] == {"themeId": "lumen", "name": "Lumen", "version": theme_version(h, "lumen"), "source": "upload"}
    assert theme_events[0]["data"] == {"themeId": "harbor", "name": "Harbor", "version": theme_events[0]["data"]["version"], "source": "upload", "updated": False}


def test_a_theme_that_does_not_exist_is_404_on_show_files_and_download_a_malformed_id_too(env):
    h, a = env
    for path in ["/themes/nope", "/themes/nope/download", "/themes/NOPE", "/themes/a%20b", "/themes/nope/sites"]:
        assert a.get(path).status_code == 404, path


@needs_engine
def test_the_reserved_prefixes_are_the_servers_own_the_mounts_of_the_plugins_are_read_from_the_server(env):
    h, a = env
    h.cli.builder.plugin_services.set("server.mounts", type("M", (), {"segments": staticmethod(lambda: ["api", "console-x", "shop-api"])})())

    def edit(files: list, manifest: dict) -> None:
        edit_json(files, "pages/contact.json", lambda j: {**j, "slug": "console-x"})
        f = next(x for x in files if x["path"] == "parts/footer-columns.json")
        f["content"] = bytes(f["content"]).decode("utf-8").replace("https://example.com/harborstudio/instagram", "/shop-api/orders").encode("utf-8")

    check = upload_to(a, "/themes/check", pack_theme("harbor", edit)).json()
    assert sorted((e["path"], e["code"]) for e in check["errors"]) == [("pages/contact.json", "reserved_address"), ("parts/footer-columns.json", "reserved_address")]


@needs_engine
def test_the_same_id_and_version_the_same_bytes_are_a_no_op_other_bytes_are_409_theme_version_exists_a_newer_version_replaces(env):
    h, a = env

    def up(zip_bytes: bytes) -> Any:
        return upload_to(a, "/themes/upload?replace=1", zip_bytes)

    assert upload_to(a, "/themes/upload", pack_theme("harbor")).status_code == 201
    same = up(pack_theme("harbor"))
    assert (same.status_code, same.json().get("unchanged")) == (200, True)
    other = up(pack_theme("harbor", lambda files, m: files.append({"path": "css/extra.css", "content": b"/* more */"})))
    assert (other.status_code, other.json()["code"]) == (409, "theme_version_exists")
    newer = up(pack_theme("harbor", with_version("99.0.0")))
    assert (newer.status_code, newer.json()["version"]) == (200, "99.0.0")
    # a download packs the stored files again: a theme the reader accepts, with the same id and version
    dl = a.get("/themes/harbor/download")
    assert dl.status_code == 200 and dl.content[:2] == b"PK"
    checked = upload_to(a, "/themes/check", dl.content).json()
    assert (checked["ok"], checked["manifest"]["id"], checked["manifest"]["version"]) == (True, "harbor", "99.0.0")


@needs_engine
def test_a_package_with_a_byte_order_mark_in_a_page_does_not_skip_the_reserved_check(env):
    """The package reader drops a byte order mark; the reserved check must decode the same way, or a BOM would hide a reserved slug."""
    h, a = env

    def edit(files: list, manifest: dict) -> None:
        f = next(x for x in files if x["path"] == "pages/contact.json")
        page = json.loads(bytes(f["content"]).decode("utf-8"))
        page["slug"] = "api"
        f["content"] = b"\xef\xbb\xbf" + json.dumps(page).encode("utf-8")

    check = upload_to(a, "/themes/check", pack_theme("harbor", edit)).json()
    assert check["ok"] is False
    assert "reserved_address" in [e["code"] for e in check["errors"]]


@needs_engine
def test_a_saved_theme_reads_back_through_the_service_without_a_name_on_an_open_server(env):
    """Independent of the migrations: a theme saved through the service comes back from the store as it went in."""
    h, a = env
    assert upload_to(a, "/themes/upload", pack_theme("lumen")).status_code == 201
    store = h.plugin.store
    theme = h.client.portal.call(store.get_theme, "lumen")
    files = h.client.portal.call(store.read_theme_files, "lumen")
    assert theme["id"] == "lumen" and theme["source"] == "upload" and theme["manifest"]["id"] == "lumen" and theme["size"] > 0
    assert theme["installedBy"] is None and theme["hasScripts"] is (len(theme["manifest"].get("js") or []) > 0)
    assert [f["path"] for f in files] == sorted(f["path"] for f in files)
    manifest_file = next(f for f in files if f["path"] == "theme.json")
    assert json.loads(base64.b64decode(manifest_file["content"]))["id"] == "lumen"


def test_a_file_that_is_not_a_package_installs_nothing_and_needs_no_engine_themes():
    """Needs no engine checkout: a refused upload leaves the list empty."""
    h = start_themes("memory")
    try:
        a = Api(h)
        res = upload_to(a, "/themes/upload", b"not a zip")
        assert res.status_code == 400 and res.json()["code"] == "invalid_package"
        assert a.get("/themes").json() == {"items": [], "total": 0}
    finally:
        h.dispose()


@needs_engine
def test_policy_deny_the_install_says_the_scripts_do_not_run_the_item_has_scripts_active_false_the_package_is_unchanged():
    h = start_themes("memory", configure=lambda b: b.theme_scripts("deny"))
    try:
        a = Api(h)
        data = pack_theme("harbor")
        res = upload_to(a, "/themes/upload", data)
        assert res.status_code == 201
        body = res.json()
        assert body["hasScripts"] is True and body["scriptsActive"] is False
        assert "themeScripts: deny" in body["notes"][0]
        assert a.get("/themes/harbor/download").content == data
        assert a.get("/themes/harbor").json()["scriptsActive"] is False
    finally:
        h.dispose()


@needs_engine
def test_policy_official_an_uploaded_theme_with_scripts_does_not_run_them_a_bundled_one_does():
    from .site_themes_helpers import bundle_dir, remove_dir

    folder = bundle_dir({"lumen-3.1.1.zip": pack_theme("harbor")})
    h = start_themes("memory", folder, configure=lambda b: b.theme_scripts("official"))
    try:
        a = Api(h)
        assert a.get("/themes/harbor").json()["scriptsActive"] is True  # bundled
        res = upload_to(a, "/themes/upload?replace=1", pack_theme("harbor", with_version("9.0.0")))
        assert res.json()["scriptsActive"] is False and "themeScripts: official" in res.json()["notes"][0]
    finally:
        h.dispose()
        remove_dir(folder)


@needs_engine
def test_policy_allow_the_default_the_scripts_run_and_the_install_has_no_notes(env):
    h, a = env
    res = upload_to(a, "/themes/upload", pack_theme("harbor"))
    assert res.json()["scriptsActive"] is True and "notes" not in res.json()


@needs_engine
def test_the_policy_is_read_on_every_use_a_function_changes_it_without_a_restart():
    mode = ["allow"]
    h = start_themes("memory", configure=lambda b: b.theme_scripts(lambda: mode[0]))
    try:
        a = Api(h)
        upload_to(a, "/themes/upload", pack_theme("harbor"))
        assert a.get("/themes/harbor").json()["scriptsActive"] is True
        mode[0] = "deny"
        assert a.get("/themes/harbor").json()["scriptsActive"] is False
    finally:
        h.dispose()
