"""Paging of the users plugin lists: users, sessions, groups, tokens (spec 2026-12-15)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from .test_users_host_tokens import BASE, ROOT_PASS, Srv, _make


@pytest.fixture()
def srv():
    result, users = _make()
    with TestClient(result.app) as client:
        s = Srv(client, users, result)
        s.root = s.login("root", ROOT_PASS)
        yield s


def get(srv: Srv, path: str, query: str = ""):
    return srv.c.get(BASE + path + query, headers={"Authorization": f"Bearer {srv.root}"})


def seed_users(srv: Srv, n: int = 5):
    async def make():
        await srv.users.group_store.create_group("staff", permissions=[])
        for i in range(n):
            groups = ["users", "staff"] if i % 2 == 0 else ["users"]
            user = await srv.users.user_store.create_user(f"pg{i}", f"pg{i}@example.com", groups)
            if i == 1:
                await srv.users.user_store.update_user(user.id, disabled=True)
    srv.call(make)


BOUNDS = [("page=0", "page"), ("page=abc", "page"), ("page=1&size=0", "size"),
          ("page=1&size=101", "size"), ("page=1&size=abc", "size")]
ENDPOINTS = ["/users", "/sessions", "/groups", "/tokens"]


@pytest.mark.parametrize("path", ENDPOINTS)
@pytest.mark.parametrize("query,field", BOUNDS)
def test_bounds(srv, path, query, field):
    res = get(srv, path, "?" + query)
    assert res.status_code == 400, res.text
    assert res.json()["field"] == field and "error" in res.json()


# ---- users

def test_users_paging(srv):
    seed_users(srv)
    full = get(srv, "/users").json()
    assert isinstance(full, list)
    total = len(full)
    first = get(srv, "/users", "?page=1&size=3").json()
    assert first["total"] == total and len(first["items"]) == 3
    names = [u["name"] for u in first["items"]]
    assert names == sorted(names, key=str.lower)
    last = get(srv, "/users", f"?page={(total + 2) // 3}&size=3").json()
    assert 0 < len(last["items"]) <= 3
    assert get(srv, "/users", "?page=99&size=3").json() == {"items": [], "total": total}


def test_users_filters_with_paging(srv):
    seed_users(srv)
    r = get(srv, "/users", "?page=1&size=2&q=PG").json()
    assert r["total"] == 5 and len(r["items"]) == 2
    r = get(srv, "/users", "?page=1&size=20&group=staff").json()
    assert sorted(u["name"] for u in r["items"]) == ["pg0", "pg2", "pg4"]
    r = get(srv, "/users", "?page=1&size=20&q=pg&disabled=true").json()
    assert [u["name"] for u in r["items"]] == ["pg1"] and r["total"] == 1
    r = get(srv, "/users", "?page=1&size=20&q=pg&disabled=false").json()
    assert r["total"] == 4
    r = get(srv, "/users", "?page=2&size=1&group=staff").json()
    assert r["total"] == 3 and [u["name"] for u in r["items"]] == ["pg2"]
    assert get(srv, "/users", "?page=1&disabled=maybe").status_code == 400


def test_users_q_matches_group_names(srv):
    seed_users(srv)
    r = get(srv, "/users", "?page=1&size=20&q=STAF").json()
    assert sorted(u["name"] for u in r["items"]) == ["pg0", "pg2", "pg4"]
    assert r["total"] == 3


def test_users_without_page_unchanged(srv):
    seed_users(srv)
    res = get(srv, "/users", "?query=pg&skip=1&take=2").json()
    assert isinstance(res, list) and len(res) == 2


# ---- groups

def test_groups_paging(srv):
    async def make():
        for n in ("alpha", "beta", "gamma", "delta"):
            await srv.users.group_store.create_group(n, permissions=[])
    srv.call(make)
    full = get(srv, "/groups").json()
    assert isinstance(full, list)
    total = len(full)
    p = get(srv, "/groups", "?page=1&size=2").json()
    assert p["total"] == total and len(p["items"]) == 2
    assert [g["name"] for g in p["items"]] == sorted((g["name"] for g in full), key=str.lower)[:2]
    last = get(srv, "/groups", f"?page={(total + 1) // 2}&size=2").json()
    assert 0 < len(last["items"]) <= 2
    assert get(srv, "/groups", "?page=50").json() == {"items": [], "total": total}
    r = get(srv, "/groups", "?page=1&size=1&q=ET").json()
    assert r["total"] == 1 and [g["name"] for g in r["items"]] == ["beta"]


# ---- sessions

def test_sessions_paging(srv):
    srv.alice()
    for _ in range(3):
        srv.login("alice", "pass1234")
    full = get(srv, "/sessions").json()
    assert isinstance(full, list)
    total = len(full)
    assert total == 4
    p = get(srv, "/sessions", "?page=1&size=3").json()
    assert p["total"] == 4 and len(p["items"]) == 3
    created = [s["createdAt"] for s in p["items"]]
    assert created == sorted(created, reverse=True)
    last = get(srv, "/sessions", "?page=2&size=3").json()
    assert len(last["items"]) == 1
    assert get(srv, "/sessions", "?page=9&size=3").json() == {"items": [], "total": 4}
    r = get(srv, "/sessions", "?page=1&size=2&user=alice").json()
    assert r["total"] == 3 and len(r["items"]) == 2
    assert all(s["userName"] == "alice" for s in r["items"])
    assert get(srv, "/sessions", "?page=1&q=roo").json()["total"] == 1
    assert get(srv, "/sessions", "?page=1&user=nobody").json() == {"items": [], "total": 0}


# ---- tokens

def test_tokens_paging(srv):
    alice = srv.alice()
    for i in range(4):
        srv.token(alice, audience="cli", name=f"tok{i}")
    full = get(srv, "/tokens", "?all=true").json()
    assert isinstance(full, list) and len(full) == 4
    p = get(srv, "/tokens", "?all=true&page=1&size=3").json()
    assert p["total"] == 4 and len(p["items"]) == 3
    created = [t["createdAt"] for t in p["items"]]
    assert created == sorted(created, reverse=True)
    assert len(get(srv, "/tokens", "?all=true&page=2&size=3").json()["items"]) == 1
    assert get(srv, "/tokens", "?all=true&page=5").json() == {"items": [], "total": 4}
    r = get(srv, "/tokens", "?all=true&page=1&q=TOK2").json()
    assert r["total"] == 1 and r["items"][0]["name"] == "tok2"
    r = get(srv, "/tokens", "?all=true&page=1&size=2&user=alice").json()
    assert r["total"] == 4 and len(r["items"]) == 2
    assert get(srv, "/tokens", "?all=true&page=1&user=root").json()["total"] == 0
    # own tokens only (root has none) without all
    assert get(srv, "/tokens", "?page=1").json() == {"items": [], "total": 0}


# ---- stats and memberCount

def test_group_member_count_with_and_without_page(srv):
    seed_users(srv)
    flat = {g["name"]: g for g in get(srv, "/groups").json()}
    assert flat["staff"]["memberCount"] == 3
    assert flat["users"]["memberCount"] >= 5
    paged = get(srv, "/groups", "?page=1&size=20&q=staff").json()
    assert paged["items"][0]["memberCount"] == 3


def test_users_stats(srv):
    seed_users(srv)
    srv.alice()
    srv.login("alice", "pass1234")
    srv.login("alice", "pass1234")
    stats = get(srv, "/users/stats").json()
    assert set(stats) == {"users", "disabled", "activeLast7Days", "neverSignedIn", "newLast30Days",
                          "mustChangePassword", "groups", "customGroups", "sessions", "usersWithSessions"}
    assert stats["users"] == len(get(srv, "/users").json())
    assert stats["disabled"] == 1
    assert stats["sessions"] == 3  # root + alice twice
    assert stats["usersWithSessions"] == 2
    assert stats["activeLast7Days"] >= 2
    assert stats["neverSignedIn"] == 5  # pg0..pg4
    assert stats["newLast30Days"] == stats["users"]
    assert stats["customGroups"] >= 2  # staff, alice-g
    assert stats["groups"] > stats["customGroups"]


def test_users_stats_needs_permission(srv):
    srv.alice()
    token = srv.login("alice", "pass1234")
    res = srv.c.get(BASE + "/users/stats", headers={"Authorization": f"Bearer {token}"})
    assert res.status_code == 403
    assert srv.c.get(BASE + "/users/stats").status_code in (401, 403)


def test_member_count_is_only_for_callers_who_can_read_users(srv):
    seed_users(srv)
    srv.alice(["groups:read"])  # may list groups, not users
    token = srv.login("alice", "pass1234")
    for query in ("", "?page=1&size=20"):
        res = srv.c.get(BASE + "/groups" + query, headers={"Authorization": f"Bearer {token}"})
        assert res.status_code == 200, res.text
        items = res.json()["items"] if query else res.json()
        assert items and all("memberCount" not in g for g in items)
    srv.alice  # root keeps the counts
    assert all("memberCount" in g for g in get(srv, "/groups").json())
