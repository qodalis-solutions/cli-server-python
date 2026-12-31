"""Only a page (``text/html`` by its path) is ever filled and sent with the page policy: every other file of a version is sandboxed with nothing loadable and
never sniffed, an upload refuses a region marker or an XML document (but the engine's ``sitemap.xml``) in a file that is not a page, and the page policy takes outside
script hosts only from the version's recorded ``scriptHosts``.  Files under ``/assets/`` are ``immutable`` only where the hash in their name was checked at upload."""

from __future__ import annotations


import pytest

from tests.site_helpers import Api, STORES, fake_build_site, start_site

NON_HTML_CSP = "sandbox; default-src 'none'"
XHTML = ('<html xmlns="http://www.w3.org/1999/xhtml"><!--qs:x--><body><script src="https://evil.example/x.js"></script></body></html>')


def call(h, fn, *args, **kwargs):
    return h.client.portal.call(lambda: fn(*args, **kwargs))


@pytest.fixture(params=STORES)
def started(request):
    h = start_site(request.param)
    try:
        a = Api(h)
        yield a, h, a.site()
    finally:
        h.dispose()


def upload(a, h, site, extra=None, edit=None, **body):
    made = a.post(f"/sites/{site['id']}/bundle", {"publish": [site["homePageId"]], "unpublish": []}).json()
    built = fake_build_site(made["bundle"])
    files = [*built["files"], *(extra or [])]
    if edit:
        files = edit(files)
    return a.post(f"/sites/{site['id']}/versions", {"stamp": made["stamp"], "publish": [site["homePageId"]], "unpublish": [], "files": files, "routes": built["routes"], **body})


def upload_unchecked(a, h, site, extra=None, edit=None, **body):
    """What an older version of this server could have stored: the build check does not run."""
    service = h.plugin.service
    original = service._check_build
    service._check_build = lambda files, routes, bundle: None
    try:
        return upload(a, h, site, extra, edit, **body)
    finally:
        service._check_build = original


def test_h1_an_uploaded_feed_xml_with_an_xhtml_root_a_region_marker_and_an_https_script_is_refused(started):
    a, h, site = started
    feed = {"path": "/feed.xml", "contentType": "application/xml", "content": XHTML}
    res = upload(a, h, site, [feed])
    assert res.status_code == 400 and res.json()["code"] == "invalid_build"


@pytest.mark.parametrize("file", [
    {"path": "/feed.xml", "contentType": "application/xml", "content": "<rss/>"},
    {"path": "/doc.xhtml", "contentType": "application/xml", "content": "<html/>"},
    {"path": "/doc.htm", "contentType": "text/html", "content": "<html/>"},
    {"path": "/doc.svg", "contentType": "application/xml", "content": "<svg/>"},
    {"path": "/notes.txt", "contentType": "text/plain", "content": "a <!--qs:x--> b"},
    {"path": "/assets/a.css", "contentType": "text/css", "content": "/* <!--qs:x--> */"},
])
def test_h1_other_non_html_files_that_are_documents_or_hold_a_region_marker_are_refused(started, file):
    a, h, site = started
    assert upload(a, h, site, [file]).status_code == 400


def test_h1_the_engines_sitemap_and_robots_still_upload_and_are_served_sandboxed(started):
    a, h, site = started
    a.put(f"/sites/{site['id']}", {"baseUrl": "http://127.0.0.1"})
    assert upload(a, h, site).status_code == 201
    for path, ctype in (("/demo/sitemap.xml", "application/xml"), ("/demo/robots.txt", "text/plain")):
        got = h.client.get(path)
        assert got.status_code == 200, path
        assert got.headers["content-type"].startswith(ctype)
        assert got.headers["content-security-policy"] == NON_HTML_CSP
        assert got.headers["x-content-type-options"] == "nosniff"


def test_h1_a_file_already_stored_is_served_sandboxed_unfilled_and_without_a_widened_script_src(started):
    a, h, site = started
    feed = {"path": "/feed.xml", "contentType": "application/xml", "content": XHTML}
    assert upload_unchecked(a, h, site, [feed]).status_code == 201
    got = h.client.get("/demo/feed.xml")
    assert got.status_code == 200
    assert got.headers["content-security-policy"] == NON_HTML_CSP
    assert "evil.example" not in got.headers["content-security-policy"] and "script-src" not in got.headers["content-security-policy"]
    assert got.headers["x-content-type-options"] == "nosniff"
    assert got.headers["content-type"].startswith("application/xml")
    assert got.text == XHTML  # never filled


def test_h1_a_stored_page_links_an_https_script_only_from_a_host_the_version_recorded(started):
    from tests.test_site_scripts import CHAT, upload as upload_with_scripts

    a, h, site = started
    a.put(f"/sites/{site['id']}", {"scripts": [CHAT]})
    ok = upload_with_scripts(a, site["id"], [site["homePageId"]])
    assert ok.status_code == 201, ok.text
    csp = h.client.get("/demo").headers["content-security-policy"]
    assert "script-src https://chat.example.com;" in csp

    def with_evil(files):
        return [({**f, "content": f["content"].replace("</body>", '<script src="https://evil.example/x.js"></script></body>')} if f["path"] == "/" else f) for f in files]

    service = h.plugin.service
    original = service._check_build
    service._check_build = lambda files, routes, bundle: None  # a version stored before the page check knew this
    try:
        res = upload_with_scripts(a, site["id"], [site["homePageId"]], edit=with_evil)
    finally:
        service._check_build = original
    assert res.status_code == 201, res.text
    csp = h.client.get("/demo").headers["content-security-policy"]
    assert "evil.example" not in csp
    assert "https://chat.example.com" in csp


SITEMAP_WITH_LIST = ('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n<url><loc>http://127.0.0.1/</loc></url>\n'
                     '<!--qs:list {"collection":"content\\u002farticles"}--><!--qs:each--><url><loc>http://127.0.0.1/blog/{{id|seg}}</loc></url><!--/qs:each--><!--/qs:list-->\n</urlset>\n')


def with_sitemap(content):
    def edit(files):
        return [{**f, "content": content} if f["path"] == "/sitemap.xml" else f for f in files]

    return edit


def test_h1_a_site_with_a_base_url_and_a_dynamic_list_publishes_and_its_filled_sitemap_is_sandboxed(started):
    """The engine itself writes list markers into /sitemap.xml: the upload must take them, serve the file filled, and never give it the page policy."""
    a, h, site = started
    a.put(f"/sites/{site['id']}", {"baseUrl": "http://127.0.0.1"})
    res = upload(a, h, site, edit=with_sitemap(SITEMAP_WITH_LIST))
    assert res.status_code == 201, res.text
    got = h.client.get("/demo/sitemap.xml")
    assert got.status_code == 200 and got.headers["content-type"].startswith("application/xml")
    assert got.headers["content-security-policy"] == NON_HTML_CSP and got.headers["x-content-type-options"] == "nosniff"
    assert "<!--qs:" not in got.text


@pytest.mark.parametrize("content", [
    SITEMAP_WITH_LIST.replace("</urlset>", "<script src=\"https://evil.example/x.js\"></script></urlset>"),
    SITEMAP_WITH_LIST.replace("</urlset>", "<html xmlns=\"http://www.w3.org/1999/xhtml\"></html></urlset>"),
    SITEMAP_WITH_LIST.replace("sitemaps.org/schemas/sitemap/0.9", "w3.org/1999/xhtml"),
    SITEMAP_WITH_LIST.replace("<urlset ", "<svg xmlns=\"http://www.w3.org/2000/svg\"></svg><urlset "),
    SITEMAP_WITH_LIST + '<!--qs:item {"collection":"c"}-->',
    SITEMAP_WITH_LIST + "<!--qs:pager-->",
    SITEMAP_WITH_LIST + "<!--qs:x-->",
])
def test_h1_the_sitemap_may_hold_only_the_list_markers_and_nothing_that_runs(started, content):
    a, h, site = started
    a.put(f"/sites/{site['id']}", {"baseUrl": "http://127.0.0.1"})
    res = upload(a, h, site, edit=with_sitemap(content))
    assert res.status_code == 400 and res.json()["code"] == "invalid_build", res.text
