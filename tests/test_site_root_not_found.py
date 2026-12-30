"""A live site at the root answers its own 404 for every address no route serves (not /api, /ws, /qd); the server's page answers the rest;
maintenance answers sites with the server's 503 page.  Port of ``site-root-not-found.test.ts``."""

import pytest

from tests.site_helpers import Api, publish, start_site

HTML = "text/html"


@pytest.fixture(params=["memory", "sqlite"])
def start(request):
    harnesses = []

    def _start(live=True):
        h = start_site(request.param)
        harnesses.append(h)
        a = Api(h)
        site = a.site(name="Plain", pathPrefix="")
        if live:
            publish(a, site["id"], [site["homePageId"]])
        return h, a, site

    yield _start
    for h in harnesses:
        h.dispose()


def test_answers_its_own_404_page_for_html_and_for_other_requests_and_a_route_of_another_plugin_wins(start):
    h, a, _ = start()

    # mounted after the site middleware, as a plugin installed later would be
    @h.cli.app.get("/late")
    async def late():
        from starlette.responses import PlainTextResponse

        return PlainTextResponse("late route")

    assert a.client.get("/late").text == "late route"
    for accept in (HTML, None):
        res = a.client.get("/nothing/here", headers={"Accept": accept} if accept else {})
        assert res.status_code == 404
        assert "frame-src https://www.youtube-nocookie.com" in res.headers["content-security-policy"]
        assert '"detail"' not in res.text and "{{serverName}}" not in res.text
    assert a.client.head("/nothing/here").status_code == 404


def test_qd_api_and_ws_are_not_the_sites_the_server_page_for_a_browser_the_framework_answer_otherwise(start):
    _, a, _ = start()
    qd = a.client.get("/qd/nope", headers={"Accept": HTML})
    assert qd.status_code == 404 and "Page not found" in qd.text
    assert "form-action 'none'" in qd.headers["content-security-policy"]
    api = a.client.get("/api/nope", headers={"Accept": HTML})
    assert (api.status_code, api.json()) == (404, {"error": "Not found", "code": "not_found"})
    assert a.client.get("/ws/nope", headers={"Accept": HTML}).json() == {"error": "Not found", "code": "not_found"}


def test_without_a_live_site_the_server_page_answers(start):
    _, a, _ = start(live=False)
    res = a.client.get("/nothing", headers={"Accept": HTML})
    assert res.status_code == 404 and "Page not found" in res.text
    assert "form-action 'none'" in res.headers["content-security-policy"]


def test_maintenance_the_site_answers_the_503_page_and_the_api_still_works(start):
    h, a, site = start()
    pages = h.cli.builder.plugin_services.get("server.errorPages")
    pages.maintenance = lambda: True
    home = a.client.get("/", headers={"Accept": HTML})
    assert (home.status_code, home.headers["retry-after"]) == (503, "120")
    assert "Maintenance" in home.text
    assert a.client.get("/missing", headers={"Accept": HTML}).status_code == 503
    assert a.get(f"/sites/{site['id']}").status_code == 200
    pages.maintenance = lambda: False
    assert a.client.get("/", headers={"Accept": HTML}).status_code == 200
