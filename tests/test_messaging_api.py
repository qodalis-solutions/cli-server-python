"""The messaging HTTP API: every route's permission, masking, status codes, templates (override, reset, fallback, syntax errors with
position), preview and test send, providers, suppressions, the capture inbox, and the anonymous webhook and unsubscribe routes."""

from __future__ import annotations

import pytest

from qodalis_server_messaging import ProviderWebhookEvent, TemplateDefault

from .messaging_helpers import (ADMIN, ADMINISTRATOR, KINDS, MANAGER, PUBLIC, READER, SENDER, Clock, FakeProvider, build, client_of,
                                secret_type, started, user)

MAIL = {"channel": "email", "to": ["jane@example.com"], "subject": "Hi", "text": "hello"}
WELCOME = TemplateDefault("welcome", "email", "Hi {{ name }}, rate {{ rate | number:2 }}", subject="Welcome {{ name | upper }}",
                          html="<p>Hi {{ name }}</p>")


@pytest.fixture(params=KINDS)
async def env(request):
    provider = FakeProvider()
    plugin = build(request.param, Clock(), provider, secret="s3cret", public_url="https://api.example.com", add_template=WELCOME)
    plugin.service.register_provider_type(secret_type())
    await plugin.start()
    async with client_of(plugin, headers=ADMINISTRATOR) as client:
        yield type("Env", (), {"plugin": plugin, "service": plugin.service, "provider": provider, "c": client})


async def test_every_route_checks_its_permission(env):
    sid = (await env.c.post(f"{ADMIN}/send", json=MAIL)).json()["id"]
    routes = [
        ("POST", "/send", "messaging:send", MAIL), ("GET", "/messages", "messaging:read", None), ("GET", f"/messages/{sid}", "messaging:read", None),
        ("POST", f"/messages/{sid}/retry", "messaging:manage", None), ("POST", f"/messages/{sid}/cancel", "messaging:manage", None),
        ("GET", "/stats", "messaging:read", None), ("GET", "/templates", "messaging:manage", None),
        ("GET", "/templates/welcome/email/en", "messaging:manage", None),
        ("PUT", "/templates/x/email/en", "messaging:manage", {"text": "t"}), ("DELETE", "/templates/x/email/en", "messaging:manage", None),
        ("POST", "/templates/preview", "messaging:manage", {"key": "welcome", "channel": "email", "language": "en", "data": {}}),
        ("POST", "/templates/test", "messaging:manage", {"key": "welcome", "channel": "email", "to": "a@e.com", "data": {}}),
        ("GET", "/providers", "messaging:admin", None), ("POST", "/providers", "messaging:admin", {"id": "p", "type": "console"}),
        ("PUT", "/providers/p", "messaging:admin", {"priority": 1}), ("DELETE", "/providers/p", "messaging:admin", None),
        ("POST", "/providers/fake/test", "messaging:admin", None),
        ("GET", "/suppressions", "messaging:admin", None), ("POST", "/suppressions", "messaging:admin", {"channel": "email", "address": "z@e.com"}),
        ("DELETE", "/suppressions/email/z@e.com", "messaging:admin", None),
        ("GET", "/capture", "messaging:read", None), ("DELETE", "/capture", "messaging:manage", None),
    ]
    perms = ("messaging:send", "messaging:read", "messaging:manage", "messaging:admin")
    for method, path, needed, body in routes:
        anon = await env.c.request(method, f"{ADMIN}{path}", json=body, headers={"X-User": "", "X-Perms": ""})
        assert anon.status_code == 401, (method, path)
        others = [user(*[p for p in perms if p != needed], name="o")]  # everything but the one it needs
        for headers in others:
            res = await env.c.request(method, f"{ADMIN}{path}", json=body, headers=headers)
            assert res.status_code == 403, (method, path, res.status_code)
        allowed = await env.c.request(method, f"{ADMIN}{path}", json=body, headers=user(needed, name="one"))
        assert allowed.status_code not in (401, 403), (method, path, allowed.status_code, allowed.text)


async def test_send_answers_202_and_the_log_shows_it_masked_or_in_full(env):
    res = await env.c.post(f"{ADMIN}/send", json=MAIL)
    assert res.status_code == 202 and res.json()["status"] == "queued" and res.json()["ids"] == [res.json()["id"]]
    await env.service.tick()
    reader = await env.c.get(f"{ADMIN}/messages", headers=READER)
    item = reader.json()["items"][0]
    assert reader.json()["total"] == 1 and item["to"] == ["j***@example.com"] and item["text"] is None and item["status"] == "sent"
    manager = await env.c.get(f"{ADMIN}/messages/{res.json()['id']}", headers=MANAGER)
    body = manager.json()
    assert body["to"] == ["jane@example.com"] and body["rendered"] == {"subject": "Hi", "text": "hello", "html": None}
    assert [e["status"] for e in body["events"]][-1] == "sent" and set(body) >= {"id", "channel", "to", "userId", "subject", "text", "html", "template",
        "data", "language", "category", "tags", "priority", "sendAt", "idempotencyKey", "provider", "providerMessageId", "status", "attempts",
        "nextAttemptAt", "error", "createdAt", "updatedAt", "createdBy", "events", "rendered"}
    assert (await env.c.get(f"{ADMIN}/messages/NOPE")).status_code == 404
    assert (await env.c.get(f"{ADMIN}/messages", params={"status": "bogus"})).status_code == 400
    bad = await env.c.post(f"{ADMIN}/send", json={**MAIL, "to": []})
    assert bad.status_code == 400 and bad.json()["field"] == "to"
    assert (await env.c.post(f"{ADMIN}/send", content=b"{nope", headers={"content-type": "application/json"})).status_code == 400
    stats = (await env.c.get(f"{ADMIN}/stats")).json()
    assert stats["byStatus"] == {"sent": 1} and stats["byProvider"][0]["provider"] == "fake" and "since" in stats


async def test_retry_and_cancel_follow_the_state_rules(env):
    queued = (await env.c.post(f"{ADMIN}/send", json=MAIL)).json()["id"]
    assert (await env.c.post(f"{ADMIN}/messages/{queued}/retry")).status_code == 409
    cancelled = (await env.c.post(f"{ADMIN}/messages/{queued}/cancel")).json()
    assert cancelled["id"] == queued and cancelled["status"] == "cancelled" and cancelled["to"] == ["jane@example.com"]  # the message
    assert (await env.c.post(f"{ADMIN}/messages/{queued}/cancel")).status_code == 409
    assert (await env.c.post(f"{ADMIN}/messages/NOPE/cancel")).status_code == 404
    env.provider.script.append(__import__("tests.messaging_helpers", fromlist=["permanent"]).permanent("no"))
    failed = (await env.c.post(f"{ADMIN}/send", json={**MAIL, "to": ["x@example.com"]})).json()["id"]
    await env.service.tick()
    retried = (await env.c.post(f"{ADMIN}/messages/{failed}/retry")).json()
    assert retried["id"] == failed and retried["status"] == "queued" and "subject" in retried
    await env.service.tick()
    assert (await env.c.get(f"{ADMIN}/messages/{failed}")).json()["status"] == "sent"


async def test_templates_defaults_overrides_versions_fallback_and_reset(env):
    listed = (await env.c.get(f"{ADMIN}/templates")).json()["items"]
    assert [(t["key"], t["channel"], t["language"], t["version"], t["isDefault"], t["updatedAt"]) for t in listed] == [("welcome", "email", "en", 1, True, None)]
    got = (await env.c.get(f"{ADMIN}/templates/welcome/email/en")).json()
    assert set(got) == {"key", "language", "channel", "subject", "text", "html", "version", "updatedAt", "updatedBy", "isDefault"}
    saved = await env.c.put(f"{ADMIN}/templates/welcome/email/en", json={"subject": "Override {{ name }}", "text": "Dear {{ name }}"})
    assert saved.status_code == 200 and saved.json()["version"] == 2 and saved.json()["isDefault"] is False and saved.json()["updatedBy"] == "ed"
    assert (await env.c.put(f"{ADMIN}/templates/welcome/email/en", json={"subject": "S", "text": "Dear {{ name }} v3"})).json()["version"] == 3
    # The override wins in a send; a language without its own falls back to the base language, then en
    await env.c.put(f"{ADMIN}/templates/welcome/email/pt", json={"subject": "Olá {{ name }}", "text": "Caro {{ name }}"})
    for language, expected in (("pt-BR", "Caro Ana"), ("pt", "Caro Ana"), ("fr", "Dear Ana v3"), ("en", "Dear Ana v3")):
        res = await env.c.post(f"{ADMIN}/send", json={"channel": "email", "to": [f"{language}@e.com"], "template": "welcome", "language": language, "data": {"name": "Ana"}})
        assert res.status_code == 202, res.text
        assert (await env.c.get(f"{ADMIN}/messages/{res.json()['id']}")).json()["text"] == expected, language
    assert (await env.c.delete(f"{ADMIN}/templates/welcome/email/en")).status_code == 204
    assert (await env.c.get(f"{ADMIN}/templates/welcome/email/en")).json()["isDefault"] is True
    assert (await env.c.delete(f"{ADMIN}/templates/welcome/email/en")).status_code == 404
    assert (await env.c.get(f"{ADMIN}/templates/nothing/email/en")).status_code == 404
    assert (await env.c.get(f"{ADMIN}/templates/welcome/fax/en")).status_code == 400


async def test_template_syntax_errors_name_the_field_position_line_and_column(env):
    res = await env.c.put(f"{ADMIN}/templates/bad/email/en", json={"subject": "ok", "text": "line one\nline {{ two | shout }}"})
    body = res.json()
    assert res.status_code == 400 and body["field"] == "text" and body["position"] == 14 and body["line"] == 2 and body["column"] == 6
    assert "shout" in body["error"] or "filter" in body["error"]
    sub = (await env.c.put(f"{ADMIN}/templates/bad/email/en", json={"subject": "{{#if a}}x", "text": "ok"})).json()
    assert sub["field"] == "subject" and sub["position"] == 0
    htm = (await env.c.put(f"{ADMIN}/templates/bad/email/en", json={"text": "ok", "html": "<p>{{ name"})).json()
    assert htm["field"] == "html" and htm["position"] == 3
    for body_ in ({}, {"text": "  "}, {"text": "x" * 100_001}):
        assert (await env.c.put(f"{ADMIN}/templates/bad/email/en", json=body_)).status_code == 400
    assert (await env.c.put(f"{ADMIN}/templates/bad key!/email/en", json={"text": "t"})).status_code == 400
    assert (await env.c.put(f"{ADMIN}/templates/k/email/english!", json={"text": "t"})).status_code == 400
    assert (await env.c.get(f"{ADMIN}/templates/bad/email/en")).status_code == 404  # nothing was saved


async def test_preview_uses_the_stored_template_or_unsaved_source_and_test_send_sends_it(env):
    stored = (await env.c.post(f"{ADMIN}/templates/preview", json={"key": "welcome", "channel": "email", "language": "en", "data": {"name": "ana", "rate": 4.987}})).json()
    assert stored == {"subject": "Welcome ANA", "text": "Hi ana, rate 4.99", "html": "<p>Hi ana</p>"}
    unsaved = (await env.c.post(f"{ADMIN}/templates/preview", json={"source": {"text": "{{ a }}", "html": "<b>{{ a }}</b>"}, "key": "welcome",
                                                                    "channel": "email", "data": {"a": "<x>"}})).json()
    assert unsaved == {"subject": None, "text": "<x>", "html": "<b>&lt;x&gt;</b>"}
    assert (await env.c.post(f"{ADMIN}/templates/preview", json={"source": {"text": "{{#each"}})).status_code == 400
    assert (await env.c.post(f"{ADMIN}/templates/preview", json={"key": "missing", "channel": "email"})).status_code == 404
    sent = await env.c.post(f"{ADMIN}/templates/test", json={"key": "welcome", "channel": "email", "language": "en", "data": {"name": "Ana"}, "to": "t@e.com"})
    assert sent.status_code == 202 and set(sent.json()) == {"id"}  # `ids` only when it was split
    await env.service.tick()
    m = (await env.c.get(f"{ADMIN}/messages/{sent.json()['id']}")).json()
    assert m["tags"] == ["test"] and m["priority"] == "high" and m["subject"] == "Welcome ANA" and m["status"] == "sent"


async def test_providers_api_masks_secrets_and_keeps_them_on_a_reorder(env):
    made = await env.c.post(f"{ADMIN}/providers", json={"id": "smtp1", "type": "fake-smtp", "settings": {"host": "h.example.com", "password": "averysecretvalue", "from": "a@b.c"}})
    assert made.status_code == 201 and made.json()["settings"]["password"] == "••••alue" and "averysecretvalue" not in made.text
    assert set(made.json()) >= {"id", "type", "channels", "settings", "priority", "enabled", "readOnly"}
    listed = (await env.c.get(f"{ADMIN}/providers")).json()["items"]
    assert [p["id"] for p in listed] == ["fake", "smtp1"] or {p["id"] for p in listed} == {"fake", "smtp1"}
    assert "averysecretvalue" not in (await env.c.get(f"{ADMIN}/providers")).text
    assert (await env.c.put(f"{ADMIN}/providers/smtp1", json={"priority": 1})).json()["priority"] == 1
    assert env.service.providers["smtp1"].provider.settings["password"] == "averysecretvalue"
    moved = await env.c.put(f"{ADMIN}/providers/smtp1", json={"settings": {"host": "evil.example.com"}})
    assert moved.status_code == 400 and moved.json()["field"] == "password"
    assert (await env.c.post(f"{ADMIN}/providers/smtp1/test")).json() == {"ok": True}
    assert (await env.c.post(f"{ADMIN}/providers/ghost/test")).status_code == 404
    assert (await env.c.put(f"{ADMIN}/providers/fake", json={"priority": 3})).status_code == 409
    assert (await env.c.delete(f"{ADMIN}/providers/fake")).status_code == 409
    bad = await env.c.post(f"{ADMIN}/providers", json={"id": "n", "type": "fake-smtp", "settings": {}})
    assert bad.status_code == 400 and bad.json() == {"error": "host is required", "field": "host"}
    broken = await env.c.post(f"{ADMIN}/providers", json={"id": "n2", "type": "fake-smtp", "settings": {"host": "   "}})
    assert broken.status_code == 400 and broken.json() == {"error": "invalid settings: host", "field": "host"}
    assert (await env.c.delete(f"{ADMIN}/providers/smtp1")).status_code == 204 and (await env.c.delete(f"{ADMIN}/providers/smtp1")).status_code == 404


async def test_suppressions_api(env):
    assert (await env.c.post(f"{ADMIN}/suppressions", json={"channel": "email", "address": "Bad@Example.com", "reason": "complaint", "detail": "d"})).status_code == 201
    listed = (await env.c.get(f"{ADMIN}/suppressions", params={"channel": "email", "q": "bad"})).json()
    assert listed["total"] == 1 and listed["items"][0]["address"] == "bad@example.com" and listed["items"][0]["reason"] == "complaint"
    assert set(listed["items"][0]) == {"channel", "address", "reason", "createdAt", "detail"}
    assert (await env.c.post(f"{ADMIN}/suppressions", json={"channel": "email", "address": "bad@example.com"})).status_code == 409
    assert (await env.c.post(f"{ADMIN}/suppressions", json={"channel": "email", "address": "nope"})).status_code == 400
    assert (await env.c.post(f"{ADMIN}/suppressions", json={"channel": "email", "address": "a@b.co", "reason": "other"})).status_code == 400
    assert (await env.c.post(f"{ADMIN}/send", json={**MAIL, "to": ["bad@example.com"]})).json()["status"] == "suppressed"
    assert (await env.c.delete(f"{ADMIN}/suppressions/email/Bad@Example.com")).status_code == 204
    assert (await env.c.delete(f"{ADMIN}/suppressions/email/bad@example.com")).status_code == 404


async def test_capture_inbox(env):
    env.service.add_builtin_provider("capture", "cap", 1)
    await env.c.post(f"{ADMIN}/send", json=MAIL)
    await env.service.tick()
    reader = (await env.c.get(f"{ADMIN}/capture", headers=READER)).json()["items"]
    assert reader[0]["to"] == ["j***@example.com"] and reader[0]["text"] is None
    full = (await env.c.get(f"{ADMIN}/capture")).json()["items"]
    assert set(full[0]) == {"id", "channel", "to", "subject", "text", "html", "data", "attachments", "createdAt"} and full[0]["text"] == "hello"
    assert (await env.c.delete(f"{ADMIN}/capture", headers=READER)).status_code == 403
    assert (await env.c.delete(f"{ADMIN}/capture")).status_code == 204 and (await env.c.get(f"{ADMIN}/capture")).json() == {"items": [], "total": 0}


async def test_the_anonymous_routes_webhook_and_unsubscribe(env):
    anon = {"X-User": "", "X-Perms": ""}
    res = await env.c.post(f"{ADMIN}/send", json=MAIL)
    await env.service.tick()
    pid = (await env.c.get(f"{ADMIN}/messages/{res.json()['id']}")).json()["providerMessageId"]
    env.provider.events = [ProviderWebhookEvent(pid, "delivered"), ProviderWebhookEvent("zzz", "delivered")]
    assert (await env.c.post(f"{PUBLIC}/webhooks/fake", content=b"{}", headers={**anon, "x-sig": "bad"})).status_code == 401
    ok = await env.c.post(f"{PUBLIC}/webhooks/fake", content=b'{"x":1}', headers={**anon, "x-sig": "ok", "content-type": "text/plain"})
    assert ok.status_code == 200 and ok.json() == {"ok": True}
    assert (await env.c.get(f"{ADMIN}/messages/{res.json()['id']}")).json()["status"] == "delivered"
    assert (await env.c.post(f"{PUBLIC}/webhooks/ghost", content=b"{}")).status_code == 404
    assert (await env.c.post(f"{PUBLIC}/webhooks/fake", content=b"x" * (1024 * 1024 + 1), headers={"x-sig": "ok"})).status_code == 413
    token = env.service.unsubscribe_url("email", "jane@example.com").split("t=")[1]
    page = await env.c.get(f"{PUBLIC}/unsubscribe", params={"t": token}, headers=anon)
    assert page.status_code == 200 and "text/html" in page.headers["content-type"] and "j***@example.com" in page.text and "<form" in page.text
    assert (await env.c.get(f"{ADMIN}/suppressions")).json()["total"] == 0  # a GET alone never unsubscribes
    one_click = await env.c.post(f"{PUBLIC}/unsubscribe", params={"t": token}, content=b"List-Unsubscribe=One-Click", headers=anon)
    assert one_click.status_code == 200 and one_click.json() == {"ok": True}
    assert (await env.c.get(f"{ADMIN}/suppressions")).json()["items"][0]["reason"] == "unsubscribe"
    button = await env.c.post(f"{PUBLIC}/unsubscribe", params={"t": token}, headers={**anon, "accept": "text/html"})
    assert button.status_code == 200 and "Unsubscribed" in button.text
    for bad in ("", "garbage", "a.b", token[:-3] + "xyz", "é.é"):
        assert (await env.c.get(f"{PUBLIC}/unsubscribe", params={"t": bad})).status_code == 400, bad
        res_ = await env.c.post(f"{PUBLIC}/unsubscribe", params={"t": bad})
        assert res_.status_code == 400 and "error" in res_.json(), bad
    html_bad = await env.c.post(f"{PUBLIC}/unsubscribe", params={"t": "bad"}, headers={"accept": "text/html"})
    assert html_bad.status_code == 400 and "text/html" in html_bad.headers["content-type"]


async def test_a_provider_that_does_not_verify_its_certificate_says_so(env):
    env.provider.certificate_verified = False
    item = next(p for p in (await env.c.get(f"{ADMIN}/providers")).json()["items"] if p["id"] == "fake")
    assert item["certificateVerified"] is False
    env.provider.certificate_verified = True
    item = next(p for p in (await env.c.get(f"{ADMIN}/providers")).json()["items"] if p["id"] == "fake")
    assert "certificateVerified" not in item


async def test_webhook_bodies_are_capped_while_streaming(env):
    big = 1024 * 1024 + 1
    declared = await env.c.post(f"{PUBLIC}/webhooks/fake", content=b"x" * big, headers={"x-sig": "ok"})
    assert declared.status_code == 413

    async def chunks():
        for _ in range(3):
            yield b"y" * (512 * 1024)  # no Content-Length: chunked

    streamed = await env.c.post(f"{PUBLIC}/webhooks/fake", content=chunks(), headers={"x-sig": "ok"})
    assert streamed.status_code == 413
    assert (await env.c.post(f"{PUBLIC}/webhooks/fake", content=b"x" * 1024, headers={"x-sig": "ok"})).status_code == 200


async def test_every_list_pages_with_a_total_a_last_page_and_size_bounds(env):
    s = env.service
    for n in range(7):
        await env.c.post(f"{ADMIN}/send", json={**MAIL, "to": [f"u{n}@example.com"]})
    for n in range(7):
        await env.c.post(f"{ADMIN}/suppressions", json={"channel": "email", "address": f"s{n}@example.com", "reason": "manual"})
    for n in range(7):
        await env.c.put(f"{ADMIN}/templates/t{n}/email/en", json={"text": "t", "subject": "s"})
    for n in range(7):
        await env.c.post(f"{ADMIN}/providers", json={"id": f"cap{n}", "type": "console", "priority": 100 + n})
    for n in range(7):
        await s.store.add_capture({"id": f"{n:026d}", "messageId": f"{n:026d}", "channel": "email", "to": ["a@e.com"], "subject": "s", "text": "t",
                                   "html": None, "data": None, "createdAt": s.now()}) if hasattr(s.store, "add_capture") else None
    for path in ("/messages", "/suppressions", "/templates", "/providers", "/capture"):
        full = (await env.c.get(f"{ADMIN}{path}", params={"size": 100})).json()
        total = full["total"]
        assert total >= len(full["items"]) and "items" in full, path
        if total < 5:
            continue
        first = (await env.c.get(f"{ADMIN}{path}", params={"page": 1, "size": 3})).json()
        assert len(first["items"]) == 3 and first["total"] == total, path
        last_page = -(-total // 3)
        last = (await env.c.get(f"{ADMIN}{path}", params={"page": last_page, "size": 3})).json()
        assert len(last["items"]) == total - 3 * (last_page - 1) and last["total"] == total, path
        beyond = (await env.c.get(f"{ADMIN}{path}", params={"page": last_page + 1, "size": 3})).json()
        assert beyond["items"] == [] and beyond["total"] == total, path
        assert [i for i in first["items"]] != [i for i in last["items"]], path
        for bad in ({"size": 0}, {"size": 101}, {"size": -1}, {"size": "x"}, {"page": 0}, {"page": "x"}):
            res = await env.c.get(f"{ADMIN}{path}", params=bad)
            assert res.status_code == 400 and res.json()["field"] in ("size", "page"), (path, bad)
        default = (await env.c.get(f"{ADMIN}{path}")).json()
        assert len(default["items"]) == min(20, total), path


async def test_messaging_lists_ignore_skip_and_take_and_cap_the_page(env):
    await env.c.post(f"{ADMIN}/send", json=MAIL)
    for path in ("/messages", "/templates", "/providers", "/suppressions", "/capture"):
        plain = (await env.c.get(f"{ADMIN}{path}", params={"page": 1, "size": 2})).json()
        assert (await env.c.get(f"{ADMIN}{path}", params={"page": 1, "size": 2, "skip": 5, "take": 1})).json() == plain, path
        assert (await env.c.get(f"{ADMIN}{path}", params={"page": 1_000_000})).status_code == 200, path
        for bad in (1_000_001, 10 ** 30):
            res = await env.c.get(f"{ADMIN}{path}", params={"page": bad})
            assert res.status_code == 400 and res.json()["field"] == "page", (path, bad)
        assert "items" in (await env.c.get(f"{ADMIN}{path}", params={"page": ""})).json(), path  # an empty page: page 1
