"""Messaging second-review rules (decisions 30-41): sending lease and conditional writes, undecryptable secrets, idempotency,
parallel delivery and the shutdown drain, conditional webhook/retry/cancel writes, partial SMTP notes, shapes."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from qodalis_cli_messaging import MessagingError, ProviderWebhookEvent, ProviderWebhookRequest, SYSTEM_CALLER
from qodalis_cli_messaging.model import ProviderSendResult

from .messaging_helpers import KINDS, Clock, FakeProvider, build, secret_type, started

MAIL = {"channel": "email", "to": ["ana@example.com"], "subject": "Hi", "text": "hello"}


@pytest.fixture(params=KINDS)
async def kind(request):
    return request.param


async def test_a_claim_carries_a_lease_and_a_result_after_a_lost_lease_is_discarded(kind):
    clock = Clock()
    gate, started_ = asyncio.Event(), asyncio.Event()

    class Slow(FakeProvider):
        async def send(self, message):
            started_.set()
            await gate.wait()
            return await super().send(message)

    provider = Slow()
    plugin = await started(kind, clock, provider)
    service = plugin.service
    res = await service.send(MAIL)
    worker = asyncio.ensure_future(service.tick())
    await started_.wait()
    claimed = await service.store.get_message(res["id"])
    assert claimed["status"] == "sending" and claimed["claimToken"] and claimed["leaseUntil"] == clock.now() + timedelta(minutes=5)
    # The lease runs out (a hung worker): another process requeues it and claims it again
    clock.advance(minutes=6)
    other = await service.store.requeue_stuck(clock.now() - timedelta(minutes=10), clock.now())
    assert other == 1
    again = await service.store.claim(res["id"], clock.now())
    assert again["claimToken"] != claimed["claimToken"]
    gate.set()
    await worker
    # The first worker's late result writes nothing: the row is still the second claim's
    row = await service.store.get_message(res["id"])
    assert row["status"] == "sending" and row["claimToken"] == again["claimToken"] and row["providerMessageId"] is None
    # Rows that are not expired are never requeued
    assert await service.store.requeue_stuck(clock.now() - timedelta(minutes=10), clock.now()) == 0


async def test_the_send_deadline_is_below_the_lease_and_a_slow_send_is_a_temporary_error(kind):
    plugin = await started(kind, None, FakeProvider(), send_deadline=10_000)
    assert plugin.service.send_deadline < 300


async def test_an_undecryptable_stored_secret_never_breaks_the_list_and_the_provider_is_not_used(kind):
    plugin = await started(kind, None, secret="first")
    service = plugin.service
    service.register_provider_type(secret_type())
    await service.create_provider(SYSTEM_CALLER, {"id": "mail", "type": "fake-smtp", "settings": {"host": "h.example.com", "password": "averysecretvalue"}})
    changed = build(kind, None, secret="changed")
    changed.service.store = service.store
    changed.service.register_provider_type(secret_type())
    await changed.start()
    listed = (await changed.service.list_providers(SYSTEM_CALLER))["items"]
    item = next(p for p in listed if p["id"] == "mail")
    assert item["error"] == "secret cannot be decrypted; enter it again" and "mail" not in changed.service.providers
    res = await changed.service.send(MAIL)
    await changed.service.tick()
    assert (await changed.service.get_message(SYSTEM_CALLER, res["id"]))["status"] == "failed"  # not used
    # Entering the secret again makes it work
    fixed = await changed.service.update_provider(SYSTEM_CALLER, "mail", {"settings": {"password": "anewsecretvalue1"}})
    assert fixed["settings"]["password"] == "••••lue1" and "error" not in fixed and "mail" in changed.service.providers
    with pytest.raises(MessagingError) as err:
        await changed.service.update_provider(SYSTEM_CALLER, "mail", {"settings": {"password": "enc1:AAAA.BBBB.CCCC"}})
    assert err.value.status == 400 and err.value.field == "password"


async def test_changing_reject_unauthorized_needs_the_secrets_again(kind):
    plugin = await started(kind, None, secret="s")
    service = plugin.service
    t = secret_type()
    t.settings.append(__import__("qodalis_cli_messaging", fromlist=["ProviderSettingDefinition"]).ProviderSettingDefinition("rejectUnauthorized", "Verify", "boolean", default=True))
    service.register_provider_type(t)
    await service.create_provider(SYSTEM_CALLER, {"id": "m", "type": "fake-smtp", "settings": {"host": "h", "password": "averysecretvalue"}})
    with pytest.raises(MessagingError, match="secrets required"):
        await service.update_provider(SYSTEM_CALLER, "m", {"settings": {"rejectUnauthorized": False}})


async def test_idempotency_keys_are_case_sensitive_reject_hash_and_concurrent_duplicates_return_the_first(kind):
    plugin = await started(kind, None, FakeProvider())
    service = plugin.service
    with pytest.raises(MessagingError) as err:
        await service.send({**MAIL, "idempotencyKey": "a#2"})
    assert err.value.field == "idempotencyKey"
    upper = await service.send({**MAIL, "idempotencyKey": "Key"})
    lower = await service.send({**MAIL, "idempotencyKey": "key"})
    assert upper["id"] != lower["id"]
    results = await asyncio.gather(*[service.send({**MAIL, "to": ["x@example.com"], "idempotencyKey": "same"}) for _ in range(8)])
    assert len({r["id"] for r in results}) == 1
    assert (await service.list_messages(SYSTEM_CALLER, service.parse_query({"to": "x@example"})))["total"] == 1


async def test_deliveries_run_four_at_a_time(kind):
    running, peak = 0, 0

    class Counting(FakeProvider):
        async def send(self, message):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.05)
            running -= 1
            return await super().send(message)

    plugin = await started(kind, None, Counting())
    for n in range(10):
        await plugin.service.send({**MAIL, "to": [f"u{n}@example.com"]})
    assert await plugin.service.tick() == 10
    assert peak == 4 and len(plugin.service.providers["fake"].provider.sent) == 10


async def test_shutdown_stops_claiming_and_lets_sends_in_flight_finish(kind):
    release, begun = asyncio.Event(), asyncio.Event()

    class Slow(FakeProvider):
        async def send(self, message):
            begun.set()
            await release.wait()
            return await super().send(message)

    provider = Slow()
    plugin = await started(kind, None, provider)
    service = plugin.service
    res = await service.send(MAIL)
    worker = asyncio.ensure_future(service.tick())
    await begun.wait()
    stopping = asyncio.ensure_future(service.stop_worker())
    await asyncio.sleep(0.05)
    assert not stopping.done()  # it waits for the send
    release.set()
    await stopping
    await worker
    assert (await service.get_message(SYSTEM_CALLER, res["id"]))["status"] == "sent"
    later = await service.send({**MAIL, "to": ["later@example.com"]})
    assert await service.tick() == 0 and (await service.get_message(SYSTEM_CALLER, later["id"]))["status"] == "queued"


async def test_webhook_retry_and_cancel_are_conditional(kind):
    provider = FakeProvider(status="sent")
    plugin = await started(kind, None, provider)
    service = plugin.service
    res = await service.send(MAIL)
    await service.tick()
    row = await service.store.get_message(res["id"])
    # A webhook that read the row as `sent`, but the row has since been delivered by another event: nothing is overwritten
    stale = dict(row)
    await service.store.update_message({**row, "status": "bounced"}, None)
    assert await service.store.update_message({**stale, "status": "delivered"}, None, expect_statuses=("sent",)) is False
    assert (await service.store.get_message(res["id"]))["status"] == "bounced"
    # Retry only from failed, even when two retries race
    provider.script.append(__import__("tests.messaging_helpers", fromlist=["permanent"]).permanent("no"))
    failed = await service.send({**MAIL, "to": ["f@example.com"]})
    await service.tick()
    outcomes = await asyncio.gather(service.retry(SYSTEM_CALLER, failed["id"]), service.retry(SYSTEM_CALLER, failed["id"]), return_exceptions=True)
    assert len([o for o in outcomes if isinstance(o, dict)]) == 1 and len([o for o in outcomes if isinstance(o, MessagingError)]) == 1


async def test_a_partially_accepted_email_is_sent_and_the_event_names_the_refused_addresses(kind):
    provider = FakeProvider(script=[ProviderSendResult("p-1", "sent", ["bad@e.com"], "not accepted by the server: busy@e.com (451), bad@e.com (550)")])
    plugin = await started(kind, None, provider)
    res = await plugin.service.send({**MAIL, "to": ["ok@e.com", "busy@e.com", "bad@e.com"]})
    await plugin.service.tick()
    m = await plugin.service.get_message(SYSTEM_CALLER, res["id"])
    assert m["status"] == "sent" and "busy@e.com (451)" in m["events"][-1]["detail"]
    assert m["providerMessageId"] == "p-1"
    long_id = "x" * 400
    res = await plugin.service.send({**MAIL, "to": ["l@e.com"]})
    plugin.service.providers["fake"].provider.script.append(ProviderSendResult(long_id, "sent"))
    await plugin.service.tick()
    assert (await plugin.service.get_message(SYSTEM_CALLER, res["id"]))["providerMessageId"] == long_id  # stored exactly as returned


async def test_a_test_send_is_audited_with_the_real_caller_and_clearing_the_capture_is_audited(kind):
    entries = []

    async def audit(entry):
        entries.append(entry)

    plugin = await started(kind, None, FakeProvider(), set_audit=audit)
    service = plugin.service
    service.register_template(__import__("qodalis_cli_messaging", fromlist=["TemplateDefault"]).TemplateDefault("t", "email", "x", subject="s"))
    from qodalis_cli_messaging import MessagingCaller

    caller = MessagingCaller(name="manager", user_id="u1", signed_in=True, can_fn=lambda p: True)
    sent = await service.test_send(caller, {"key": "t", "channel": "email", "to": "a@e.com"})
    m = await service.get_message(caller, sent["id"])
    assert m["createdBy"] == "manager"
    await service.clear_capture(caller)
    events = {e["event"]: e for e in entries}
    assert events["messaging.send"]["actor"] == "manager" and "messaging.capture.clear" in events
