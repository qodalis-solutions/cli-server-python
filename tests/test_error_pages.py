"""The server's own pages (404, 403, 500, 503): negotiation, headers, languages, the escaped tokens, customized pages and the refusals on save, builder
defaults, the Maintenance switch, a 500 that shows no detail, and the generic JSON of an unexpected error under /api.  Port of ``error-pages.test.ts`` and
``api-internal-errors.test.ts``."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Callable, Iterator

import pytest
from fastapi.testclient import TestClient

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server.error_pages import default_error_page, error_page_refusal, pick_language
from qodalis_server_admin import AdminBuildDeps, QdAdminBuilder

from .command_helpers import V1

PAGE_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src 'self' data:; base-uri 'none'; form-action 'none'"
HTML = "text/html,application/xhtml+xml"
SECRET = "database password is hunter2"


class Host:
    def __init__(self, cli: Any, client: TestClient, auth: dict[str, str]) -> None:
        self.cli, self.client, self.auth = cli, client, auth

    @property
    def app(self) -> Any:
        return self.cli.app

    def save(self, changes: dict) -> Any:
        return self.client.patch(f"{V1}/config/console/errorPages", headers=self.auth, json={"changes": changes})

    def get(self, path: str, accept: str | None = HTML, **kw: Any) -> Any:
        headers = dict(kw.pop("headers", {}))
        if accept:
            headers["Accept"] = accept
        return self.client.get(path, headers=headers, **kw)


@contextmanager
def setup(configure: Callable[[QdAdminBuilder], None] = lambda b: None, name: str = "Demo Server", routes: Callable[[Any], None] | None = None) -> Iterator[Host]:
    cli = create_qd_server(QdServerOptions(app={"name": name}))
    builder = QdAdminBuilder().set_credentials("admin", "adminpass").set_jwt_secret("error-pages-test")
    configure(builder)
    admin = builder.build(AdminBuildDeps(registry=cli.registry, event_socket_manager=cli.event_socket_manager, builder=cli.builder))
    cli.mount_plugin(admin)
    if routes:
        routes(cli.app)
    try:
        with TestClient(cli.app, raise_server_exceptions=False) as client:
            token = client.post(f"{V1}/auth/login", json={"username": "admin", "password": "adminpass"}).json()["token"]
            yield Host(cli, client, {"Authorization": f"Bearer {token}"})
    finally:
        admin.log_buffer.uninstall_handler()


def test_404_html_for_a_request_that_accepts_it_with_the_specified_headers_and_no_script():
    with setup() as h:
        res = h.get("/nope")
        assert res.status_code == 404
        assert res.headers["content-type"].startswith("text/html")
        assert res.headers["cache-control"] == "no-store"
        assert res.headers["x-content-type-options"] == "nosniff"
        assert res.headers["content-security-policy"] == PAGE_CSP
        for text in ("Page not found", "Demo Server", "/nope", "prefers-color-scheme:dark", 'href="/qd/admin/"'):
            assert text in res.text
        assert "<script" not in res.text.lower()
        assert "Not Found" not in res.text


def test_head_has_the_headers_and_no_body():
    with setup() as h:
        res = h.client.head("/nope", headers={"Accept": HTML})
        assert (res.status_code, res.text) == (404, "")
        assert res.headers["content-security-policy"] == PAGE_CSP


@pytest.mark.parametrize("path,accept", [("/nope", None), ("/nope", "application/json"), ("/nope", "*/*")])
def test_a_request_that_does_not_accept_html_keeps_the_framework_answer(path, accept):
    with setup() as h:
        res = h.get(path, accept)
        assert res.status_code == 404
        assert res.headers.get("content-security-policy") != PAGE_CSP
        assert res.json() == {"detail": "Not Found"}
        assert h.client.post("/nope", headers={"Accept": HTML}).json() == {"detail": "Not Found"}  # not a GET: also the framework's


@pytest.mark.parametrize("path", ["/api/nope", "/api/v1/qd/nope", "/ws/nope"])
@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "DELETE"])
def test_an_unknown_path_under_api_and_ws_is_json_not_found_for_every_method(path, method):
    with setup() as h:
        res = h.client.request(method, path, headers={"Accept": HTML})
        assert (res.status_code, res.json()) == (404, {"error": "Not found", "code": "not_found"})
        assert res.headers.get("content-security-policy") != PAGE_CSP


def test_qd_nope_answers_the_page_too():
    with setup() as h:
        res = h.get("/qd/nope")
        assert res.status_code == 404 and "Page not found" in res.text


def test_the_address_is_escaped_also_a_hostile_one():
    with setup() as h:
        res = h.get("/%3Cscript%3Ealert(1)%3C/script%3E%22%27")
        assert res.status_code == 404
        assert "&lt;script&gt;alert(1)&lt;/script&gt;&quot;&#39;" in res.text
        assert "<script" not in res.text.lower()


def test_translated_by_accept_language_into_the_console_languages_english_for_the_others():
    with setup() as h:
        def get(lang: str) -> str:
            return h.get("/nope", headers={"Accept-Language": lang}).text

        assert "Seite nicht gefunden" in get("de-DE,de;q=0.9,en;q=0.5")
        assert "Pagina nu a fost găsită" in get("ro")
        assert "ページが見つかりません" in get("xx-YY, ja;q=0.8")
        assert "Page not found" in get("sv")
    assert pick_language("en;q=0.2, fr;q=0.9") == "fr" and pick_language("*") == "en" and pick_language(None) == "en"
    for lang in ("en", "de", "es", "fr", "it", "ja", "ko", "pt", "ro", "ru", "zh"):
        for status in (404, 403, 500, 503):
            assert error_page_refusal(default_error_page(status, lang)) is None


def test_500_shows_a_page_without_the_cause_for_a_browser_and_plain_text_for_the_others():
    def routes(app: Any) -> None:
        @app.get("/boom")
        async def boom() -> None:
            raise RuntimeError(SECRET)

    with setup(routes=routes) as h:
        page = h.get("/boom")
        assert page.status_code == 500
        assert "Something went wrong" in page.text and "hunter2" not in page.text
        assert "default-src 'none'" in page.headers["content-security-policy"]
        other = h.get("/boom", "application/json")
        assert other.status_code == 500 and "hunter2" not in other.text and other.headers.get("content-security-policy") != PAGE_CSP


@pytest.mark.parametrize("kind", ["sync", "async", "dependency"])
def test_an_unexpected_error_under_api_is_json_with_no_message_and_no_stack(kind):
    from fastapi import Depends, HTTPException

    def routes(app: Any) -> None:
        @app.get("/api/test/sync")
        def sync() -> None:
            raise RuntimeError(SECRET)

        @app.get("/api/test/async")
        async def async_() -> None:
            raise RuntimeError(SECRET)

        def broken() -> None:
            raise RuntimeError(SECRET)

        @app.get("/api/test/dependency")
        async def dep(_: None = Depends(broken)) -> None:
            return None

        @app.get("/api/test/bad-request")
        async def bad() -> None:
            raise HTTPException(status_code=400, detail="nope")

    with setup(routes=routes) as h:
        res = h.get(f"/api/test/{kind}", "text/html,application/json")
        assert res.status_code == 500
        assert res.headers["content-type"].startswith("application/json")
        assert res.json() == {"error": "Internal server error", "code": "internal"}
        assert "hunter2" not in res.text and "Traceback" not in res.text
        # an error that carries a 4xx status keeps its own answer
        assert h.get("/api/test/bad-request").status_code == 400


def test_a_stored_page_is_used_with_its_tokens_filled_in_escaped_and_reset_brings_the_default_back():
    with setup() as h:
        page = "<!doctype html><title>{{status}}</title><h1>{{serverName}}</h1><p>{{path}}</p><a href=\"{{homeUrl}}\">home</a>{{status}}"
        assert h.save({"notFound": page}).status_code == 200
        res = h.get("/a%3Cb%3E")
        assert res.status_code == 404
        assert res.text == '<!doctype html><title>404</title><h1>Demo Server</h1><p>/a&lt;b&gt;</p><a href="/qd/admin/">home</a>404'
        assert "<p>/{{status}}</p>" in h.get("/%7B%7Bstatus%7D%7D").text  # a value is never read as a token again
        assert h.save({"notFound": None}).status_code == 200
        assert "Page not found" in h.get("/a").text


@pytest.mark.parametrize("html,word", [
    ("<p><script>x()</script></p>", "script"), ("<IFRAME src=x></iframe>", "iframe"), ("<object data=x></object>", "object"), ("<embed src=x>", "embed"),
    ('<base href="/">', "base"), ('<meta http-equiv="refresh" content="0">', "http-equiv"), ('<body onload="x()">', "on"), ('<a title=">" onclick=x>t</a>', "on"),
    ("a" * (256 * 1024 + 1), "256 KB"),
])
def test_the_refusals_on_save(html, word):
    with setup() as h:
        res = h.save({"serverError": html})
        assert res.status_code == 400 and word in res.text
        assert h.get("/nope").status_code == 404  # nothing refused was kept


def test_text_that_only_looks_like_it_is_fine_and_exactly_256_kb_is_allowed():
    with setup() as h:
        assert h.save({"serverError": "<p>one = two, a once = 1, scripts are fine</p>"}).status_code == 200
        assert h.save({"serverError": "a" * (256 * 1024)}).status_code == 200


def test_set_error_page_sets_the_default_of_a_kind_a_stored_page_wins_a_refused_page_raises():
    with setup(lambda b: b.set_error_page(404, "<h1>custom {{status}} {{path}}</h1>")) as h:
        assert h.get("/x").text == "<h1>custom 404 /x</h1>"
        h.save({"notFound": "<h1>stored</h1>"})
        assert h.get("/x").text == "<h1>stored</h1>"
        h.save({"notFound": None})
        assert h.get("/x").text == "<h1>custom 404 /x</h1>"
    with pytest.raises(ValueError, match="503 page must not contain <script>"):
        with setup(lambda b: b.set_error_page(503, "<script>1</script>")):
            pass
    with pytest.raises(ValueError):
        QdAdminBuilder().set_error_page(418, "x")


def test_the_built_in_pages_are_offered_for_the_editor_in_the_visitor_language():
    with setup() as h:
        res = h.client.get(f"{V1}/console/error-pages/defaults?language=de", headers=h.auth)
        assert res.status_code == 200
        body = res.json()
        assert body["total"] == 4 and [i["status"] for i in body["items"]] == [404, 403, 500, 503]
        assert "Seite nicht gefunden" in body["items"][0]["html"] and "{{path}}" in body["items"][0]["html"]
        assert h.client.get(f"{V1}/console/error-pages/defaults").status_code == 401


def test_it_is_a_setting_of_the_console_provider_five_entries_the_pages_are_strings_with_an_html_editor():
    with setup() as h:
        providers = h.client.get(f"{V1}/config", headers=h.auth).json()["providers"]
        section = next(s for s in next(p for p in providers if p["id"] == "console")["sections"] if s["id"] == "errorPages")
        entries = section["entries"] if "entries" in section else section["settings"]
        assert [(e["key"], e["type"]) for e in entries] == [("notFound", "string"), ("noAccess", "string"), ("serverError", "string"), ("maintenancePage", "string"), ("maintenance", "boolean")]
        assert entries[0]["editor"] == "html"


def test_maintenance_503_with_retry_after_for_unmatched_addresses_while_qd_api_and_ws_keep_working():
    def routes(app: Any) -> None:
        @app.get("/served")
        async def served() -> Any:
            from starlette.responses import PlainTextResponse

            return PlainTextResponse("a route of the host")

    with setup(routes=routes) as h:
        assert h.save({"maintenance": True}).status_code == 200
        res = h.get("/anything")
        assert res.status_code == 503
        assert res.headers["retry-after"] == "120" and res.headers["cache-control"] == "no-store"
        assert "Maintenance" in res.text
        assert h.get("/qd/nope").status_code == 404
        assert h.get("/api/nope").status_code == 404
        assert h.client.get(f"{V1}/version").status_code == 200
        assert h.client.get("/served").text == "a route of the host"
        h.save({"maintenancePage": "<h1>Back at {{status}}</h1>"})
        assert h.get("/anything").text == "<h1>Back at 503</h1>"
        h.save({"maintenance": False})
        assert h.get("/anything").status_code == 404


def test_a_host_that_is_not_allowed_gets_the_403_page_in_a_browser_and_json_otherwise():
    cli = create_qd_server(QdServerOptions(app={"name": "Demo Server"}))
    with TestClient(cli.app, base_url="http://evil.example.com") as client:
        page = client.get("/", headers={"Accept": HTML})
        assert page.status_code == 403
        assert page.headers["content-security-policy"] == PAGE_CSP and "No access" in page.text
        api = client.get("/api/v1/qd/version", headers={"Accept": HTML})
        assert (api.status_code, api.json()["code"]) == (403, "host_not_allowed")
        assert client.get("/", headers={"Accept": "application/json"}).json()["code"] == "host_not_allowed"


def test_a_known_api_path_with_another_method_is_the_json_not_found_as_in_node():
    with setup() as h:
        res = h.client.request("DELETE", "/api/v1/qd/version", headers={"Accept": HTML})
        assert (res.status_code, res.json()) == (404, {"error": "Not found", "code": "not_found"})


def test_a_404_a_route_raises_with_its_own_detail_is_not_an_unmatched_address():
    from fastapi import HTTPException

    def routes(app: Any) -> None:
        @app.get("/items/{item}")
        def item(item: str):
            raise HTTPException(404, "no such item")

    with setup(routes=routes) as h:
        h.save({"maintenance": True})
        res = h.get("/items/x")
        assert res.status_code == 404 and res.json() == {"detail": "no such item"}
        assert h.get("/elsewhere").status_code == 503
