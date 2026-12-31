"""Themes: what a published site sends of its theme (Node: ``site-themes-serving.test.ts`` and the policy tests of ``site-themes-apply.test.ts``).  Built files are
``/assets/theme.<hash>.<ext>``; each is sandboxed, never sniffed, cached for good and read without credentials, and nothing else of a package is served.  The policy
of an HTML response is decided when it is served, from the scripts the page links, for every kind of page (a file, the 404 page, a page filled with rows)."""

from __future__ import annotations

import base64
import re
from typing import Any, Iterator

import pytest

from qodalis_server_site.documents import load_catalog
from qodalis_server_site.service_publish import expected_content_type, stored_content_type
from qodalis_server_site.serve import request_origin

from .site_helpers import PUBLIC, STORES, Api, Harness, fake_build_site, start_site
from .site_themes_helpers import (HAS_ENGINE_THEMES, SANDBOX, SKIP_WITHOUT_ENGINE, pack_theme, publish_themed, start_themes, themed_build, upload_build, upload_to,
                                  with_version)
from .test_site_serve_dynamic import ITEM, LIST, Services, Source

SCRIPT_SRC = re.compile(r"script-src (http://testserver/demo/assets/theme\.[0-9a-f]{20}\.js);")


def test_the_content_types_of_built_theme_and_pack_files_are_the_ones_their_extension_says_text_files_get_a_charset_binary_and_svg_files_do_not():
    assert expected_content_type("/assets/theme.0123456789abcdef0123.js") == "text/javascript"
    assert expected_content_type("/assets/pack.shop.0123456789abcdef0123.svg") == "image/svg+xml"
    assert expected_content_type("/assets/theme.0123456789abcdef0123.woff2") == "font/woff2"
    assert stored_content_type("/assets/theme.0123456789abcdef0123.js", "text/javascript") == "text/javascript; charset=utf-8"
    assert stored_content_type("/assets/theme.0123456789abcdef0123.png", "image/png") == "image/png"
    assert stored_content_type("/assets/theme.0123456789abcdef0123.svg", "image/svg+xml") == "image/svg+xml"
    # anything that is not a built theme or pack file stays unknown
    for path in ["/assets/x.js", "/assets/theme.js", "/assets/theme.xyz.js", "/assets/pack.Shop.0123456789abcdef0123.js", "/assets/theme.0123456789abcdef0123.exe",
                 "/js/app.js", "/assets/theme.0123456789abcdef01234.js", "/assets/theme.0123456789abcdef012.js", "/assets/theme.0123456789ABCDEF0123.js",
                 "/assets/theme.0123456789abcdef0123.js\n"]:
        assert (path, expected_content_type(path)) == (path, None)


def test_request_origin_is_the_host_header_as_sent_and_never_a_value_that_could_write_into_the_policy():
    assert request_origin({"scheme": "https"}, {"host": "example.com"}) == "https://example.com"
    assert request_origin({"scheme": "http"}, {"host": "127.0.0.1:8047"}) == "http://127.0.0.1:8047"
    assert request_origin({"scheme": "http"}, {"host": "[::1]:8047"}) == "http://[::1]:8047"
    for host in ["evil.example; script-src *", "a b", "a.example/x", "", "a.example,b.example", "e\u00e9.example", "a.example\n"]:
        assert (host, request_origin({"scheme": "http"}, {"host": host})) == (host, None)


def test_request_origin_takes_the_host_only_when_it_is_one_of_the_sites_hosts_else_the_sites_own_address():
    http = {"scheme": "http"}
    site = {"hosts": ["www.example.com"], "baseUrl": ""}
    assert request_origin({"scheme": "https"}, {"host": "www.example.com"}, site) == "https://www.example.com"
    assert request_origin({"scheme": "https"}, {"host": "WWW.Example.com:8443"}, site) == "https://WWW.Example.com:8443"
    # another host, or a proxy-rewritten one, gives the site's own address
    assert request_origin({"scheme": "https"}, {"host": "other.example"}, site) == "https://www.example.com"
    assert request_origin({"scheme": "http"}, {"host": "app:8000"}, site) == "http://www.example.com"
    assert request_origin(http, {"host": "evil; script-src *"}, site) == "http://www.example.com"
    # the base address wins over the first host
    both = {"hosts": ["www.example.com"], "baseUrl": "https://shop.example.org:8443/x"}
    assert request_origin(http, {"host": "other.example"}, both) == "https://shop.example.org:8443"
    assert request_origin(http, {"host": "www.example.com"}, both) == "http://www.example.com"
    # no hosts: the base address when there is one, the Host when there is neither
    base_only = {"hosts": [], "baseUrl": "https://shop.example.org/"}
    assert request_origin(http, {"host": "other.example"}, base_only) == "https://shop.example.org"
    neither = {"hosts": [], "baseUrl": ""}
    assert request_origin(http, {"host": "app:8000"}, neither) == "http://app:8000"
    assert request_origin(http, {"host": "a b"}, neither) is None
    # nothing to name: the plain policy
    assert request_origin(http, {"host": "other.example"}, {"hosts": ["www.example.com"], "baseUrl": "ftp://x"}) == "http://www.example.com"
    assert request_origin(http, {"host": "a b"}, base_only) == "https://shop.example.org"


def test_the_page_policy_reads_linked_scripts_with_the_verifiers_tokenizer_text_that_looks_like_a_script_tag_names_no_host():
    from qodalis_server_site.service_themes import linked_scripts

    x = '<script src="https://x.example/a.js">'
    assert linked_scripts('<script src="/assets/theme.0123456789abcdef0123.js" defer></script><SCRIPT SRC="https://real.example/a.js"></SCRIPT>') == [
        "/assets/theme.0123456789abcdef0123.js", "https://real.example/a.js"]
    assert linked_scripts('<script src="https://a.example/?a=1&amp;b=2"></script>') == ["https://a.example/?a=1&b=2"]
    # an attribute value, a comment, the text of a script or a style hold no tag
    assert linked_scripts("<img alt='" + x + "'><p>x</p>") == []
    assert linked_scripts("<!-- " + x + " --><p>x</p>") == []
    assert linked_scripts("<script>var a = '" + x + "';</script><style>/* " + x + " */</style><textarea>" + x + "</textarea>") == []
    # a tag the tokenizer refuses ends the scan
    assert linked_scripts('<img alt=\'<script src="https://y.example/a.js">\'>' + '<script src="https://z.example/a.js"></script>') == []
    # `data-src` is not `src`; only the engine's consent form of a tag (type text/plain and data-qs-consent) is read by it
    assert linked_scripts('<script data-src="https://x.example/a.js"></script>') == []
    assert linked_scripts('<script type="text/plain" data-src="https://x.example/a.js"></script>') == []
    assert linked_scripts('<script type="text/plain" data-qs-consent="analytics" data-src="https://c.example/a.js"></script>') == ["https://c.example/a.js"]
    assert linked_scripts('<script data-src="https://x.example/a.js" src="https://s.example/a.js"></script>') == ["https://s.example/a.js"]


pytestmark = pytest.mark.skipif(not HAS_ENGINE_THEMES, reason=SKIP_WITHOUT_ENGINE)


@pytest.fixture(params=STORES)
def env(request: Any) -> Iterator[tuple[Harness, Api, dict, dict]]:
    h = start_themes(request.param)
    a = Api(h)
    assert upload_to(a, "/themes/upload", pack_theme("harbor"), "harbor.zip").status_code == 201
    site = a.site(pathPrefix="/demo")
    assert a.post(f"/sites/{site['id']}/theme", {"themeId": "harbor", "chrome": "keep"}).status_code == 200
    version = publish_themed(a, site["id"], [site["homePageId"]])
    assert version.status_code == 201, version.text
    try:
        yield h, a, site, version.json()
    finally:
        h.dispose()


def csp(a: Api, path: str = "/demo", **kw: Any) -> str:
    return a.client.get(path, **kw).headers["content-security-policy"]


def test_every_built_file_of_the_theme_is_sandboxed_never_sniffed_and_immutable_a_request_with_the_etag_is_304_the_rest_of_the_package_is_404(env):
    h, a, site, version = env
    files = h.client.portal.call(lambda: h.plugin.service.store.list_version_files(version["id"]))
    assets = [f for f in files if f["path"].startswith("/assets/theme.")]
    assert {f["path"].rsplit(".", 1)[-1] for f in assets} >= {"js", "woff2"}
    for f in assets:
        res = a.client.get(f"/demo{f['path']}")
        assert (f["path"], res.status_code) == (f["path"], 200)
        assert res.headers["content-security-policy"] == SANDBOX
        assert res.headers["x-content-type-options"] == "nosniff"
        assert res.headers["cache-control"] == "public, max-age=31536000, immutable"
        assert res.headers["content-type"] == f["contentType"]
        assert res.headers["access-control-allow-origin"] == "*"
        # decoded when served: the bytes, not the base64 text
        if f.get("encoding") == "base64":
            assert "charset" not in res.headers["content-type"]
            assert res.content == base64.b64decode(f["content"])
        else:
            assert res.content == f["content"].encode("utf-8")
        again = a.client.get(f"/demo{f['path']}", headers={"If-None-Match": res.headers["etag"]})
        assert again.status_code == 304
        head = a.client.head(f"/demo{f['path']}")
        assert head.status_code == 200 and head.content == b"" and head.headers["content-security-policy"] == SANDBOX
    svg = next((f for f in assets if f["path"].endswith(".svg")), None)
    if svg:
        assert a.client.get(f"/demo{svg['path']}").headers["content-type"] == "image/svg+xml"
    # nothing else of the package is a file of the site
    for path in ["/demo/theme.json", "/demo/screenshots/cover.png", "/demo/blocks/hours.html", "/demo/js/harbor.js", "/demo/fonts/fraunces.woff2",
                 "/demo/assets/hero-quay.svg", "/demo/assets/theme.0123456789abcdef0123.svg"]:
        res = a.client.get(path)
        assert (path, res.status_code) == (path, 404)


def test_the_policy_of_a_page_is_computed_when_it_is_served_exact_script_addresses_a_sandbox_without_allow_same_origin_deny_takes_effect_at_once(env):
    h, a, site, _version = env
    page = a.client.get("/demo")
    script = re.search(r'<script src="([^"]+)"', page.text).group(1)
    with_scripts = page.headers["content-security-policy"]
    assert SCRIPT_SRC.search(with_scripts)
    assert f"script-src http://testserver{script};" in with_scripts
    assert "sandbox allow-scripts allow-forms" in with_scripts
    assert "allow-same-origin" not in with_scripts
    assert re.search(r"connect-src http://testserver/api/qd/site/public/", with_scripts)
    assert a.client.get(script).headers["access-control-allow-origin"] == "*"
    # HEAD and a 304 carry the same policy
    assert a.client.head("/demo").headers["content-security-policy"] == with_scripts
    assert a.client.get("/demo", headers={"If-None-Match": page.headers["etag"]}).headers["content-security-policy"] == with_scripts
    # switched to deny: the same published version is served with the plain policy, no republish
    h.plugin.service.options.theme_scripts = "deny"
    plain = csp(a)
    assert "script-src" not in plain and "sandbox" not in plain and "default-src 'none'" in plain
    h.plugin.service.options.theme_scripts = "allow"
    assert "sandbox allow-scripts" in csp(a)
    # official stops an upload's script, a bundled or Plugin store one would run (this one was uploaded)
    h.plugin.service.options.theme_scripts = "official"
    assert "script-src" not in csp(a)
    h.plugin.service.options.theme_scripts = "allow"
    # a site without theme scripts keeps today's headers
    bare = a.site(name="Bare", pathPrefix="/bare")
    assert publish_themed(a, bare["id"], [bare["homePageId"]]).status_code == 201
    assert "script-src" not in csp(a, "/bare")


def test_the_404_page_and_the_pages_filled_with_rows_get_the_same_policy_as_any_page(env):
    h, a, site, _version = env
    home = csp(a)
    assert "sandbox allow-scripts" in home
    missing = a.client.get("/demo/nothing-here")
    assert missing.status_code == 404 and missing.headers["content-security-policy"] == home
    assert a.client.head("/demo/nothing-here").headers["content-security-policy"] == home
    h.plugin.service.options.theme_scripts = "deny"
    assert "script-src" not in a.client.get("/demo/nothing-here").headers["content-security-policy"]


def test_a_page_the_theme_did_not_build_a_script_for_keeps_the_plain_policy(env):
    _h, a, site, _version = env
    page = a.page(site["id"], title="About", slug="about")
    res = a.post(f"/sites/{site['id']}/bundle", {"publish": [site["homePageId"], page["id"]]}).json()
    built = themed_build(res["bundle"])
    files = [({**f, "content": re.sub(r"<script[^>]*></script>", "", f["content"])} if f["path"] == "/about" else f) for f in built["files"]]
    assert upload_build(a, site["id"], res, {**built, "files": files}, [site["homePageId"], page["id"]]).status_code == 201
    assert "script-src" not in csp(a, "/demo/about") and "sandbox allow-scripts" in csp(a)


def test_a_version_runs_the_theme_scripts_it_was_built_with_sandboxed_whatever_is_installed_now_and_none_it_does_not_know(env):
    h, a, _site, version = env
    assert "sandbox allow-scripts" in csp(a)

    def edit(files: list, manifest: dict) -> None:
        with_version("9.9.9")(files, manifest)
        f = next(x for x in files if x["path"].startswith("js/"))
        f["content"] = bytes(f["content"]) + b"\n// changed\n"

    assert upload_to(a, "/themes/upload?replace=1", pack_theme("harbor", edit), "harbor.zip").status_code in (200, 201)
    # the version records the hashes of the scripts it was built with (an uploaded theme: sandboxed): its page still runs its own script, in the sandbox, whatever
    # the installed theme has now
    assert "sandbox allow-scripts" in csp(a)
    # a script the version does not know (no hash recorded for it) is left out
    stored = h.client.portal.call(h.plugin.service.store.get_version, version["id"])
    assert stored["themeSource"] == "upload" and stored["themeTrusted"] is False and len(stored["themeScripts"]) == 1
    # (the policy reads what the version recorded, kept in memory after the first read)
    h.plugin.service.__dict__["_version_builds"] = {version["id"]: {"themeId": "harbor", "trusted": False, "scripts": [], "hosts": []}}
    assert "script-src" not in csp(a)


def test_a_page_that_links_only_the_engines_own_scripts_has_exact_script_addresses_and_no_sandbox():
    h = start_site("memory")
    try:
        a = Api(h)
        site = a.site(pathPrefix="/plain")
        forms = load_catalog()["engineScripts"]["forms"]
        made = a.post(f"/sites/{site['id']}/bundle", {"publish": [site["homePageId"]]}).json()
        built = fake_build_site(made["bundle"])
        tag = f'<script src="/plain{forms["address"]}" defer></script>'
        files = [({**f, "content": f["content"].replace("</body>", tag + "</body>")} if f["path"] == "/" else f) for f in built["files"]]
        files.append({"path": forms["address"], "contentType": "text/javascript", "content": forms["body"]})
        assert upload_build(a, site["id"], made, {**built, "files": files}, [site["homePageId"]]).status_code == 201
        policy = csp(a, "/plain")
        assert f"script-src http://testserver/plain{forms['address']};" in policy
        assert "sandbox" not in policy and "connect-src http://testserver/api/qd/site/public/" in policy
        # the script itself is a theme-or-pack-style file: sandboxed and readable from anywhere
        file = a.client.get(f"/plain{forms['address']}")
        assert (file.status_code, file.headers["content-security-policy"], file.headers["access-control-allow-origin"]) == (200, SANDBOX, "*")
        assert file.text == forms["body"]
    finally:
        h.dispose()


def test_the_site_says_whether_its_themes_scripts_run_and_why_not(env):
    h, a, site, _version = env
    assert a.get(f"/sites/{site['id']}").json()["themeScripts"] == {"runs": True, "reason": None}
    h.plugin.service.options.theme_scripts = "deny"
    assert a.get(f"/sites/{site['id']}").json()["themeScripts"] == {"runs": False, "reason": "policy"}
    h.plugin.service.options.theme_scripts = "allow"
    plain = a.site(name="Plain", pathPrefix="/plain")
    assert a.get(f"/sites/{plain['id']}").json()["themeScripts"] == {"runs": False, "reason": "none"}


def test_anonymous_public_routes_carry_access_control_allow_origin_star_errors_too(env):
    _h, a, site, _version = env
    for method, path in [("get", f"{PUBLIC}/media/none/x.png"), ("get", f"{PUBLIC}/nothing"), ("post", f"{PUBLIC}/forms/none"), ("head", f"{PUBLIC}/media/none/x.png")]:
        res = getattr(a.client, method)(path)
        assert (path, res.status_code >= 400, res.headers.get("access-control-allow-origin")) == (path, True, "*")


# ---------------------------------------------------------------------------------------------------------------- pages filled with rows


@pytest.fixture
def dynamic() -> Iterator[tuple[Harness, Api, Source]]:
    source = Source()
    h = start_themes("memory", server={"allowed_hosts": ["testserver"]}, configure=lambda b: b.use_services(Services(source)).data_cache_seconds(0))
    a = Api(h)
    assert upload_to(a, "/themes/upload", pack_theme("harbor"), "harbor.zip").status_code == 201
    site = a.site()
    assert a.post(f"/sites/{site['id']}/theme", {"themeId": "harbor", "chrome": "keep"}).status_code == 200
    assert a.put(f"/sites/{site['id']}", {"dataCollections": ["content/articles"]}).status_code == 200
    blog = a.page(site["id"], title="Blog", slug="blog")
    post = a.page(site["id"], title="Post", slug="post", parentId=blog["id"], kind="item", itemCollection="content/articles")
    ids = [site["homePageId"], blog["id"], post["id"]]
    made = a.post(f"/sites/{site['id']}/bundle", {"publish": ids}).json()
    built = themed_build(made["bundle"])
    tags = "".join(f'<script src="/demo{f["path"]}" defer></script>' for f in built["files"] if f["path"].endswith(".js"))
    files = []
    for f in built["files"]:
        if f["path"] == "/blog":
            f = {**f, "content": LIST + tags}
        elif f["path"] == "/blog/post":
            f = {**f, "path": "/blog/[key]", "content": ITEM + tags}
        files.append(f)
    routes = [({**r, "path": "/blog/[key]"} if r["path"] == "/blog/post" else r) for r in built["routes"]]
    res = a.post(f"/sites/{site['id']}/versions", {"stamp": made["stamp"], "publish": ids, "files": files, "routes": routes})
    assert res.status_code == 201, res.text
    try:
        yield h, a, source
    finally:
        h.dispose()


def test_a_list_page_an_item_page_and_their_404_and_503_get_the_policy_too(dynamic):
    h, a, source = dynamic
    plain = h.client.get("/demo").headers["content-security-policy"]
    assert "sandbox allow-scripts" in plain and "http://testserver/demo/assets/theme." in plain
    listing = h.client.get("/demo/blog")
    assert listing.status_code == 200 and "<li>Alpha</li>" in listing.text
    assert re.search(r"script-src http://testserver/demo/assets/theme\.[0-9a-f]{20}\.js;", listing.headers["content-security-policy"])
    assert "sandbox allow-scripts" in listing.headers["content-security-policy"]
    item = h.client.get("/demo/blog/a")
    assert item.status_code == 200 and "sandbox allow-scripts" in item.headers["content-security-policy"]
    # no row: the 404 page of the site; a source that is down: 503 with the same design; both with the page policy of the version's 404 page (it links the scripts)
    missing = h.client.get("/demo/blog/zzz")
    assert missing.status_code == 404 and "sandbox allow-scripts" in missing.headers["content-security-policy"]
    source.down = True
    down = h.client.get("/demo/blog/a")
    assert down.status_code == 503 and "sandbox allow-scripts" in down.headers["content-security-policy"]
    h.plugin.service.options.theme_scripts = "deny"
    for path in ["/demo/blog", "/demo/blog/a", "/demo/blog/zzz"]:
        assert "script-src" not in h.client.get(path).headers["content-security-policy"]
