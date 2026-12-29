"""Content plugin: the host's ``commenter`` hook identifies who comments on the public routes (never the CLI principal)."""

from __future__ import annotations

import pytest

from qodalis_server_content import QdContentBuilder, ContentCommenter, MemoryContentStore

from .content_helpers import ADMIN, EDITOR, PUBLIC, STORE_KINDS, Clock, build_plugin, client_of, editor

CLI_USER = editor("something:else", user="cliuser")


def hook_header(who: str, name: str = None) -> dict:
    return {"X-Hook": f"{who}|{name if name is not None else who.title()}"}


def commenter(request):
    raw = request.headers.get("x-hook")
    if raw == "boom":
        raise RuntimeError("boom")
    if not raw:
        return None
    user_id, name = raw.split("|", 1)
    return ContentCommenter(user_id=user_id, name=name)


async def async_commenter(request):
    return commenter(request)


@pytest.fixture(params=STORE_KINDS)
async def env(request):
    plugin = build_plugin(request.param, Clock())
    plugin.service.commenter = commenter
    async with client_of(plugin) as client:
        await client.post(f"{ADMIN}/articles", headers=EDITOR, json={"kind": "article", "title": "Commented", "body": "x", "status": "published"})
        await client.put(f"{ADMIN}/settings", headers=EDITOR, json={"autoApproveUsers": True})
        yield type("Env", (), {"plugin": plugin, "c": client, "url": f"{PUBLIC}/articles/commented/comments"})


async def post(env, who="ann", name=None, body="Hello"):
    return await env.c.post(env.url, headers=hook_header(who, name), json={"body": body})


async def test_hook_user_posts_with_the_hook_name_and_mine_is_per_hook_user(env):
    res = await post(env, "ann", "  Ann Lee  ")
    assert res.status_code == 201
    comment = res.json()
    assert comment["authorName"] == "Ann Lee" and comment["mine"] is True and comment["status"] == "approved"
    mine = (await env.c.get(env.url, headers=hook_header("ann"))).json()["items"][0]
    other = (await env.c.get(env.url, headers=hook_header("bob"))).json()["items"][0]
    assert mine["mine"] is True and other["mine"] is False
    assert (await env.c.get(env.url)).json()["items"][0]["mine"] is False
    assert "private" in (await env.c.get(env.url, headers=hook_header("ann"))).headers["cache-control"]


async def test_name_is_cut_to_80_and_an_empty_name_is_refused(env):
    assert (await post(env, "ann", "x" * 120)).json()["authorName"] == "x" * 80
    refused = await post(env, "ann", "   ")
    assert refused.status_code == 400 and refused.json()["code"] == "invalid"


async def test_edit_delete_own_not_anothers(env):
    c = (await post(env, "ann")).json()
    url = f"{PUBLIC}/comments/{c['id']}"
    other = await env.c.patch(url, headers=hook_header("bob"), json={"body": "hijack"})
    assert other.status_code == 403 and other.json()["code"] == "not_comment_author"
    assert (await env.c.delete(url, headers=hook_header("bob"))).status_code == 403
    edited = await env.c.patch(url, headers=hook_header("ann"), json={"body": "fixed"})
    assert edited.status_code == 200 and edited.json()["body"] == "fixed"
    assert (await env.c.delete(url, headers=hook_header("ann"))).status_code == 204


async def test_report_is_deduplicated_per_hook_user(env):
    c = (await post(env, "ann")).json()
    url = f"{PUBLIC}/comments/{c['id']}/report"
    for who in ("bob", "bob", "cy"):
        assert (await env.c.post(url, headers=hook_header(who), json={"reason": "rude"})).status_code == 204
    item = (await env.c.get(f"{ADMIN}/comments", headers=EDITOR)).json()["items"][0]
    assert item["reportCount"] == 2


async def test_null_hook_is_signed_out_and_the_cli_principal_is_ignored(env):
    res = await env.c.post(env.url, json={"body": "x"})
    assert res.status_code == 401 and res.json()["code"] == "sign_in_required"
    res = await env.c.post(env.url, headers=CLI_USER, json={"body": "x"})
    assert res.status_code == 401 and res.json()["code"] == "sign_in_required"


async def test_hook_exception_answers_500(env):
    res = await env.c.post(env.url, headers={"X-Hook": "boom"}, json={"body": "x"})
    assert res.status_code == 500 and res.json()["code"] == "internal_error"
    assert (await env.c.get(env.url, headers={"X-Hook": "boom"})).status_code == 500


async def test_async_hook_through_the_builder():
    plugin = QdContentBuilder().use_store(MemoryContentStore()).commenter(async_commenter).build()
    assert plugin.service.commenter is async_commenter
    async with client_of(plugin) as client:
        await client.post(f"{ADMIN}/articles", headers=EDITOR, json={"kind": "article", "title": "A", "body": "x", "status": "published"})
        await client.put(f"{ADMIN}/settings", headers=EDITOR, json={"autoApproveUsers": True})
        res = await client.post(f"{PUBLIC}/articles/a/comments", headers=hook_header("ann"), json={"body": "hi"})
        assert res.status_code == 201 and res.json()["authorName"] == "Ann"
