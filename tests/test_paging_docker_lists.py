"""Paging of the Docker list endpoints (spec 2026-12-15 "Pagination on every list"): ``page``/``size`` answer ``{items, total}``
after the filters and the order; without ``page`` the answer is the earlier one."""

from __future__ import annotations

from typing import Any, Iterator

import pytest

from .docker_helpers import start_docker
from .test_docker_review import Api

LISTS = {
    "containers": ("containers", 8),
    "images": ("images", 8),
    "volumes": ("volumes", 5),
    "networks": ("networks", 7),
    "stacks": ("stacks", 3),
    "events": ("events", 7),
}


@pytest.fixture()
def api() -> Iterator[Api]:
    h = start_docker()
    yield Api(h)
    h.close()


def names(res: Any, key: str = "name") -> list[str]:
    return [r[key] for r in res.json()["items"]]


@pytest.mark.parametrize("path", list(LISTS))
def test_total_first_page_last_short_page_and_past_the_end(api: Api, path: str) -> None:
    total = LISTS[path][1]
    first = api.get(f"/{path}?page=1&size=3").json()
    assert set(first) == {"host", "items", "total"} and first["total"] == total and len(first["items"]) == 3
    last_page = (total + 2) // 3
    last = api.get(f"/{path}?page={last_page}&size=3").json()
    assert last["total"] == total and len(last["items"]) == total - 3 * (last_page - 1)
    past = api.get(f"/{path}?page={last_page + 1}&size=3").json()
    assert past["items"] == [] and past["total"] == total and "host" in past
    assert api.get(f"/{path}?page=1").json()["total"] == total  # default size 20


@pytest.mark.parametrize("path", list(LISTS))
def test_bounds_answer_400_with_the_field(api: Api, path: str) -> None:
    for query, field in (("page=1&size=0", "size"), ("page=1&size=101", "size"), ("page=1&size=abc", "size"), ("page=0", "page"), ("page=abc", "page")):
        res = api.get(f"/{path}?{query}")
        assert res.status_code == 400, (path, query)
        body = res.json()
        assert body["field"] == field and body["error"]


@pytest.mark.parametrize("path", [p for p in LISTS if p != "events"])
def test_without_page_the_answer_is_unchanged(api: Api, path: str) -> None:
    body = api.get(f"/{path}").json()
    assert set(body) == {"host", path} and len(body[path]) == LISTS[path][1]
    assert "items" not in body


def test_events_without_page_keep_since_and_limit(api: Api) -> None:
    body = api.get("/events?limit=2").json()
    assert set(body) == {"host", "events"} and len(body["events"]) == 2
    assert len(api.get("/events?since=86400").json()["events"]) == 8


# -- containers ---------------------------------------------------------------------------------------------------------


def test_containers_are_ordered_by_name_across_pages(api: Api) -> None:
    got = names(api.get("/containers?page=1&size=5")) + names(api.get("/containers?page=2&size=5"))
    assert got == sorted(got) and len(got) == 8


def test_containers_filters_with_paging(api: Api) -> None:
    res = api.get("/containers?page=1&size=2&stack=shop").json()
    assert res["total"] == 3 and [c["name"] for c in res["items"]] == ["cache", "db"]
    assert api.get("/containers?page=2&size=2&stack=shop").json()["items"][0]["name"] == "web"
    assert names(api.get("/containers?page=1&state=exited")) == ["worker"]
    assert api.get("/containers?page=1&all=false").json()["total"] == 7
    assert api.get("/containers?page=1&state=running&q=postgres").json()["total"] == 2


@pytest.mark.parametrize("q,expected", [
    ("WEB", ["web"]),                 # name, case-insensitive
    ("nginx", ["web"]),               # image
    ("aa11bb223", ["web"]),           # id
    ("jobs", ["scheduler", "worker"]),  # stack (and image shop/jobs)
    ("nomatch", []),
])
def test_containers_q_fields(api: Api, q: str, expected: list[str]) -> None:
    res = api.get(f"/containers?page=1&q={q}")
    assert names(res) == expected and res.json()["total"] == len(expected)


def test_containers_stats_ids_filter(api: Api) -> None:
    all_stats = api.get("/stats").json()["stats"]
    assert len(all_stats) == 6
    two = api.get("/stats?ids=db,aa11bb2").json()["stats"]
    assert sorted(s["name"] for s in two) == ["db", "web"]
    assert [s["name"] for s in api.get("/stats?ids=toolbox").json()["stats"]] == ["toolbox"]


# -- images -------------------------------------------------------------------------------------------------------------


def test_images_by_name_and_q_fields(api: Api) -> None:
    tags = [i["tags"][0] if i["tags"] else None for i in api.get("/images?page=1").json()["items"]]
    assert tags == sorted(t for t in tags if t) + [None]  # dangling last
    assert api.get("/images?page=1&q=nginx").json()["total"] == 1       # repository
    assert api.get("/images?page=1&q=LATEST").json()["total"] == 1      # tag
    assert api.get("/images?page=1&q=musl").json()["total"] == 1
    assert api.get("/images?page=1&q=sha256:471b").json()["total"] == 1  # id
    res = api.get("/images?page=2&size=1&q=postgres")
    assert res.json()["items"] == [] and res.json()["total"] == 1 and "host" in res.json()


# -- volumes ------------------------------------------------------------------------------------------------------------


def test_volumes_q_fields_and_paging(api: Api) -> None:
    assert names(api.get("/volumes?page=1&size=2")) == ["jobs_state", "old_data"]
    assert names(api.get("/volumes?page=1&q=PGDATA")) == ["prod_pgdata", "shop_pgdata"]  # name
    assert api.get("/volumes?page=1&q=local").json()["total"] == 5                       # driver
    assert names(api.get("/volumes?page=1&q=shop")) == ["shop_cache", "shop_pgdata"]     # stack / name
    res = api.get("/volumes?page=2&size=1&q=pgdata").json()
    assert res["total"] == 2 and [v["name"] for v in res["items"]] == ["shop_pgdata"]


# -- networks -----------------------------------------------------------------------------------------------------------


def test_networks_q_fields_and_paging(api: Api) -> None:
    assert names(api.get("/networks?page=1&q=back")) == ["backnet"]                  # name
    assert names(api.get("/networks?page=1&q=macvlan")) == ["lan"]                   # driver
    assert names(api.get("/networks?page=1&q=192.168.50")) == ["lan"]                # subnet
    assert names(api.get("/networks?page=1&q=8c9127b1")) == ["jobs_default"]         # id
    assert names(api.get("/networks?page=1&q=JOBS")) == ["jobs_default"]             # stack
    assert api.get("/networks?page=1&q=bridge").json()["total"] == 4  # driver bridge
    res = api.get("/networks?page=2&size=3&q=bridge").json()
    assert res["total"] == 4 and len(res["items"]) == 1


# -- stacks -------------------------------------------------------------------------------------------------------------


def test_stacks_q_fields_and_paging(api: Api) -> None:
    assert names(api.get("/stacks?page=1&size=2")) == ["analytics", "jobs"]
    assert names(api.get("/stacks?page=2&size=2")) == ["shop"]
    assert names(api.get("/stacks?page=1&q=ANALY")) == ["analytics"]   # name
    assert names(api.get("/stacks?page=1&q=scheduler")) == ["jobs"]    # service
    assert names(api.get("/stacks?page=1&q=cache")) == ["shop"]
    assert api.get("/stacks?page=1&q=zzz").json()["items"] == [] and api.get("/stacks?page=1&q=zzz").json()["total"] == 0


# -- events -------------------------------------------------------------------------------------------------------------


def test_events_newest_first_type_since_and_pages(api: Api) -> None:
    plain = api.get("/events").json()["events"]
    first = api.get("/events?page=1&size=3").json()["items"]
    assert first == plain[:3] and api.get("/events?page=2&size=3").json()["items"] == plain[3:6]
    res = api.get("/events?page=1&size=2&type=container").json()
    assert res["total"] == 4 and all(e["type"] == "container" for e in res["items"])
    assert api.get("/events?page=1&type=image").json()["total"] == 1
    assert api.get("/events?page=1&since=86400").json()["total"] == 8
    assert api.get("/events?page=1&since=0").status_code == 400
    assert api.get("/events?page=1&limit=2").json()["total"] == 7  # a page ignores `limit`
    assert len(api.get("/events?limit=2").json()["events"]) == 2  # without a page it still applies


def test_events_page_ignores_limit_and_an_empty_page_is_the_old_answer(api: Api) -> None:
    plain = api.get("/events").json()
    assert "events" in plain  # no `page`: the earlier answer
    assert "events" in api.get("/events?page=").json()  # an empty page counts as absent
    paged = api.get("/events?page=1&size=100&limit=1").json()
    assert len(paged["items"]) == paged["total"] and paged["total"] >= 4 and "host" in paged  # `limit` ignored on a page
