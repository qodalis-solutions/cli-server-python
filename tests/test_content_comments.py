"""Content plugin: comments and moderation on every store: who may comment, approval rules, word filter, links, honeypot, guest
rate limit, edit window, reports, one-level replies, counts, the moderation queue and the moderator notification."""

from __future__ import annotations

from datetime import timedelta

import pytest

from .content_helpers import ADMIN, EDITOR, PUBLIC, STORE_KINDS, Clock, build_plugin, client_of, editor

READER = editor("something:else", user="reader")
OTHER = editor("something:else", user="other")
MODERATOR = editor("comments:moderate", "content:read", user="mod")


class Notifications:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.resolved: list[str] = []

    def notify(self, notification):
        self.sent.append(notification)
        return notification

    def resolve(self, key):
        self.resolved.append(key)
        return True


@pytest.fixture(params=STORE_KINDS)
async def env(request):
    clock, notes = Clock(), Notifications()
    plugin = build_plugin(request.param, clock, notifications=notes)
    async with client_of(plugin) as client:
        article = (await client.post(f"{ADMIN}/articles", headers=EDITOR, json={
            "kind": "article", "title": "Commented", "body": "x", "status": "published"})).json()
        yield type("Env", (), {"plugin": plugin, "clock": clock, "notes": notes, "c": client, "article": article, "slug": "commented"})


def url(env, suffix=""):
    return f"{PUBLIC}/articles/{env.slug}/comments{suffix}"


async def post(env, body="Nice", headers=READER, **extra):
    return await env.c.post(url(env), headers=headers, json={"body": body, **extra})


async def settings(env, **patch):
    res = await env.c.put(f"{ADMIN}/settings", headers=EDITOR, json=patch)
    assert res.status_code == 200, res.text
    return res.json()


async def count(env):
    return (await env.c.get(f"{ADMIN}/articles/{env.article['id']}", headers=EDITOR)).json()["commentCount"]


async def queue(env, **params):
    res = await env.c.get(f"{ADMIN}/comments", headers=EDITOR, params=params)
    assert res.status_code == 200, res.text
    return res.json()


async def test_settings_defaults_validation_and_update(env):
    current = (await env.c.get(f"{ADMIN}/settings", headers=EDITOR)).json()
    assert current == {"allowGuests": False, "autoApproveUsers": False, "wordFilter": [], "maxLinks": 2, "guestRateLimitPerHour": 5,
                       "editWindowMinutes": 15, "reportThreshold": 3, "defaultCommentsMode": "open"}
    changed = await settings(env, wordFilter=[" casino ", "", "spam"], maxLinks=1)
    assert changed["wordFilter"] == ["casino", "spam"] and changed["maxLinks"] == 1 and changed["editWindowMinutes"] == 15
    assert (await env.c.get(f"{ADMIN}/settings", headers=EDITOR)).json() == changed
    # Unknown settings are ignored, not an error
    assert (await env.c.put(f"{ADMIN}/settings", headers=EDITOR, json={"bogus": 1})).status_code == 200
    for bad_patch in ({"maxLinks": -1}, {"allowGuests": "yes"}, {"defaultCommentsMode": "x"}, {"wordFilter": "a"}):
        assert (await env.c.put(f"{ADMIN}/settings", headers=EDITOR, json=bad_patch)).status_code == 400, bad_patch
    # The default comments mode is the one new articles get
    await settings(env, defaultCommentsMode="closed")
    created = (await env.c.post(f"{ADMIN}/articles", headers=EDITOR, json={"kind": "article", "title": "Closed one"})).json()
    assert created["commentsMode"] == "closed"


async def test_signed_in_user_comment_is_pending_until_moderated_and_counts_track_approved(env):
    res = await post(env, "First!")
    assert res.status_code == 201
    comment = res.json()
    assert comment["status"] == "pending" and comment["authorName"] == "reader" and comment["parentId"] is None
    assert set(comment) == {"id", "parentId", "authorName", "authorAvatarUrl", "body", "createdAt", "editedAt", "status", "mine", "editableUntil"}
    assert await count(env) == 0
    # Others see nothing; the author sees their own pending comment
    assert (await env.c.get(url(env))).json() == {"items": [], "total": 0}
    assert (await env.c.get(url(env), headers=OTHER)).json()["total"] == 0
    own = (await env.c.get(url(env), headers=READER)).json()
    assert own["total"] == 1 and own["items"][0]["status"] == "pending"
    # A moderator was told (one notification per pending comment)
    assert [n["kind"] for n in env.notes.sent] == ["content.comment.pending"]
    assert env.notes.sent[0]["requiredPermission"] == "comments:moderate" and comment["id"] in env.notes.sent[0]["key"]
    q = await queue(env, status="pending")
    assert q["total"] == 1 and q["items"][0]["articleTitle"] == "Commented" and q["items"][0]["body"] == "First!"
    assert (await env.c.post(f"{ADMIN}/comments/bulk", headers=EDITOR, json={"ids": [comment["id"]], "action": "approve"})).json() == {"updated": 1}
    assert await count(env) == 1
    assert env.notes.resolved == [env.notes.sent[0]["key"]]
    public = (await env.c.get(url(env))).json()
    assert public["total"] == 1 and public["items"][0]["status"] == "approved"
    assert (await env.c.post(f"{ADMIN}/comments/bulk", headers=EDITOR, json={"ids": [comment["id"]], "action": "spam"})).json() == {"updated": 1}
    assert await count(env) == 0 and (await env.c.get(url(env))).json()["total"] == 0
    assert (await env.c.post(f"{ADMIN}/comments/bulk", headers=EDITOR, json={"ids": [comment["id"]], "action": "pending"})).json() == {"updated": 1}
    assert (await queue(env, status="spam"))["total"] == 0 and (await queue(env))["total"] == 1


async def test_trusted_authors_are_approved(env):
    # A moderator's comment is approved at once
    res = await post(env, "Staff note", headers=MODERATOR)
    assert res.json()["status"] == "approved" and await count(env) == 1
    # Signed-in users are approved when the setting says so
    await settings(env, autoApproveUsers=True)
    assert (await post(env, "Regular", headers=READER)).json()["status"] == "approved"
    assert await count(env) == 2


async def test_word_filter_and_link_limit_force_pending(env):
    await settings(env, autoApproveUsers=True, wordFilter=["Casino", "free money"], maxLinks=2)
    assert (await post(env, "I love casino games")).json()["status"] == "pending"
    assert (await post(env, "Get FREE MONEY now")).json()["status"] == "pending"
    assert (await post(env, "casinos are fine")).json()["status"] == "approved"  # whole words
    assert (await post(env, "see https://a.example and www.b.example")).json()["status"] == "approved"
    assert (await post(env, "https://a.example http://b.example www.c.example")).json()["status"] == "pending"
    # Even a moderator is held back by the filter
    assert (await post(env, "casino", headers=MODERATOR)).json()["status"] == "pending"


async def test_guests_need_the_setting_a_name_and_are_rate_limited(env):
    anon = await env.c.post(url(env), json={"body": "hi"})
    assert anon.status_code == 401
    await settings(env, allowGuests=True, guestRateLimitPerHour=2)
    assert (await env.c.post(url(env), json={"body": "hi"})).json()["field"] == "authorName"
    assert (await env.c.post(url(env), json={"body": "hi", "authorName": "Ann", "authorEmail": "nope"})).json()["field"] == "authorEmail"
    ok = await env.c.post(url(env), json={"body": "hi", "authorName": "Ann", "authorEmail": "ann@example.com"})
    assert ok.status_code == 201 and ok.json()["authorName"] == "Ann" and ok.json()["status"] == "pending"
    assert "authorEmail" not in ok.json() and "ip" not in ok.json()
    assert (await env.c.post(url(env), json={"body": "again", "authorName": "Ann"})).status_code == 201
    limited = await env.c.post(url(env), json={"body": "third", "authorName": "Ann"})
    assert limited.status_code == 429
    env.clock.advance(minutes=61)
    assert (await env.c.post(url(env), json={"body": "later", "authorName": "Ann"})).status_code == 201
    stored = (await queue(env, status="pending"))["items"]
    assert {c["authorEmail"] for c in stored} == {"ann@example.com", None}
    # The address is never kept in clear
    assert all("ip" not in c for c in stored)


async def test_honeypot_answers_201_but_stores_spam(env):
    res = await post(env, "buy pills", website="http://spam.example")
    assert res.status_code == 201 and res.json()["status"] == "pending"
    assert (await queue(env, status="spam"))["total"] == 1 and (await queue(env, status="pending"))["total"] == 0
    assert env.notes.sent == [] and (await env.c.get(url(env), headers=READER)).json()["total"] == 0


async def test_body_rules_and_comment_modes(env):
    assert (await post(env, "")).status_code == 400
    assert (await post(env, "x" * 5001)).status_code == 400
    assert (await post(env, "x" * 5000)).status_code == 201
    await env.c.put(f"{ADMIN}/articles/{env.article['id']}", headers=EDITOR, json={"commentsMode": "closed"})
    assert (await post(env, "late")).status_code == 403
    assert (await env.c.get(url(env))).status_code == 200  # still readable
    await env.c.put(f"{ADMIN}/articles/{env.article['id']}", headers=EDITOR, json={"commentsMode": "hidden"})
    assert (await post(env, "late")).status_code == 404 and (await env.c.get(url(env))).status_code == 404
    assert (await env.c.post(f"{PUBLIC}/articles/missing/comments", headers=READER, json={"body": "x"})).status_code == 404


async def test_replies_are_one_level_deep_on_the_same_article(env):
    await settings(env, autoApproveUsers=True)
    top = (await post(env, "top")).json()
    reply = await post(env, "reply", parentId=top["id"])
    assert reply.status_code == 201 and reply.json()["parentId"] == top["id"]
    deeper = await post(env, "deeper", parentId=reply.json()["id"])
    assert deeper.status_code == 400 and deeper.json()["field"] == "parentId"
    assert (await post(env, "x", parentId="unknown")).status_code == 400
    other = (await env.c.post(f"{ADMIN}/articles", headers=EDITOR, json={
        "kind": "article", "title": "Other article", "status": "published"})).json()
    cross = await env.c.post(f"{PUBLIC}/articles/{other['slug']}/comments", headers=READER, json={"body": "x", "parentId": top["id"]})
    assert cross.status_code == 400
    # A pending comment cannot be replied to
    await settings(env, autoApproveUsers=False)
    pending = (await post(env, "held")).json()
    assert (await post(env, "x", parentId=pending["id"])).status_code == 400
    tree = (await env.c.get(url(env))).json()
    assert [(c["body"], c["parentId"]) for c in tree["items"]] == [("top", None), ("reply", top["id"])]


async def test_author_can_edit_and_delete_within_the_window_only(env):
    await settings(env, autoApproveUsers=True)
    c = (await post(env, "typo")).json()
    assert await count(env) == 1
    edited = await env.c.patch(f"{PUBLIC}/comments/{c['id']}", headers=READER, json={"body": "fixed"})
    assert edited.status_code == 200 and edited.json()["body"] == "fixed" and edited.json()["editedAt"] is not None
    assert (await env.c.patch(f"{PUBLIC}/comments/{c['id']}", headers=READER, json={"body": ""})).status_code == 400
    assert (await env.c.patch(f"{PUBLIC}/comments/{c['id']}", headers=OTHER, json={"body": "hijack"})).status_code == 403
    assert (await env.c.patch(f"{PUBLIC}/comments/{c['id']}", json={"body": "anon"})).status_code == 401
    env.clock.advance(minutes=14)
    assert (await env.c.patch(f"{PUBLIC}/comments/{c['id']}", headers=READER, json={"body": "still ok"})).status_code == 200
    env.clock.advance(minutes=2)
    assert (await env.c.patch(f"{PUBLIC}/comments/{c['id']}", headers=READER, json={"body": "too late"})).status_code == 403
    assert (await env.c.delete(f"{PUBLIC}/comments/{c['id']}", headers=READER)).status_code == 403
    fresh = (await post(env, "to delete")).json()
    assert await count(env) == 2
    assert (await env.c.delete(f"{PUBLIC}/comments/{fresh['id']}", headers=READER)).status_code == 204
    assert await count(env) == 1
    assert (await env.c.delete(f"{PUBLIC}/comments/{fresh['id']}", headers=READER)).status_code == 404
    kept = await queue(env, status="deleted")
    assert kept["total"] == 1 and kept["items"][0]["id"] == fresh["id"]  # kept for counts and the audit log


async def test_reports_increment_and_send_a_comment_back_to_pending_at_the_threshold(env):
    await settings(env, autoApproveUsers=True, reportThreshold=3)
    c = (await post(env, "borderline")).json()
    assert await count(env) == 1
    for n, (who, reason) in enumerate([("r1", "rude"), ("r2", "spam"), ("r3", "off topic")], 1):
        res = await env.c.post(f"{PUBLIC}/comments/{c['id']}/report", headers=editor("x:y", user=who), json={"reason": reason})
        assert res.status_code == 204
        item = (await queue(env, articleId=env.article["id"]))["items"][0]
        assert item["reportCount"] == n and len(item["reports"]) == n
    assert item["status"] == "pending" and await count(env) == 0
    assert [r["reason"] for r in item["reports"]] == ["rude", "spam", "off topic"]
    assert (await env.c.post(f"{PUBLIC}/comments/{c['id']}/report", json={"reason": "x"})).status_code == 404  # no longer visible
    assert any(n["kind"] == "content.comment.pending" for n in env.notes.sent)
    # Approving clears the reports' weight
    await env.c.post(f"{ADMIN}/comments/bulk", headers=EDITOR, json={"ids": [c["id"]], "action": "approve"})
    assert (await queue(env, articleId=env.article["id"]))["items"][0]["reportCount"] == 0


async def test_a_reporter_counts_once_and_reports_are_rate_limited_per_address(env):
    await settings(env, autoApproveUsers=True, reportThreshold=0, guestRateLimitPerHour=2, allowGuests=True)
    first, second, third = [(await post(env, f"c{n}")).json() for n in range(3)]

    async def report(comment, headers=None, reason="rude"):
        return await env.c.post(f"{PUBLIC}/comments/{comment['id']}/report", headers=headers, json={"reason": reason})

    async def reports_of(comment):
        items = (await queue(env, articleId=env.article["id"]))["items"]
        return next(i for i in items if i["id"] == comment["id"])["reportCount"]

    # The same signed-in user again: 204, nothing changes
    assert (await report(first, editor("x:y", user="r1"))).status_code == 204
    assert (await report(first, editor("x:y", user="r1"), "again")).status_code == 204
    assert await reports_of(first) == 1
    # An anonymous reporter is the hashed address: once per comment
    assert (await report(first)).status_code == 204 and (await report(first)).status_code == 204
    assert await reports_of(first) == 2
    # The address is limited like guest comments (2 per hour here)
    assert (await report(second)).status_code == 204
    assert (await report(third)).status_code == 429
    assert await reports_of(third) == 0
    env.clock.advance(minutes=61)
    assert (await report(third)).status_code == 204
    assert (await report(first, headers=None, reason="x")).status_code == 204 and await reports_of(first) == 2


async def test_comment_report_back_to_pending_is_audited():
    entries: list = []

    async def audit(entry):
        entries.append(entry["event"])

    plugin = build_plugin("memory", Clock(), audit=audit)
    async with client_of(plugin) as c:
        a = (await c.post(f"{ADMIN}/articles", headers=EDITOR, json={"kind": "article", "title": "Aud", "status": "published"})).json()
        await c.put(f"{ADMIN}/settings", headers=EDITOR, json={"autoApproveUsers": True, "reportThreshold": 1})
        m = (await c.post(f"{PUBLIC}/articles/{a['slug']}/comments", headers=READER, json={"body": "x"})).json()
        await c.post(f"{PUBLIC}/comments/{m['id']}/report", headers=OTHER, json={"reason": "bad"})
        await c.delete(f"{PUBLIC}/comments/{m['id']}", headers=READER)
    assert "content.comment.reported" in entries and "content.comment.delete" in entries


async def test_admin_comment_sort_newest_or_reported(env):
    await settings(env, autoApproveUsers=True, reportThreshold=0)
    one = (await post(env, "one")).json()
    env.clock.advance(minutes=1)
    two = (await post(env, "two")).json()
    env.clock.advance(minutes=1)
    three = (await post(env, "three")).json()
    for who in ("a", "b"):
        await env.c.post(f"{PUBLIC}/comments/{two['id']}/report", headers=editor("x:y", user=who), json={"reason": "r"})
    await env.c.post(f"{PUBLIC}/comments/{one['id']}/report", headers=editor("x:y", user="a"), json={"reason": "r"})
    newest = [c["id"] for c in (await queue(env))["items"]]
    assert newest == [three["id"], two["id"], one["id"]] == [c["id"] for c in (await queue(env, sort="newest"))["items"]]
    assert [c["id"] for c in (await queue(env, sort="reported"))["items"]] == [two["id"], one["id"], three["id"]]
    assert (await env.c.get(f"{ADMIN}/comments", headers=EDITOR, params={"sort": "oldest"})).status_code == 400


async def test_moderation_queue_orders_pending_first_and_pages(env):
    await settings(env, autoApproveUsers=True)
    approved = (await post(env, "approved one")).json()
    env.clock.advance(minutes=1)
    await settings(env, autoApproveUsers=False)
    pending = (await post(env, "pending one")).json()
    items = (await queue(env))["items"]
    assert [i["id"] for i in items] == [pending["id"], approved["id"]]
    page = await queue(env, size=1, page=2)
    assert page["total"] == 2 and [i["id"] for i in page["items"]] == [approved["id"]]
    assert (await env.c.get(f"{ADMIN}/comments", headers=EDITOR, params={"status": "bogus"})).status_code == 400
    assert (await env.c.post(f"{ADMIN}/comments/bulk", headers=EDITOR, json={"ids": ["x"], "action": "nope"})).status_code == 400


async def test_deleting_an_article_removes_its_comments(env):
    c = (await post(env, "bye")).json()
    assert (await env.c.delete(f"{ADMIN}/articles/{env.article['id']}", headers=EDITOR)).status_code == 204
    assert (await queue(env))["total"] == 0
    assert c["id"]


async def test_guests_cannot_edit_delete_or_report_without_allow_guests(env):
    await settings(env, autoApproveUsers=True)
    c = (await post(env, "mine")).json()
    assert (await env.c.patch(f"{PUBLIC}/comments/{c['id']}", json={"body": "x"})).status_code == 401
    assert (await env.c.delete(f"{PUBLIC}/comments/{c['id']}")).status_code == 401
    assert (await env.c.post(f"{PUBLIC}/comments/{c['id']}/report", json={"reason": "r"})).status_code == 401
    assert (await env.c.post(f"{PUBLIC}/comments/{c['id']}/report", headers=OTHER, json={"reason": "r"})).status_code == 204
    await settings(env, allowGuests=True)
    assert (await env.c.post(f"{PUBLIC}/comments/{c['id']}/report", json={"reason": "r"})).status_code == 204
    # Editing and deleting stay for the signed-in author even with guests allowed
    assert (await env.c.patch(f"{PUBLIC}/comments/{c['id']}", json={"body": "x"})).status_code == 401


async def test_own_pending_comments_for_an_identified_caller_are_not_cached(env):
    await post(env, "pending one")
    mine = await env.c.get(url(env), headers=READER)
    assert mine.json()["total"] == 1 and mine.headers["cache-control"] == "private, no-store" and "etag" not in mine.headers
    anon = await env.c.get(url(env))
    assert anon.json()["total"] == 0 and anon.headers["cache-control"] == "public, max-age=60"


async def test_deleting_own_comment_is_audited_by_author():
    entries: list = []

    async def audit(entry):
        entries.append(entry)

    plugin = build_plugin("memory", Clock(), audit=audit)
    async with client_of(plugin) as c:
        a = (await c.post(f"{ADMIN}/articles", headers=EDITOR, json={"kind": "article", "title": "Aud2", "status": "published"})).json()
        m = (await c.post(f"{PUBLIC}/articles/{a['slug']}/comments", headers=READER, json={"body": "x"})).json()
        await c.delete(f"{PUBLIC}/comments/{m['id']}", headers=READER)
        await c.post(f"{ADMIN}/comments/bulk", headers=EDITOR, json={"ids": [m["id"]], "action": "pending"})
    deleted = next(e for e in entries if e["event"] == "content.comment.delete")
    assert deleted["details"] == "byAuthor" and deleted["properties"] == {"byAuthor": True} and deleted["actor"] == "reader"
    assert "content.comment.pending" in [e["event"] for e in entries]


# -- error codes and own comments (spec 2026-12-16) -------------------------------------------------------------------

def code_of(res, status, code):
    assert res.status_code == status, res.text
    assert res.json()["code"] == code, res.text
    assert res.json()["error"]


async def test_every_public_error_row_has_its_code(env):
    # article not found
    code_of(await env.c.get(f"{PUBLIC}/articles/missing/comments"), 404, "article_not_found")
    code_of(await env.c.post(f"{PUBLIC}/articles/missing/comments", headers=READER, json={"body": "x"}), 404, "article_not_found")
    code_of(await env.c.get(f"{PUBLIC}/articles/missing"), 404, "article_not_found")
    # not signed in
    code_of(await env.c.post(url(env), json={"body": "hi"}), 401, "sign_in_required")
    code_of(await env.c.patch(f"{PUBLIC}/comments/nope", json={"body": "x"}), 404, "comment_not_found")
    # body, author name and email
    code_of(await post(env, ""), 400, "comment_body_invalid")
    code_of(await post(env, "x" * 5001), 400, "comment_body_invalid")
    await settings(env, allowGuests=True, guestRateLimitPerHour=1, autoApproveUsers=True)
    code_of(await env.c.post(url(env), json={"body": "hi"}), 400, "author_name_invalid")
    code_of(await env.c.post(url(env), json={"body": "hi", "authorName": "Ann", "authorEmail": "nope"}), 400, "author_email_invalid")
    # parent
    code_of(await post(env, "x", parentId="unknown"), 400, "parent_invalid")
    # comment rate limit
    assert (await env.c.post(url(env), json={"body": "hi", "authorName": "Ann"})).status_code == 201
    code_of(await env.c.post(url(env), json={"body": "again", "authorName": "Ann"}), 429, "comment_rate_limited")
    # any other validation error
    code_of(await env.c.get(url(env), headers=READER, params={"size": 0}), 400, "invalid")
    # edit, delete and report
    mine = (await post(env, "mine")).json()
    code_of(await env.c.patch(f"{PUBLIC}/comments/{mine['id']}", headers=OTHER, json={"body": "x"}), 403, "not_comment_author")
    code_of(await env.c.patch(f"{PUBLIC}/comments/{mine['id']}", json={"body": "x"}), 401, "sign_in_required")
    code_of(await env.c.patch(f"{PUBLIC}/comments/{mine['id']}", headers=READER, json={"body": ""}), 400, "comment_body_invalid")
    code_of(await env.c.post(f"{PUBLIC}/comments/{mine['id']}/report", headers=OTHER, json={"reason": ""}), 400, "report_reason_invalid")
    code_of(await env.c.post(f"{PUBLIC}/comments/{mine['id']}/report", headers=OTHER, json={"reason": "r" * 501}), 400, "report_reason_invalid")
    code_of(await env.c.post(f"{PUBLIC}/comments/unknown/report", headers=OTHER, json={"reason": "r"}), 404, "comment_not_found")
    code_of(await env.c.delete(f"{PUBLIC}/comments/unknown", headers=READER), 404, "comment_not_found")
    env.clock.advance(minutes=16)
    code_of(await env.c.patch(f"{PUBLIC}/comments/{mine['id']}", headers=READER, json={"body": "late"}), 403, "edit_window_over")
    code_of(await env.c.delete(f"{PUBLIC}/comments/{mine['id']}", headers=READER), 403, "edit_window_over")


async def test_comment_mode_codes_and_report_rules(env):
    await env.c.put(f"{ADMIN}/articles/{env.article['id']}", headers=EDITOR, json={"commentsMode": "closed"})
    code_of(await post(env, "late"), 403, "comments_closed")
    await env.c.put(f"{ADMIN}/articles/{env.article['id']}", headers=EDITOR, json={"commentsMode": "hidden"})
    code_of(await post(env, "late"), 404, "comments_unavailable")
    code_of(await env.c.get(url(env)), 404, "comments_unavailable")


async def test_report_codes_sign_in_and_rate_limit(env):
    await settings(env, autoApproveUsers=True, guestRateLimitPerHour=1, reportThreshold=0)
    first, second = (await post(env, "a")).json(), (await post(env, "b")).json()
    code_of(await env.c.post(f"{PUBLIC}/comments/{first['id']}/report", json={"reason": "r"}), 401, "sign_in_required")
    await settings(env, allowGuests=True)
    assert (await env.c.post(f"{PUBLIC}/comments/{first['id']}/report", json={"reason": "r"})).status_code == 204
    code_of(await env.c.post(f"{PUBLIC}/comments/{second['id']}/report", json={"reason": "r"}), 429, "report_rate_limited")


async def test_admin_errors_carry_codes_too(env):
    code_of(await env.c.get(f"{ADMIN}/comments", headers=EDITOR, params={"status": "bogus"}), 400, "invalid")
    code_of(await env.c.get(f"{ADMIN}/articles/missing", headers=EDITOR), 404, "not_found")
    code_of(await env.c.put(f"{ADMIN}/settings", headers=EDITOR, json={"maxLinks": -1}), 400, "invalid")


async def test_mine_and_editable_until_for_author_other_user_guest_and_window_off(env):
    await settings(env, autoApproveUsers=True, allowGuests=True)
    created = await post(env, "mine")
    c = created.json()
    assert created.status_code == 201 and c["mine"] is True and "authorUserId" not in c
    expected = (env.clock.now() + timedelta(minutes=15)).strftime("%Y-%m-%dT%H:%M:%S.") + "000Z"
    assert c["editableUntil"] == expected

    def only(res):
        return next(i for i in res.json()["items"] if i["id"] == c["id"])

    as_author = only(await env.c.get(url(env), headers=READER))
    assert as_author["mine"] is True and as_author["editableUntil"] == expected
    as_other = only(await env.c.get(url(env), headers=OTHER))
    assert as_other["mine"] is False and as_other["editableUntil"] is None
    as_guest = only(await env.c.get(url(env)))
    assert as_guest["mine"] is False and as_guest["editableUntil"] is None and "mine" in as_guest
    edited = await env.c.patch(f"{PUBLIC}/comments/{c['id']}", headers=READER, json={"body": "fixed"})
    assert edited.json()["mine"] is True and edited.json()["editableUntil"] == expected
    # A date in the past is still returned
    env.clock.advance(minutes=60)
    assert only(await env.c.get(url(env), headers=READER))["editableUntil"] == expected
    # A guest's own comment is never "mine"
    guest = await env.c.post(url(env), json={"body": "hi", "authorName": "Ann"})
    assert guest.json()["mine"] is False and guest.json()["editableUntil"] is None
    # Editing off: mine, but no date
    await settings(env, editWindowMinutes=0)
    off = only(await env.c.get(url(env), headers=READER))
    assert off["mine"] is True and off["editableUntil"] is None
