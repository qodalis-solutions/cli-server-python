"""Content plugin: the host's ``author_avatars`` hook puts the authors' pictures on comments, once per list."""

from __future__ import annotations

import pytest

from qodalis_server_content import ContentCommenter

from .content_helpers import ADMIN, EDITOR, PUBLIC, STORE_KINDS, Clock, build_plugin, client_of


def commenter(request):
    raw = request.headers.get("x-hook")
    if not raw:
        return None
    user_id, name = raw.split("|", 1)
    return ContentCommenter(user_id=user_id, name=name)


def hdr(who: str, name: str) -> dict:
    return {"X-Hook": f"{who}|{name}"}


async def start(kind, hook=None):
    plugin = build_plugin(kind, Clock())
    plugin.service.commenter = commenter
    plugin.service.author_avatars = hook
    return plugin


async def setup(client):
    await client.post(f"{ADMIN}/articles", headers=EDITOR, json={"kind": "article", "title": "Pics", "body": "x", "status": "published"})
    await client.put(f"{ADMIN}/settings", headers=EDITOR, json={"autoApproveUsers": True, "allowGuests": True})
    return f"{PUBLIC}/articles/pics/comments"


@pytest.mark.parametrize("kind", STORE_KINDS)
async def test_urls_on_public_admin_and_posted_guests_null_one_call_per_list(kind):
    calls = []

    async def hook(ids):
        calls.append(list(ids))
        return {"u1": "/avatars/u1.png", "u2": None}

    async with client_of(await start(kind, hook)) as c:
        url = await setup(c)
        posted = await c.post(url, headers=hdr("u1", "Ann"), json={"body": "one"})
        assert posted.status_code == 201 and posted.json()["authorAvatarUrl"] == "/avatars/u1.png"
        await c.post(url, headers=hdr("u1", "Ann"), json={"body": "two"})
        await c.post(url, headers=hdr("u2", "Bob"), json={"body": "three"})
        guest = await c.post(url, json={"body": "four", "authorName": "Gus"})
        assert guest.status_code == 201 and guest.json()["authorAvatarUrl"] is None

        calls.clear()
        items = (await c.get(url)).json()["items"]
        by = {n: [i["authorAvatarUrl"] for i in items if i["authorName"] == n] for n in ("Ann", "Bob")}
        assert by == {"Ann": ["/avatars/u1.png"] * 2, "Bob": [None]}
        assert len(calls) == 1 and sorted(calls[0]) == ["u1", "u2"]

        calls.clear()
        admin = (await c.get(f"{ADMIN}/comments", headers=EDITOR)).json()["items"]
        assert {i["authorName"]: i["authorAvatarUrl"] for i in admin} == {"Ann": "/avatars/u1.png", "Bob": None, "Gus": None}
        assert len(calls) == 1


@pytest.mark.parametrize("kind", STORE_KINDS)
async def test_hook_not_called_without_author_ids(kind):
    calls = []

    def hook(ids):  # sync hooks work too
        calls.append(ids)
        return {}

    async with client_of(await start(kind, hook)) as c:
        url = await setup(c)
        await c.post(url, json={"body": "guest", "authorName": "Gus"})
        assert (await c.get(url)).status_code == 200
        assert (await c.get(f"{ADMIN}/comments", headers=EDITOR)).json()["items"][0]["authorAvatarUrl"] is None
        assert calls == []


@pytest.mark.parametrize("kind", STORE_KINDS)
async def test_raising_hook_answers_200_with_nulls(kind):
    def hook(ids):
        raise RuntimeError("avatar service down")

    async with client_of(await start(kind, hook)) as c:
        url = await setup(c)
        posted = await c.post(url, headers=hdr("u1", "Ann"), json={"body": "hi"})
        assert posted.status_code == 201 and posted.json()["authorAvatarUrl"] is None
        listed = await c.get(url)
        assert listed.status_code == 200 and listed.json()["items"][0]["authorAvatarUrl"] is None
        assert (await c.get(f"{ADMIN}/comments", headers=EDITOR)).status_code == 200


@pytest.mark.parametrize("kind", STORE_KINDS)
async def test_without_a_hook_the_answers_carry_null(kind):
    async with client_of(await start(kind)) as c:
        url = await setup(c)
        await c.post(url, headers=hdr("u1", "Ann"), json={"body": "hi"})
        assert (await c.get(url)).json()["items"][0]["authorAvatarUrl"] is None
        assert (await c.get(f"{ADMIN}/comments", headers=EDITOR)).json()["items"][0]["authorAvatarUrl"] is None
