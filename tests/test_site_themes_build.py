"""Themes: what a client may upload as a build (Node: ``site-themes-apply.test.ts`` "a client build may hold only the scripts the server knows", "a build that
carries a script other than a built theme script fails", the bundle with a theme; ``site-contract.test.ts``): every built theme file is checked against what the
server knows, binary files travel as base64, every page goes through ``check_built_scripts``, and the bundle carries the theme with its binary files as base64.
This server never renders: the build is made by the fake engine of ``site_themes_helpers.themed_build`` (the theme's files under the names the engine gives them)."""

from __future__ import annotations

import base64
import hashlib
from typing import Any, Iterator

import pytest

from qodalis_server_site.documents import load_catalog

from .site_helpers import STORES, Api, Harness, fake_build_site
from .site_themes_helpers import (ENGINE_REPO, HAS_ENGINE_THEMES, folder_files, SKIP_WITHOUT_ENGINE, digest, pack_theme, start_themes, themed_build, upload_build, upload_to)

pytestmark = pytest.mark.skipif(not HAS_ENGINE_THEMES, reason=SKIP_WITHOUT_ENGINE)


def install(a: Api, theme_id: str = "harbor", edit: Any = None) -> Any:
    return upload_to(a, "/themes/upload", pack_theme(theme_id, edit), f"{theme_id}.zip")


@pytest.fixture(params=STORES)
def env(request: Any) -> Iterator[tuple[Harness, Api, dict]]:
    h = start_themes(request.param)
    a = Api(h)
    assert install(a).status_code == 201
    site = a.site(pathPrefix="/demo")
    assert a.post(f"/sites/{site['id']}/theme", {"themeId": "harbor", "chrome": "keep"}).status_code == 200
    try:
        yield h, a, site
    finally:
        h.dispose()


def made_of(a: Api, site: dict) -> tuple[dict, dict]:
    made = a.post(f"/sites/{site['id']}/bundle", {"publish": [site["homePageId"]], "unpublish": []}).json()
    return made, themed_build(made["bundle"])


def send(a: Api, site: dict, made: dict, built: dict, files: Any = None, **extra: Any) -> Any:
    return upload_build(a, site["id"], made, {**built, "files": built["files"] if files is None else files}, [site["homePageId"]], **extra)


def is_script(f: dict) -> bool:
    return f["path"].endswith(".js")


def test_the_theme_files_a_build_holds_are_the_ones_the_server_knows_and_the_version_remembers_its_theme(env):
    _h, a, site = env
    made, built = made_of(a, site)
    assert any(is_script(f) for f in built["files"]) and any(f.get("encoding") == "base64" for f in built["files"])
    res = send(a, site, made, built)
    assert res.status_code == 201, res.text
    assert res.json()["themeId"] == "harbor" and isinstance(res.json()["themeVersion"], str)
    assert a.get(f"/sites/{site['id']}/versions").json()["items"][0]["themeId"] == "harbor"
    stored = {f["path"]: f for f in _h.client.portal.call(lambda: _h.plugin.service.store.list_version_files(res.json()["id"]))}
    font = next(f for f in stored.values() if f["path"].endswith(".woff2"))
    assert font["encoding"] == "base64" and font["contentType"] == "font/woff2"
    script = next(f for f in stored.values() if is_script(f))
    assert script["contentType"] == "text/javascript; charset=utf-8" and "encoding" not in script


def test_a_script_that_is_not_the_themes_own_byte_for_byte_is_400_script_unknown(env):
    _h, a, site = env
    made, built = made_of(a, site)
    # the same address with another body
    swapped = send(a, site, made, built, [({**f, "content": "alert(1)"} if is_script(f) else f) for f in built["files"]])
    assert (swapped.status_code, swapped.json()["code"], swapped.json()["path"]) == (400, "script_unknown", next(f["path"] for f in built["files"] if is_script(f)))
    # another body under its own hash is just as unknown
    body = "alert(1)"
    own = send(a, site, made, built, [*built["files"], {"path": f"/assets/theme.{digest(body.encode())}.js", "contentType": "text/javascript", "content": body}])
    assert (own.status_code, own.json()["code"]) == (400, "script_unknown")
    # a pack's file or one with a hash of the wrong length is not a script of the site either
    for path in ["/assets/pack.shop.0123456789abcdef0123.js", "/assets/theme.0123456789abcdef0123.js"]:
        res = send(a, site, made, built, [*built["files"], {"path": path, "contentType": "text/javascript", "content": "x"}])
        assert (path, res.status_code, res.json()["code"]) == (path, 400, "script_unknown")
    # a script on a site without a theme
    plain = a.site(name="Plain", pathPrefix="/plain")
    plain_made = a.post(f"/sites/{plain['id']}/bundle", {"publish": [plain["homePageId"]]}).json()
    plain_built = fake_build_site(plain_made["bundle"])
    loose = send(a, plain, plain_made, plain_built, [*plain_built["files"], {"path": "/assets/theme.0123456789abcdef0123.js", "contentType": "text/javascript", "content": "x"}])
    assert (loose.status_code, loose.json()["code"]) == (400, "script_unknown")
    # the true one is fine
    assert send(a, site, made, built).status_code == 201


def test_under_themescripts_deny_the_bundle_has_no_script_and_the_themes_own_file_is_unknown_too():
    h = start_themes("memory", configure=lambda b: b.theme_scripts("deny"))
    try:
        a = Api(h)
        assert install(a).status_code == 201
        site = a.site(pathPrefix="/demo")
        a.post(f"/sites/{site['id']}/theme", {"themeId": "harbor", "chrome": "keep"})
        made, _ = made_of(a, site)
        assert made["bundle"]["theme"]["js"] == []
        built = themed_build(made["bundle"])
        assert not any(is_script(f) for f in built["files"])
        assert send(a, site, made, built).status_code == 201
        # what the theme's script would be under allow: no longer known
        body = next(f for f in folder_files(ENGINE_REPO / "themes" / "harbor") if f["path"].startswith("js/"))["content"].decode("utf-8")
        res = send(a, site, made, built, [*built["files"], {"path": f"/assets/theme.{digest(body.encode())}.js", "contentType": "text/javascript", "content": body}])
        assert (res.status_code, res.json()["code"]) == (400, "script_unknown")
    finally:
        h.dispose()


def test_under_themescripts_official_an_uploaded_themes_script_is_unknown():
    h = start_themes("memory", configure=lambda b: b.theme_scripts("official"))
    try:
        a = Api(h)
        assert install(a).status_code == 201  # an upload: source upload
        site = a.site(pathPrefix="/demo")
        a.post(f"/sites/{site['id']}/theme", {"themeId": "harbor", "chrome": "keep"})
        made, built = made_of(a, site)
        assert made["bundle"]["theme"]["js"] == [] and not any(is_script(f) for f in built["files"])
        assert send(a, site, made, built).status_code == 201
    finally:
        h.dispose()


def test_a_picture_font_or_stylesheet_whose_name_is_not_the_hash_of_its_bytes_is_400_invalid_build(env):
    _h, a, site = env
    made, built = made_of(a, site)
    for ext in ("woff2", "svg", "css"):
        target = next((f for f in built["files"] if f["path"].endswith("." + ext) and f["path"].startswith("/assets/theme.")), None)
        assert target is not None, ext
        renamed = [({**f, "path": f["path"].replace(digest_of(f), "0" * 20)} if f is target else f) for f in built["files"]]
        res = send(a, site, made, built, renamed)
        assert (ext, res.status_code, res.json()["code"]) == (ext, 400, "invalid_build")
    # the bytes of a file changed under its name
    changed = [({**f, "content": f["content"] + "\n"} if f["path"].endswith(".svg") and f["path"].startswith("/assets/theme.") else f) for f in built["files"]]
    assert send(a, site, made, built, changed).json()["code"] == "invalid_build"
    # a stylesheet of the site's own keeps the plain rule: a name with any hash
    assert send(a, site, made, built).status_code == 201


def digest_of(f: dict) -> str:
    return f["path"].split(".")[-2]


def test_binary_files_are_sent_as_base64_and_only_those(env):
    _h, a, site = env
    made, built = made_of(a, site)
    font = next(f for f in built["files"] if f["path"].endswith(".woff2"))
    raw = base64.b64decode(font["content"])

    def with_font(**change: Any) -> list:
        replaced = {k: v for k, v in {**font, **change}.items() if v is not None}
        return [(replaced if f is font else f) for f in built["files"]]

    # a binary file sent as text
    as_text = send(a, site, made, built, with_font(encoding=None))
    assert (as_text.status_code, as_text.json()["code"]) == (400, "invalid_build")
    # base64 on a text file, an unknown encoding, text that is not base64
    css = next(f for f in built["files"] if f["path"].endswith(".css") and f["path"].startswith("/assets/theme."))
    for label, files in [
        ("base64 on a stylesheet", [({**f, "encoding": "base64"} if f is css else f) for f in built["files"]]),
        ("gzip", with_font(encoding="gzip")),
        ("not base64", [({**f, "content": "not base64!"} if f is font else f) for f in built["files"]]),
    ]:
        res = send(a, site, made, built, files)
        assert (label, res.status_code, res.json()["code"]) == (label, 400, "invalid_build")
    # the same bytes as the engine sent them
    assert raw[:4] == b"wOF2" and send(a, site, made, built).status_code == 201


def test_a_binary_file_counts_by_its_decoded_size_in_the_20_mb_limit():
    h = start_themes("memory")
    try:
        a = Api(h)
        site = a.site(pathPrefix="/demo")
        made = a.post(f"/sites/{site['id']}/bundle", {"publish": [site["homePageId"]], "unpublish": []}).json()
        built = fake_build_site(made["bundle"])

        def big(mib: float, seed: int) -> dict:
            raw = (bytes([seed]) * int(mib * 1024 * 1024))
            return {"path": f"/assets/theme.{digest(raw)}.woff2", "contentType": "font/woff2", "content": base64.b64encode(raw).decode("ascii"), "encoding": "base64"}

        # 15.1 MiB of bytes is 20.1 MiB of base64 text: over the limit as text, under it as bytes
        one = big(15.1, 1)
        assert len(one["content"]) > 20 * 1024 * 1024
        assert send(a, site, made, built, [*built["files"], one]).status_code == 201
        # 5 MiB of text and 15.1 MiB of bytes together are over 20 MiB (the request itself stays under the 26 MB of an upload)
        text = {"path": "/assets/big.css", "contentType": "text/css", "content": "a" * (5 * 1024 * 1024)}
        res = send(a, site, made, built, [*built["files"], text, one])
        assert (res.status_code, res.json()["code"], res.json()["error"]) == (400, "invalid_build", "a build is at most 20 MB")
    finally:
        h.dispose()


def test_every_page_goes_through_check_built_scripts_a_finding_is_400_invalid_build_with_finding_and_path(env):
    _h, a, site = env
    made, built = made_of(a, site)
    base = made["bundle"]["site"]["basePath"]

    def tamper(edit: Any) -> list:
        return [({**f, "content": edit(f["content"])} if f["path"] == "/" else f) for f in built["files"]]

    cases = [
        ("an address that is not a built file", lambda h: h.replace(f'{base}/assets/theme.', f'{base}/assets/theme.0000', 1)),
        ("an inline script", lambda h: h.replace("</head>", "<script>alert(1)</script></head>")),
        ("an event attribute", lambda h: h.replace("<body", '<body onload="x()"')),
        ("a script from another host", lambda h: h.replace("</body>", '<script src="https://evil.example/x.js" defer></script></body>')),
    ]
    for label, edit in cases:
        res = send(a, site, made, built, tamper(edit))
        body = res.json()
        assert (label, res.status_code) == (label, 400), body
        assert (label, res.status_code, body["code"], body.get("path"), isinstance(body.get("finding"), str)) == (label, 400, "invalid_build", "/", True), body
    # the plugin's own patterns still apply to a page with theme scripts
    res = send(a, site, made, built, tamper(lambda h: h.replace("<body>", '<body><a href="javascript:alert(1)">x</a>')))
    assert (res.status_code, res.json()["code"]) == (400, "invalid_build")
    # a page that has theme scripts does not trip over the plugin's own "no <script" pattern
    assert send(a, site, made, built).status_code == 201


def test_the_engines_own_script_files_are_known_byte_for_byte_too(env):
    _h, a, site = env
    forms = load_catalog()["engineScripts"]["forms"]
    plain = a.site(name="Plain", pathPrefix="/plain")
    made = a.post(f"/sites/{plain['id']}/bundle", {"publish": [plain["homePageId"]]}).json()
    built = fake_build_site(made["bundle"])
    tag = f'<script src="/plain{forms["address"]}" defer></script>'
    files = [({**f, "content": f["content"].replace("</body>", tag + "</body>")} if f["path"] == "/" else f) for f in built["files"]]
    good = [*files, {"path": forms["address"], "contentType": "text/javascript", "content": forms["body"]}]
    assert send(a, plain, made, built, good).status_code == 201
    bad = [*files, {"path": forms["address"], "contentType": "text/javascript", "content": forms["body"] + " "}]
    res = send(a, plain, made, built, bad)
    assert (res.status_code, res.json()["code"]) == (400, "script_unknown")
    # the tag without its file is still a tag the engine plans (the plan always has the forms file)
    assert hashlib.sha256(forms["body"].encode()).hexdigest()[:20] in forms["address"]


def test_scripthosts_are_accepted_only_when_the_sites_own_scripts_name_them(env):
    _h, a, site = env
    made, built = made_of(a, site)
    for value in (["cdn.example.com"], [""], "cdn.example.com", [1]):
        res = send(a, site, made, built, scriptHosts=value)
        assert (repr(value), res.status_code, res.json()["code"], res.json()["field"]) == (repr(value), 400, "invalid_build", "scriptHosts")
    assert send(a, site, made, built, scriptHosts=[]).status_code == 201
    assert send(a, site, made, built, scriptHosts=None).status_code == 201


def test_the_bundle_carries_the_theme_binary_files_as_base64_and_the_stamp_is_of_that_form(env):
    _h, a, site = env
    res = a.post(f"/sites/{site['id']}/bundle", {"publish": [site["homePageId"]], "unpublish": []})
    assert res.status_code == 200
    bundle = res.json()["bundle"]
    theme = bundle["theme"]
    assert theme["id"] == "harbor" and theme["js"] and all(isinstance(j["content"], str) for j in theme["js"])
    binary = [f for f in theme["files"] if f.get("encoding") == "base64"]
    assert binary and all(sorted(f) == ["content", "encoding", "path"] for f in binary)
    assert any(base64.b64decode(f["content"])[:4] == b"wOF2" for f in binary)
    # text files (an SVG too) stay text
    assert any(f["path"].endswith(".svg") and "encoding" not in f and isinstance(f["content"], str) for f in theme["files"])
    # the draft bundle has the theme too, and the stamp stays the same for the same state
    assert a.post(f"/sites/{site['id']}/bundle", {"draft": True}).json()["bundle"]["theme"]["id"] == "harbor"
    assert a.post(f"/sites/{site['id']}/bundle", {"publish": [site["homePageId"]], "unpublish": []}).json()["stamp"] == res.json()["stamp"]
    # the catalogue the build uses has the theme's own blocks
    assert "stamp" not in a.post(f"/sites/{site['id']}/bundle", {"draft": True}).json()


def test_a_site_on_the_built_in_look_has_no_theme_in_its_bundle(env):
    _h, a, _site = env
    plain = a.site(name="Plain", pathPrefix="/plain")
    assert "theme" not in a.post(f"/sites/{plain['id']}/bundle", {"publish": [plain["homePageId"]]}).json()["bundle"]
    made = a.post(f"/sites/{plain['id']}/bundle", {"publish": [plain["homePageId"]]}).json()
    res = send(a, plain, made, fake_build_site(made["bundle"]))
    assert res.status_code == 201 and "themeId" not in res.json()


def test_a_theme_with_its_own_blocks_builds_pages_that_use_them(env):
    _h, a, site = env
    page = a.page(site["id"], title="Hours", slug="hours", document={"version": 1, "blocks": [{"id": "b1", "type": "harbor:hours", "settings": {}}]})
    res = a.post(f"/sites/{site['id']}/bundle", {"publish": [site["homePageId"], page["id"]]})
    assert res.status_code == 200, res.text


def test_the_version_keeps_the_theme_it_was_built_with_when_the_site_changes_theme_later(env):
    _h, a, site = env
    made, built = made_of(a, site)
    version = send(a, site, made, built).json()
    assert a.post(f"/sites/{site['id']}/theme", {"themeId": "base", "chrome": "keep"}).status_code == 200
    again = a.get(f"/versions/{version['id']}").json()
    assert (again["themeId"], isinstance(again["themeVersion"], str)) == ("harbor", True)
