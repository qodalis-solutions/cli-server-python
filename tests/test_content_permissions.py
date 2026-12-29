"""Content plugin: every admin route is refused without its permission (and anonymous callers) and works with exactly the
permissions the spec names; the permission catalog and the audit log."""

from __future__ import annotations

import pytest

from qodalis_server_content import CONTENT_PERMISSION_ENTRIES

from .content_helpers import ADMIN, EDITOR, PUBLIC, Clock, Feeds, build_plugin, client_of, editor

RSS = "https://ecb.example/feed.xml"

# (method, path, body, permissions needed together).  ``{a}`` an article id, ``{c}`` a category, ``{s}`` a source, ``{m}`` a comment.
ROUTES = [
    ("GET", "/articles", None, ["content:read"]),
    ("POST", "/articles", {"kind": "article", "title": "New"}, ["content:write"]),
    ("POST", "/articles", {"kind": "article", "title": "New", "status": "published"}, ["content:write", "content:publish"]),
    ("GET", "/articles/{a}", None, ["content:read"]),
    ("PUT", "/articles/{a}", {"title": "Edited"}, ["content:write"]),
    ("PUT", "/articles/{a}", {"status": "scheduled", "publishAt": "2027-01-01T00:00:00Z"}, ["content:write", "content:publish"]),
    ("DELETE", "/articles/{a}", None, ["content:write", "content:admin"]),
    ("POST", "/articles/bulk", {"ids": ["{a}"], "action": "hide"}, ["content:write"]),
    ("POST", "/articles/bulk", {"ids": ["{a}"], "action": "publish"}, ["content:write", "content:publish"]),
    ("POST", "/articles/bulk", {"ids": ["{a}"], "action": "delete"}, ["content:write", "content:admin"]),
    ("GET", "/articles/{a}/revisions", None, ["content:read"]),
    ("GET", "/articles/{a}/revisions/1", None, ["content:read"]),
    ("POST", "/articles/{a}/revisions/1/restore", None, ["content:write", "content:publish"]),
    ("GET", "/categories", None, ["content:read"]),
    ("POST", "/categories", {"name": "Cat"}, ["content:write"]),
    ("PUT", "/categories/{c}", {"name": "Renamed"}, ["content:write"]),
    ("DELETE", "/categories/{c}", None, ["content:write"]),
    ("GET", "/taxonomies", None, ["content:read"]),
    ("GET", "/sources", None, ["content:sources"]),
    ("POST", "/sources", {"name": "S", "feedUrl": RSS}, ["content:sources"]),
    ("GET", "/sources/{s}", None, ["content:sources"]),
    ("PUT", "/sources/{s}", {"name": "S2"}, ["content:sources"]),
    ("DELETE", "/sources/{s}", None, ["content:sources", "content:admin"]),
    ("POST", "/sources/{s}/fetch", None, ["content:sources"]),
    ("GET", "/comments", None, ["comments:moderate"]),
    ("POST", "/comments/bulk", {"ids": ["{m}"], "action": "approve"}, ["comments:moderate"]),
    ("GET", "/settings", None, ["content:admin"]),
    ("PUT", "/settings", {"maxLinks": 3}, ["content:admin"]),
    ("GET", "/stats", None, ["content:read"]),
]


@pytest.fixture()
async def env():
    plugin = build_plugin("memory", Clock(), Feeds({RSS: "rss.xml"}))
    async with client_of(plugin) as client:
        yield type("Env", (), {"plugin": plugin, "c": client})


async def fresh_ids(env):
    """A new article, category, source and comment for a request to work on."""
    c = env.c
    a = (await c.post(f"{ADMIN}/articles", headers=EDITOR, json={"kind": "article", "title": "Target", "status": "published"})).json()
    cat = (await c.post(f"{ADMIN}/categories", headers=EDITOR, json={"name": "Target cat"})).json()
    src = (await c.post(f"{ADMIN}/sources", headers=EDITOR, json={"name": "Target src", "feedUrl": RSS})).json()
    await c.put(f"{ADMIN}/settings", headers=EDITOR, json={"allowGuests": True})
    m = (await c.post(f"{PUBLIC}/articles/{a['slug']}/comments", json={"body": "hi", "authorName": "Guest"})).json()
    return {"a": a["id"], "c": cat["id"], "s": src["id"], "m": m["id"]}


def fill(value, ids):
    if isinstance(value, str):
        return value.format(**ids) if "{" in value and not value.startswith("{\"") else value
    if isinstance(value, list):
        return [fill(v, ids) for v in value]
    if isinstance(value, dict):
        return {k: fill(v, ids) for k, v in value.items()}
    return value


@pytest.mark.parametrize("method,path,body,needed", ROUTES, ids=[f"{m} {p} {sorted(n)}" for m, p, _, n in ROUTES])
async def test_each_route_needs_its_permissions(env, method, path, body, needed):
    async def call(headers):
        ids = await fresh_ids(env)
        return await env.c.request(method, f"{ADMIN}{fill(path, ids)}", headers=headers, json=fill(body, ids) if body is not None else None)

    assert (await call(None)).status_code == 401
    everything = ["content:read", "content:write", "content:publish", "content:sources", "content:admin", "comments:moderate"]
    # With every permission but one of the needed ones: 403
    for missing in needed:
        res = await call(editor(*[p for p in everything if p != missing]))
        assert res.status_code == 403, (missing, res.status_code, res.text)
    # With exactly the needed permissions: allowed
    res = await call(editor(*needed))
    assert res.status_code in (200, 201, 204), (res.status_code, res.text)


async def test_no_permissions_at_all_is_forbidden_everywhere(env):
    ids = await fresh_ids(env)
    for method, path, body, _ in ROUTES:
        res = await env.c.request(method, f"{ADMIN}{fill(path, ids)}", headers=editor("other:thing"), json=fill(body, ids) if body else None)
        assert res.status_code == 403, (method, path)


async def test_the_public_api_needs_no_sign_in(env):
    assert (await env.c.get(f"{PUBLIC}/articles")).status_code == 200
    assert (await env.c.get(f"{PUBLIC}/feed.xml")).status_code == 200


def test_permissions_are_registered_in_the_catalog_with_labels():
    names = {p["name"]: p for p in CONTENT_PERMISSION_ENTRIES}
    assert set(names) == {"content:read", "content:write", "content:publish", "content:sources", "comments:moderate", "content:admin"}
    assert all(p["description"] and p["group"] == "Content" for p in names.values())


async def test_every_change_is_audited():
    entries: list[dict] = []

    async def audit(entry):
        entries.append(entry)

    plugin = build_plugin("memory", Clock(), Feeds({RSS: "rss.xml"}), audit=audit)
    async with client_of(plugin, headers=EDITOR) as c:
        a = (await c.post(f"{ADMIN}/articles", json={"kind": "article", "title": "Audited"})).json()
        await c.put(f"{ADMIN}/articles/{a['id']}", json={"body": "x"})
        await c.put(f"{ADMIN}/articles/{a['id']}", json={"status": "published"})
        await c.put(f"{ADMIN}/articles/{a['id']}", json={"status": "hidden"})
        await c.post(f"{ADMIN}/articles/{a['id']}/revisions/1/restore")
        await c.put(f"{ADMIN}/settings", json={"maxLinks": 1})
        src = (await c.post(f"{ADMIN}/sources", json={"name": "S", "feedUrl": RSS})).json()
        await c.put(f"{ADMIN}/sources/{src['id']}", json={"name": "S2"})
        await c.post(f"{ADMIN}/sources/{src['id']}/fetch")
        await c.delete(f"{ADMIN}/sources/{src['id']}")
        await c.put(f"{ADMIN}/settings", json={"allowGuests": True})
        pub = (await c.post(f"{ADMIN}/articles", json={"kind": "article", "title": "P", "status": "published"})).json()
        m = (await c.post(f"{PUBLIC}/articles/{pub['slug']}/comments", json={"body": "c", "authorName": "G"},
                              headers={"X-User": ""})).json()
        for action in ("approve", "spam", "delete"):
            await c.post(f"{ADMIN}/comments/bulk", json={"ids": [m["id"]], "action": action})
        await c.delete(f"{ADMIN}/articles/{a['id']}")
    events = [e["event"] for e in entries]
    for expected in ("content.article.create", "content.article.update", "content.article.publish", "content.article.hide",
                     "content.article.restore", "content.article.delete", "content.source.create", "content.source.update",
                     "content.source.fetch", "content.source.delete", "content.settings.update", "content.comment.approve",
                     "content.comment.spam", "content.comment.delete"):
        assert expected in events, (expected, events)
    created = next(e for e in entries if e["event"] == "content.article.create")
    assert created["actor"] == "ed" and created["target"].startswith("article:") and created["details"] == "Audited"
