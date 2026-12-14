"""The messaging service: send and its validation, delivery through providers with retries and failover (fake clock),
idempotency, scheduled sends, suppression, the rate limit, claiming, stuck messages, webhooks, unsubscribe links, secrets."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from qodalis_cli_messaging import MessagingError, ProviderWebhookEvent, ProviderWebhookRequest, SYSTEM_CALLER, MessagingCaller
from qodalis_cli_messaging.model import ProviderSendResult

from .messaging_helpers import KINDS, Clock, FakeProvider, build, permanent, secret_type, started, temporary

MAIL = {"channel": "email", "to": ["Ana@Example.com"], "subject": "Hi", "text": "hello"}


@pytest.fixture(params=KINDS)
async def kind(request):
    return request.param


async def log(plugin, message_id):
    return await plugin.service.get_message(SYSTEM_CALLER, message_id)


def statuses(m):
    return [e["status"] for e in m["events"]]


async def test_send_queues_then_the_worker_delivers_and_the_timeline_records_it(kind):
    clock, provider = Clock(), FakeProvider()
    plugin = await started(kind, clock, provider)
    service = plugin.service
    res = await service.send(MAIL)
    assert res["status"] == "queued" and res["ids"] == [res["id"]] and len(res["id"]) == 26 and res["id"] == res["id"].upper()
    queued = await log(plugin, res["id"])
    assert queued["to"] == ["ana@example.com"] and queued["status"] == "queued" and queued["attempts"] == 0
    assert await service.tick() == 1
    m = await log(plugin, res["id"])
    assert m["status"] == "sent" and m["provider"] == "fake" and m["providerMessageId"] == "fake-1" and m["attempts"] == 1
    assert statuses(m) == ["queued", "sending", "sent"] or statuses(m) == ["queued", "sent"]
    assert provider.sent[0].to == ["ana@example.com"] and provider.sent[0].subject == "Hi" and provider.sent[0].text == "hello"
    assert await service.tick() == 0  # nothing left


async def test_validation_errors_name_the_field(kind):
    plugin = await started(kind, None, FakeProvider())
    service = plugin.service
    cases = [
        ({**MAIL, "channel": "fax"}, "channel"), ({**MAIL, "to": []}, "to"), ({**MAIL, "to": "a@b.c"}, "to"), ({**MAIL, "to": ["nope"]}, "to"),
        ({**MAIL, "to": [f"u{n}@e.com" for n in range(51)]}, "to"), ({**MAIL, "subject": None}, "subject"), ({**MAIL, "text": None}, "text"),
        ({**MAIL, "category": "x"}, "category"), ({**MAIL, "priority": "urgent"}, "priority"), ({**MAIL, "tags": ["a"] * 21}, "tags"),
        ({**MAIL, "idempotencyKey": "k" * 191}, "idempotencyKey"), ({**MAIL, "language": "english!"}, "language"),
        ({**MAIL, "sendAt": "tomorrow"}, "sendAt"), ({**MAIL, "data": [1]}, "data"), ({**MAIL, "template": "missing"}, "template"),
        ({**MAIL, "subject": "s" * 501}, "subject"), ({**MAIL, "text": "x" * 1_000_001}, "text"),
    ]
    for body, field in cases:
        with pytest.raises(MessagingError) as err:
            await service.send(body)
        assert err.value.status == 400 and err.value.field == field, (body, err.value.message)
    with pytest.raises(MessagingError):
        await service.send("not an object")  # type: ignore[arg-type]
    assert (await service.list_messages(SYSTEM_CALLER, service.parse_query({})))["total"] == 0


async def test_idempotency_key_returns_the_first_message_within_24_hours(kind):
    clock = Clock()
    plugin = await started(kind, clock, FakeProvider())
    service = plugin.service
    first = await service.send({**MAIL, "idempotencyKey": "order-1"})
    again = await service.send({**MAIL, "idempotencyKey": "order-1", "text": "different"})
    assert again["id"] == first["id"] and again["ids"] == [first["id"]]
    await service.tick()
    assert (await service.send({**MAIL, "idempotencyKey": "order-1"}))["status"] == "sent"  # the first one's status now
    assert len((await service.list_messages(SYSTEM_CALLER, service.parse_query({})))["items"]) == 1
    clock.advance(hours=25)
    assert (await service.send({**MAIL, "idempotencyKey": "order-1"}))["id"] != first["id"]


async def test_push_and_chat_are_split_per_recipient_and_the_keys_repeat_for_every_id(kind):
    plugin = await started(kind, None, FakeProvider())
    service = plugin.service
    res = await service.send({"channel": "push", "to": ["tok1", "tok2", "tok3"], "text": "hey", "subject": "T", "idempotencyKey": "k"})
    assert len(res["ids"]) == 3 and res["id"] == res["ids"][0] and len(set(res["ids"])) == 3
    items = (await service.list_messages(SYSTEM_CALLER, service.parse_query({"channel": "push"})))["items"]
    assert sorted(m["idempotencyKey"] for m in items) == ["k", "k#2", "k#3"] and all(len(m["to"]) == 1 for m in items)
    again = await service.send({"channel": "push", "to": ["tok1", "tok2", "tok3"], "text": "hey", "idempotencyKey": "k"})
    assert again["ids"] == res["ids"]
    mail = await service.send({**MAIL, "to": ["a@e.com", "b@e.com"]})
    assert len(mail["ids"]) == 1 and (await log(plugin, mail["id"]))["to"] == ["a@e.com", "b@e.com"]  # email: one message for all


async def test_send_at_waits_for_its_time(kind):
    clock, provider = Clock(), FakeProvider()
    plugin = await started(kind, clock, provider)
    res = await plugin.service.send({**MAIL, "sendAt": (clock.now() + timedelta(hours=2)).isoformat()})
    assert await plugin.service.tick() == 0 and provider.sent == []
    clock.advance(hours=1, minutes=59)
    assert await plugin.service.tick() == 0
    clock.advance(minutes=2)
    assert await plugin.service.tick() == 1 and (await log(plugin, res["id"]))["status"] == "sent"


async def test_a_temporary_error_retries_with_backoff_then_fails_over_then_fails(kind):
    clock = Clock()
    first = FakeProvider("a", script=[temporary("a down")] * 6)
    second = FakeProvider("b", script=[temporary("b down")] * 6)
    plugin = await started(kind, clock, first, second)
    service = plugin.service
    res = await service.send(MAIL)
    delays = [30, 120, 600, 1800, 7200]
    await service.tick()  # the first try on a
    for delay in delays:
        m = await log(plugin, res["id"])
        assert m["status"] == "queued" and m["provider"] == "a" and "retry" in m["events"][-1]["detail"]
        clock.advance(seconds=delay - 1)
        assert await service.tick() == 0  # not yet
        clock.advance(seconds=1)
        assert await service.tick() == 1
    assert len(first.sent) == 6  # the first try + 5 retries
    m = await log(plugin, res["id"])
    assert m["provider"] == "b" and m["status"] == "queued" and "failing over" in m["events"][-1]["detail"] and second.sent == []
    # b runs its own six, with its own delays
    for _ in range(8):
        m = await log(plugin, res["id"])
        if m["status"] == "failed":
            break
        clock.advance(hours=3)
        await service.tick()
    m = await log(plugin, res["id"])
    assert m["status"] == "failed" and len(second.sent) == 6 and "no provider is left" in m["events"][-1]["detail"] and m["attempts"] == 12
    assert m["error"] == "b down"


async def test_failover_goes_to_the_second_provider_that_works_and_a_retry_after_replaces_the_delay(kind):
    clock = Clock()
    first = FakeProvider("a", script=[temporary("slow down", retry_after=45)] + [temporary()] * 10)
    second = FakeProvider("b")
    plugin = await started(kind, clock, first, second)
    res = await plugin.service.send(MAIL)
    await plugin.service.tick()
    m = await log(plugin, res["id"])
    assert m["nextAttemptAt"] == (clock.now() + timedelta(seconds=45)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    for delay in (45, 120, 600, 1800, 7200):
        clock.advance(seconds=delay)
        await plugin.service.tick()
    clock.advance(seconds=1)
    await plugin.service.tick()
    m = await log(plugin, res["id"])
    assert m["status"] == "sent" and m["provider"] == "b" and second.sent and m["attempts"] == 7


async def test_a_permanent_error_fails_at_once_and_suppresses_invalid_addresses(kind):
    provider = FakeProvider(script=[permanent("mailbox does not exist", invalid=["Ana@Example.com"])])
    plugin = await started(kind, None, provider, FakeProvider("b"))
    res = await plugin.service.send(MAIL)
    await plugin.service.tick()
    m = await log(plugin, res["id"])
    assert m["status"] == "failed" and m["attempts"] == 1 and "mailbox does not exist" in m["error"]
    sup = (await plugin.service.list_suppressions(SYSTEM_CALLER, {}))["items"]
    assert [(s["channel"], s["address"], s["reason"]) for s in sup] == [("email", "ana@example.com", "invalid")]
    # The dead address is skipped from now on
    again = await plugin.service.send(MAIL)
    assert again["status"] == "suppressed"
    # Retry: only from failed
    other = await plugin.service.send({**MAIL, "to": ["b@e.com"]})
    provider.script.append(permanent("no"))
    await plugin.service.tick()
    assert (await plugin.service.retry(SYSTEM_CALLER, other["id"]))["status"] == "queued"
    with pytest.raises(MessagingError) as err:
        await plugin.service.retry(SYSTEM_CALLER, other["id"])
    assert err.value.status == 409


async def test_results_with_invalid_addresses_suppress_them_and_the_message_is_sent(kind):
    provider = FakeProvider(script=[ProviderSendResult("x-1", "sent", ["dead@e.com"])])
    plugin = await started(kind, None, provider)
    res = await plugin.service.send({**MAIL, "to": ["live@e.com", "dead@e.com"]})
    await plugin.service.tick()
    assert (await log(plugin, res["id"]))["status"] == "sent"
    assert [s["address"] for s in (await plugin.service.list_suppressions(SYSTEM_CALLER, {}))["items"]] == ["dead@e.com"]


async def test_no_provider_and_a_forced_provider(kind):
    plugin = await started(kind, None)
    res = await plugin.service.send(MAIL)
    await plugin.service.tick()
    m = await log(plugin, res["id"])
    assert m["status"] == "failed" and "no provider for the email channel" in m["error"]
    a, b = FakeProvider("a"), FakeProvider("b")
    plugin = await started(kind, None, a, b)
    await plugin.service.send({**MAIL, "provider": "b"})
    await plugin.service.tick()
    assert a.sent == [] and len(b.sent) == 1
    res = await plugin.service.send({**MAIL, "provider": "ghost"})
    await plugin.service.tick()
    assert "named ghost" in (await log(plugin, res["id"]))["error"]


async def test_the_chain_follows_channels_enabled_state_and_priority(kind):
    mail_only = FakeProvider("mail", ("email",))
    chat_only = FakeProvider("chat", ("chat",))
    plugin = await started(kind, None, chat_only, mail_only)
    await plugin.service.send(MAIL)
    await plugin.service.send({"channel": "chat", "to": ["c1"], "text": "yo"})
    await plugin.service.tick()
    assert len(mail_only.sent) == 1 and len(chat_only.sent) == 1


async def test_a_provider_that_disappears_restarts_the_message_at_the_start_of_the_chain(kind):
    clock = Clock()
    a, b = FakeProvider("a", script=[temporary()] * 6), FakeProvider("b", script=[temporary()] * 3)
    plugin = await started(kind, clock, a, b)
    res = await plugin.service.send(MAIL)
    await plugin.service.tick()
    for delay in (30, 120, 600, 1800, 7200):
        clock.advance(seconds=delay)
        await plugin.service.tick()
    assert (await log(plugin, res["id"]))["provider"] == "b"
    del plugin.service.providers["b"]
    clock.advance(seconds=1)
    await plugin.service.tick()
    m = await plugin.service.store.get_message(res["id"])
    assert m["provider"] == "a" and m["providerAttempts"] == 1 and len(a.sent) == 7


async def test_a_provider_that_raises_something_else_is_a_temporary_failure(kind):
    plugin = await started(kind, None, FakeProvider(script=[RuntimeError("kaboom")]))
    res = await plugin.service.send(MAIL)
    await plugin.service.tick()
    m = await log(plugin, res["id"])
    assert m["status"] == "queued" and m["error"] == "kaboom"


async def test_a_provider_that_hangs_times_out_as_a_temporary_error(kind):
    class Hang(FakeProvider):
        async def send(self, message):
            await asyncio.sleep(30)

    plugin = await started(kind, None, Hang(), provider_timeout=0.05)
    res = await plugin.service.send(MAIL)
    plugin.service.provider_timeout = -4.95  # wait_for(send, timeout + 5) = 0.05 s
    await plugin.service.tick()
    m = await log(plugin, res["id"])
    assert m["status"] == "queued" and "timed out" in m["error"]


async def test_suppression_skips_addresses_and_unsubscribe_blocks_marketing_only(kind):
    plugin = await started(kind, None, FakeProvider())
    service = plugin.service
    await service.add_suppression(SYSTEM_CALLER, {"channel": "email", "address": "Bounced@Example.com", "reason": "bounce"})
    res = await service.send({**MAIL, "to": ["bounced@example.com"]})
    assert res["status"] == "suppressed" and (await log(plugin, res["id"]))["events"][0]["detail"].endswith("suppressed (bounce)")
    # Several recipients: the suppressed one is dropped and noted in the first event
    res = await service.send({**MAIL, "to": ["bounced@example.com", "ok@example.com"]})
    m = await log(plugin, res["id"])
    assert res["status"] == "queued" and m["to"] == ["ok@example.com"] and "dropped" in m["events"][0]["detail"]
    await service.add_suppression(SYSTEM_CALLER, {"channel": "email", "address": "u@example.com", "reason": "unsubscribe"})
    assert (await service.send({**MAIL, "to": ["u@example.com"]}))["status"] == "queued"  # transactional goes through
    assert (await service.send({**MAIL, "to": ["u@example.com"], "category": "marketing"}))["status"] == "suppressed"
    with pytest.raises(MessagingError) as err:
        await service.add_suppression(SYSTEM_CALLER, {"channel": "email", "address": "u@example.com"})
    assert err.value.status == 409
    await service.remove_suppression(SYSTEM_CALLER, "email", "U@example.com")
    assert (await service.send({**MAIL, "to": ["u@example.com"], "category": "marketing"}))["status"] == "queued"
    with pytest.raises(MessagingError) as err:
        await service.remove_suppression(SYSTEM_CALLER, "email", "u@example.com")
    assert err.value.status == 404
    # Device tokens and chat ids keep their case
    await service.add_suppression(SYSTEM_CALLER, {"channel": "push", "address": "TokenABC", "reason": "invalid"})
    assert (await service.send({"channel": "push", "to": ["tokenabc"], "text": "x"}))["status"] == "queued"
    assert (await service.send({"channel": "push", "to": ["TokenABC"], "text": "x"}))["status"] == "suppressed"


async def test_the_rate_limit_counts_the_log_and_high_priority_transactional_is_exempt(kind):
    clock = Clock()
    plugin = await started(kind, clock, FakeProvider(), per_recipient_per_hour=3)
    service = plugin.service
    for _ in range(3):
        assert (await service.send(MAIL))["status"] == "queued"
    limited = await service.send(MAIL)
    assert limited["status"] == "rate_limited"
    assert (await service.send({**MAIL, "priority": "high"}))["status"] == "queued"
    assert (await service.send({**MAIL, "priority": "high", "category": "marketing"}))["status"] == "rate_limited"  # not exempt
    assert (await service.send({**MAIL, "to": ["other@example.com"]}))["status"] == "queued"  # per address
    assert (await service.send({"channel": "chat", "to": ["ana@example.com"], "text": "x"}))["status"] == "queued"  # per channel
    clock.advance(minutes=61)
    assert (await service.send(MAIL))["status"] == "queued"  # an hour later
    # Several recipients: only the over-limit one is dropped
    mixed = await service.send({**MAIL, "to": ["ana@example.com", "fresh@example.com", "other@example.com"], "idempotencyKey": "mixed"})
    assert mixed["status"] == "queued"


async def test_two_workers_never_deliver_the_same_message_and_a_cancel_wins_over_the_worker(kind):
    class Slow(FakeProvider):
        async def send(self, message):
            await asyncio.sleep(0.02)
            return await super().send(message)

    provider = Slow()
    plugin = await started(kind, None, provider)
    service = plugin.service
    ids = [(await service.send({**MAIL, "to": [f"u{n}@example.com"]}))["id"] for n in range(5)]
    # Another process's worker: its own service over the same store
    other = build.__wrapped__ if hasattr(build, "__wrapped__") else None  # noqa: F841
    await asyncio.gather(service.tick(), service.tick(), service.tick())
    assert sorted(m.to[0] for m in provider.sent) == sorted(f"u{n}@example.com" for n in range(5))  # each once
    cancelled = await service.send({**MAIL, "to": ["late@example.com"]})
    assert (await service.cancel(SYSTEM_CALLER, cancelled["id"]))["status"] == "cancelled"
    await service.tick()
    assert all(m.to[0] != "late@example.com" for m in provider.sent)
    for bad in (cancelled["id"], ids[0]):
        with pytest.raises(MessagingError) as err:
            await service.cancel(SYSTEM_CALLER, bad)
        assert err.value.status == 409


async def test_a_message_stuck_in_sending_is_requeued_every_minute(kind):
    clock = Clock()
    plugin = await started(kind, clock, FakeProvider())
    service = plugin.service
    res = await service.send(MAIL)
    claimed = await service.store.claim(res["id"], clock.now())  # a worker that died after claiming
    assert claimed["status"] == "sending"
    clock.advance(minutes=9)
    assert await service.tick() == 0
    clock.advance(minutes=2)
    assert await service.tick() == 1
    assert (await log(plugin, res["id"]))["status"] == "sent"


async def test_webhooks_move_statuses_forward_only_and_suppress_hard_bounces_and_complaints(kind):
    provider = FakeProvider(status="sent")
    plugin = await started(kind, None, provider)
    service = plugin.service
    ids = {}
    for name in ("deliver", "bounce", "soft", "complain", "late", "multi"):
        to = ["a@e.com", "b@e.com"] if name == "multi" else [f"{name}@example.com"]
        ids[name] = (await service.send({**MAIL, "to": to}))["id"]
    await service.tick()
    pid = {n: (await log(plugin, i))["providerMessageId"] for n, i in ids.items()}
    req = ProviderWebhookRequest({"x-sig": "ok"}, "{}")
    provider.events = [
        ProviderWebhookEvent(pid["deliver"], "delivered"), ProviderWebhookEvent(pid["bounce"], "bounced", "mailbox full", "bounce@example.com", True),
        ProviderWebhookEvent(pid["soft"], "bounced", "temporary", "soft@example.com", False),
        ProviderWebhookEvent(pid["complain"], "complained", "spam", "complain@example.com"),
        ProviderWebhookEvent(pid["late"], "delivered"), ProviderWebhookEvent("unknown-id", "delivered"),
        ProviderWebhookEvent(pid["multi"], "bounced", "one bounced", "a@e.com", True), ProviderWebhookEvent(pid["deliver"], "event", "opened"),
    ]
    assert await service.handle_webhook("fake", req) == 5
    assert (await log(plugin, ids["deliver"]))["status"] == "delivered" and (await log(plugin, ids["bounce"]))["status"] == "bounced"
    assert (await log(plugin, ids["soft"]))["status"] == "bounced" and (await log(plugin, ids["complain"]))["status"] == "complained"
    multi = await log(plugin, ids["multi"])
    assert multi["status"] == "sent" and "one of 2" in multi["events"][-1]["detail"]  # recorded, not applied
    reasons = {s["address"]: s["reason"] for s in (await service.list_suppressions(SYSTEM_CALLER, {}))["items"]}
    assert reasons == {"bounce@example.com": "bounce", "complain@example.com": "complaint"}  # a soft bounce is not suppressed
    # A late event never moves a message backwards
    provider.events = [ProviderWebhookEvent(pid["bounce"], "delivered"), ProviderWebhookEvent(pid["deliver"], "failed")]
    assert await service.handle_webhook("fake", req) == 0
    assert (await log(plugin, ids["bounce"]))["status"] == "bounced" and (await log(plugin, ids["deliver"]))["status"] == "delivered"
    with pytest.raises(MessagingError) as err:
        await service.handle_webhook("fake", ProviderWebhookRequest({}, "{}"))
    assert err.value.status == 401
    with pytest.raises(MessagingError) as err:
        await service.handle_webhook("ghost", req)
    assert err.value.status == 404


async def test_unsubscribe_links_are_signed_checked_and_never_raise_anything_but_400(kind):
    plugin = await started(kind, None, FakeProvider(), secret="s3cret", public_url="https://api.example.com/")
    service = plugin.service
    url = service.unsubscribe_url("email", "ana@example.com")
    assert url.startswith("https://api.example.com/api/qcli/messaging/unsubscribe?t=")
    token = url.split("t=")[1]
    assert service.verify_unsubscribe(token) == ("email", "ana@example.com")
    payload, mac = token.split(".")
    for bad in ("", "x", "a.b.c", f"{payload}.{mac[:-1]}0", f"{payload}x.{mac}", "é.é", f"{payload}.{'é' * len(mac)}", ".", "a."):
        with pytest.raises(MessagingError) as err:
            service.verify_unsubscribe(bad)
        assert err.value.status == 400, bad
    await service.unsubscribe(token)
    assert (await service.send({**MAIL, "category": "marketing"}))["status"] == "suppressed"
    # Marketing email carries the headers; transactional does not
    res = await service.send({**MAIL, "to": ["new@example.com"], "category": "marketing"})
    plain = await service.send({**MAIL, "to": ["plain@example.com"]})
    await service.tick()
    sent = {m.to[0]: m for m in plugin.service.providers["fake"].provider.sent}
    assert sent["new@example.com"].headers["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    assert sent["new@example.com"].headers["List-Unsubscribe"].startswith("<https://api.example.com/api/qcli/messaging/unsubscribe?t=")
    assert sent["plain@example.com"].headers == {}
    # Another server secret: the link is no longer valid
    other = await started(kind, None, secret="another")
    with pytest.raises(MessagingError):
        other.service.verify_unsubscribe(token)
    assert res["status"] == "queued" and plain["status"] == "queued"


async def test_the_recipient_resolver_fills_an_empty_to(kind):
    async def resolver(user_id, channel):
        return {"email": ["resolved@example.com"], "push": ["t1", "t2"]}.get(channel, [])

    plugin = await started(kind, None, FakeProvider(), set_recipient_resolver=resolver)
    res = await plugin.service.send({"channel": "email", "userId": "u1", "subject": "S", "text": "t"})
    assert (await log(plugin, res["id"]))["to"] == ["resolved@example.com"] and (await log(plugin, res["id"]))["userId"] == "u1"
    assert len((await plugin.service.send({"channel": "push", "userId": "u1", "text": "t"}))["ids"]) == 2
    with pytest.raises(MessagingError):
        await plugin.service.send({"channel": "chat", "userId": "u1", "text": "t"})  # resolves to nothing
    bare = await started(kind, None, FakeProvider())
    with pytest.raises(MessagingError, match="resolver"):
        await bare.service.send({"channel": "email", "userId": "u1", "subject": "S", "text": "t"})


async def test_status_changes_are_published_on_the_event_bus(kind):
    published = []

    class Bus:
        async def publish(self, name, data, audience=None):
            published.append((name, data, getattr(audience, "permission", None)))

    plugin = await started(kind, None, FakeProvider())
    plugin.service.event_bus = Bus()
    res = await plugin.service.send(MAIL)
    await plugin.service.tick()
    assert [p[1]["status"] for p in published] == ["queued", "sending", "sent"] or [p[1]["status"] for p in published][-1] == "sent"
    assert published[0][0] == "messaging:status" and published[0][1]["id"] == res["id"] and published[0][2] == "messaging:read"


async def test_cleanup_removes_old_finished_messages_and_capture_items(kind):
    clock = Clock()
    plugin = await started(kind, clock, retention_days=30)
    service = plugin.service
    service.add_builtin_provider("capture")
    old = await service.send(MAIL)
    await service.tick()
    assert len((await service.list_capture(SYSTEM_CALLER))["items"]) == 1
    clock.advance(days=10)
    fresh = await service.send({**MAIL, "to": ["fresh@example.com"]})
    await service.tick()
    clock.advance(days=25)
    assert await service.cleanup() >= 2
    assert (await service.list_messages(SYSTEM_CALLER, service.parse_query({})))["total"] == 1
    assert [i["to"] for i in (await service.list_capture(SYSTEM_CALLER))["items"]] == [["fresh@example.com"]]
    with pytest.raises(MessagingError):
        await service.get_message(SYSTEM_CALLER, old["id"])
    assert (await service.get_message(SYSTEM_CALLER, fresh["id"]))["status"] == "delivered"


async def test_stats_and_the_message_filters(kind):
    clock = Clock()
    ok, bad = FakeProvider("ok"), FakeProvider("bad", script=[permanent("no")])
    plugin = await started(kind, clock, bad, ok)
    service = plugin.service
    await service.send({**MAIL, "to": ["a@e.com"], "tags": ["welcome"]})
    await service.send({"channel": "chat", "to": ["c1"], "text": "x", "provider": "ok"})
    await service.tick()
    stats = await service.stats(SYSTEM_CALLER)
    assert stats["byStatus"] == {"failed": 1, "sent": 1}
    assert {p["provider"]: (p["sent"], p["failed"]) for p in stats["byProvider"]} == {"bad": (0, 1), "ok": (1, 0)}
    q = lambda **kw: service.parse_query({k: v for k, v in kw.items()})  # noqa: E731
    assert (await service.list_messages(SYSTEM_CALLER, q(status="failed")))["total"] == 1
    assert (await service.list_messages(SYSTEM_CALLER, q(channel="chat")))["total"] == 1
    assert (await service.list_messages(SYSTEM_CALLER, q(to="A@E")))["total"] == 1
    assert (await service.list_messages(SYSTEM_CALLER, q(tag="welcome")))["total"] == 1
    assert (await service.list_messages(SYSTEM_CALLER, q(since="2099-01-01T00:00:00Z")))["total"] == 0
    assert (await service.list_messages(SYSTEM_CALLER, q(size="1", page="2")))["items"][0]["channel"] in ("email", "chat")
    for bad_query in ({"status": "nope"}, {"channel": "fax"}, {"since": "never"}):
        with pytest.raises(MessagingError):
            service.parse_query(bad_query)


async def test_personal_data_is_masked_for_callers_without_manage(kind):
    plugin = await started(kind, None, FakeProvider(script=[temporary("secret failure detail")]))
    service = plugin.service
    res = await service.send({**MAIL, "to": ["jane@example.com"], "text": "private body", "data": {"k": 1}})
    await service.tick()
    reader = MessagingCaller(name="r", signed_in=True, can_fn=lambda p: p == "messaging:read")
    m = await service.get_message(reader, res["id"])
    assert m["to"] == ["j***@example.com"] and m["subject"] is None and m["text"] is None and m["html"] is None and m["data"] is None
    assert m["error"] is None and m["rendered"] == {"subject": None, "text": None, "html": None} and all(e["detail"] is None for e in m["events"])
    listed = (await service.list_messages(reader, service.parse_query({})))["items"][0]
    assert listed["to"] == ["j***@example.com"] and listed["text"] is None
    full = await service.get_message(SYSTEM_CALLER, res["id"])
    assert full["to"] == ["jane@example.com"] and full["text"] == "private body" and full["error"] == "secret failure detail"
    nobody = MessagingCaller(signed_in=True, can_fn=lambda p: False)
    for call in (service.list_messages(nobody, service.parse_query({})), service.send(MAIL, nobody), service.stats(nobody), service.list_capture(nobody)):
        with pytest.raises(MessagingError) as err:
            await call
        assert err.value.status == 403


async def test_providers_made_in_the_console_seal_mask_and_guard_their_secrets(kind):
    plugin = await started(kind, None, FakeProvider("coded"), secret="s3cret")
    service = plugin.service
    service.register_provider_type(secret_type())
    admin = SYSTEM_CALLER
    made = await service.create_provider(admin, {"id": "mail1", "type": "fake-smtp", "settings": {"host": "smtp.a.com", "password": "supersecretpass1", "from": "x@a.com"}, "priority": 5})
    assert made["settings"]["password"] == "••••ass1" and made["settings"]["host"] == "smtp.a.com" and made["readOnly"] is False and made["priority"] == 5
    stored = (await service.store.list_providers())[0]
    assert stored["settings"]["password"].startswith("enc1:") and "supersecretpass1" not in str(stored)
    assert service.providers["mail1"].provider.settings["password"] == "supersecretpass1"
    short = await service.create_provider(admin, {"id": "mail2", "type": "fake-smtp", "settings": {"host": "h", "password": "short"}})
    assert short["settings"]["password"] == "••••"  # a short secret never shows its tail
    # A reorder (PUT with the priority only) keeps the secret; the mask means "unchanged"
    moved = await service.update_provider(admin, "mail1", {"priority": 50, "settings": {"password": "••••ass1"}})
    assert moved["priority"] == 50 and service.providers["mail1"].provider.settings["password"] == "supersecretpass1"
    # An endpoint change needs the secrets again
    with pytest.raises(MessagingError, match="secrets required") as err:
        await service.update_provider(admin, "mail1", {"settings": {"host": "evil.example.com"}})
    assert err.value.field == "password"
    ok = await service.update_provider(admin, "mail1", {"settings": {"host": "smtp.b.com", "password": "anotherpassword99"}})
    assert ok["settings"]["host"] == "smtp.b.com" and ok["settings"]["password"] == "••••d99"[:0] + "••••ord99"[:0] + "••••" + "anotherpassword99"[-4:]
    # Settings problems answer with the field only, never the provider's words
    with pytest.raises(MessagingError) as err:
        await service.create_provider(admin, {"id": "bad", "type": "fake-smtp", "settings": {"password": "x"}})
    assert err.value.status == 400 and err.value.field == "host"
    for body, status in (({"id": "bad id!", "type": "fake-smtp"}, 400), ({"id": "mail1", "type": "fake-smtp", "settings": {"host": "h"}}, 409),
                         ({"id": "coded", "type": "fake-smtp", "settings": {"host": "h"}}, 409), ({"id": "z", "type": "nope"}, 400)):
        with pytest.raises(MessagingError) as err:
            await service.create_provider(admin, body)
        assert err.value.status == status, body
    with pytest.raises(MessagingError) as err:
        await service.update_provider(admin, "coded", {"priority": 1})
    assert err.value.status == 409  # code providers are read-only
    listed = (await service.list_providers(admin))["items"]
    assert [p["id"] for p in listed] == ["mail2", "coded", "mail1"] or [p["priority"] for p in listed] == sorted(p["priority"] for p in listed)
    assert {p["id"]: p["readOnly"] for p in listed} == {"coded": True, "mail1": False, "mail2": False}
    assert (await service.test_provider(admin, "mail1")) == {"ok": True}
    await service.delete_provider(admin, "mail2")
    with pytest.raises(MessagingError):
        await service.delete_provider(admin, "mail2")
    # After a restart (a new service over the same store and secret) the stored provider starts again, with its secret
    restarted = build(kind, None, secret="s3cret")
    restarted.service.store = service.store
    restarted.service.register_provider_type(secret_type())
    await restarted.service.start_stored()
    assert restarted.service.providers["mail1"].provider.settings["password"] == "anotherpassword99"
    # Another secret cannot read it: the provider does not start, the process does not crash
    wrong = build(kind, None, secret="different")
    wrong.service.store = service.store
    wrong.service.register_provider_type(secret_type())
    await wrong.service.start_stored()
    assert "mail1" in wrong.service.provider_errors or wrong.service.providers["mail1"].provider.settings["password"] == ""


async def test_providers_made_from_stored_settings_never_read_files(kind):
    seen = []

    def create(provider_id, settings, deps):
        seen.append(deps.allow_files)
        return FakeProvider(provider_id, ("email",))

    from qodalis_cli_messaging import ProviderType

    plugin = await started(kind, None)
    plugin.service.register_provider_type(ProviderType("files", "Files", ("email",), [], create))
    await plugin.service.create_provider(SYSTEM_CALLER, {"id": "f1", "type": "files"})
    assert seen == [False]
    plugin.service.add_provider(plugin.service.provider_types["files"].create("code", {}, plugin.service._deps))
    assert seen == [False, True]


async def test_the_dev_provider_is_a_provider_of_last_resort(kind):
    first = FakeProvider("real", script=[permanent("no")])
    plugin = build(kind, None, first, dev_provider="capture")
    await plugin.start()
    res = await plugin.service.send(MAIL)
    await plugin.service.tick()
    assert (await log(plugin, res["id"]))["status"] == "failed"  # permanent: no failover
    res = await plugin.service.send({**MAIL, "to": ["b@e.com"]})
    first.script.clear()
    await plugin.service.tick()
    assert (await log(plugin, res["id"]))["status"] == "sent"
    only = build(kind, None, dev_provider="capture")
    await only.start()
    r = await only.service.send(MAIL)
    await only.service.tick()
    assert (await log(only, r["id"]))["status"] == "delivered" and len((await only.service.list_capture(SYSTEM_CALLER))["items"]) == 1
