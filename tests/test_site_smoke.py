import pytest

from tests.site_helpers import ADMIN, Api, STORES, doc, publish, start_site, PNG, upload


@pytest.mark.parametrize("kind", STORES)
def test_smoke(kind):
    h = start_site(kind)
    try:
        a = Api(h)
        site = a.site()
        assert site["url"] == "/demo"
        page = a.page(site["id"], title="About", slug="about", document=doc(("b1", "Hello world")))
        v = publish(a, site["id"], [site["homePageId"], page["id"]])
        assert v["number"] == 1
        r = h.client.get("/demo/about")
        assert r.status_code == 200 and "Hello world" in r.text
        assert r.headers["content-security-policy"].startswith("default-src 'none'")
        assert h.client.get("/demo/nope").status_code == 404
        assert h.client.get("/demo/about/", follow_redirects=False).status_code == 301
        m = upload(a, site["id"], PNG)
        assert m.status_code == 201, m.text
        assert h.client.get(m.json()["url"]).status_code == 200
        assert a.get("/sites").json()["total"] == 1
    finally:
        h.dispose()
