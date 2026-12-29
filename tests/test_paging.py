import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from qodalis_server.paging import PagingError, install_paging_error_handler, matches, parse_page, parse_page_required, slice_page


def test_parse_page_rules():
    assert parse_page({}) is None and parse_page({"size": "5"}) is None
    assert parse_page({"page": "2"}) == (2, 20) and parse_page({"page": "1", "size": "100"}) == (1, 100)
    assert parse_page_required({}) == (1, 20)
    for bad in ({"page": "0"}, {"page": "x"}, {"page": "-1"}, {"page": "1", "size": "0"}, {"page": "1", "size": "101"}, {"size": "x"}):
        with pytest.raises(PagingError):
            parse_page(bad)


def test_slice_matches_and_handler():
    rows = list(range(7))
    assert slice_page(rows, 3, 3) == {"items": [6], "total": 7} and slice_page(rows, 9, 3) == {"items": [], "total": 7}
    assert matches("AB", "xaby") and matches("", "z") and not matches("q", "abc", None)
    app = FastAPI()
    install_paging_error_handler(app)

    @app.get("/x")
    def x(page: str = "0"):
        parse_page({"page": page})
        return {}

    res = TestClient(app).get("/x?page=0")
    assert res.status_code == 400 and res.json()["field"] == "page"


def test_page_is_capped_at_a_million_and_an_empty_page_counts_as_absent():
    assert parse_page({"page": "1000000"}) == (1000000, 20)
    for bad in ("1000001", str(10 ** 30)):
        with pytest.raises(PagingError) as err:
            parse_page({"page": bad})
        assert err.value.field == "page"
        with pytest.raises(PagingError):
            parse_page_required({"page": bad})
    assert parse_page({"page": ""}) is None and parse_page({"page": "", "size": "5"}) is None
