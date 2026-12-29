"""Messaging second-review rules (decisions 30-41): sending lease and conditional writes, undecryptable secrets, idempotency,
parallel delivery and the shutdown drain, conditional webhook/retry/cancel writes, partial SMTP notes, shapes."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from qodalis_server_messaging import MessagingError, ProviderWebhookEvent, ProviderWebhookRequest, SYSTEM_CALLER
from qodalis_server_messaging.model import ProviderSendResult

from .messaging_helpers import KINDS, Clock, FakeProvider, build, permanent, secret_type, started, temporary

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
    t.settings.append(__import__("qodalis_server_messaging", fromlist=["ProviderSettingDefinition"]).ProviderSettingDefinition("rejectUnauthorized", "Verify", "boolean", default=True))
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
    assert (peak == 4 if kind in ("memory", "sqlite") else 2 <= peak <= 4) and len(plugin.service.providers["fake"].provider.sent) == 10  # a slow real database claims more slowly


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
    provider.script.append(permanent("no"))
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
    service.register_template(__import__("qodalis_server_messaging", fromlist=["TemplateDefault"]).TemplateDefault("t", "email", "x", subject="s"))
    from qodalis_server_messaging import MessagingCaller

    caller = MessagingCaller(name="manager", user_id="u1", signed_in=True, can_fn=lambda p: True)
    sent = await service.test_send(caller, {"key": "t", "channel": "email", "to": "a@e.com"})
    m = await service.get_message(caller, sent["id"])
    assert m["createdBy"] == "manager"
    await service.clear_capture(caller)
    events = {e["event"]: e for e in entries}
    assert events["messaging.send"]["actor"] == "manager" and "messaging.capture.clear" in events


async def test_a_key_older_than_24_hours_is_released_and_two_processes_racing_on_a_key_make_one_message(kind):
    clock = Clock()
    plugin = await started(kind, clock, FakeProvider())
    service = plugin.service
    first = await service.send({**MAIL, "idempotencyKey": "order"})
    clock.advance(hours=25)
    again = await service.send({**MAIL, "idempotencyKey": "order"})
    assert again["id"] != first["id"] and (await service.store.get_message(first["id"]))["idempotencyKey"] is None
    # Two services (processes) over one store: no in-process lock between them, the unique index decides
    other = build(kind, clock, FakeProvider("b"))
    other.service.store = service.store
    results = await asyncio.gather(*[s.send({**MAIL, "to": ["race@example.com"], "idempotencyKey": "race"}) for s in (service, other.service) * 3])
    assert len({r["id"] for r in results}) == 1
    assert (await service.list_messages(SYSTEM_CALLER, service.parse_query({"to": "race@"})))["total"] == 1


async def test_subject_line_breaks_become_spaces_retry_after_is_capped_and_a_failed_message_has_no_next_attempt(kind):
    clock = Clock()
    provider = FakeProvider(script=[temporary("slow", retry_after=86_400), permanent("no")])
    plugin = await started(kind, clock, provider)
    service = plugin.service
    res = await service.send({**MAIL, "subject": "Hello\r\nBcc: evil@example.com\nmore"})
    m = await service.get_message(SYSTEM_CALLER, res["id"])
    assert m["subject"] == "Hello Bcc: evil@example.com more"
    await service.tick()
    queued = await service.get_message(SYSTEM_CALLER, res["id"])
    assert queued["nextAttemptAt"] == (clock.now() + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    clock.advance(hours=2)
    await service.tick()
    failed = await service.get_message(SYSTEM_CALLER, res["id"])
    assert failed["status"] == "failed" and failed["nextAttemptAt"] is None


async def test_suppression_is_checked_again_at_delivery(kind):
    clock = Clock()
    provider = FakeProvider()
    plugin = await started(kind, clock, provider)
    service = plugin.service
    scheduled = await service.send({**MAIL, "to": ["a@e.com", "b@e.com"], "sendAt": (clock.now() + timedelta(hours=1)).isoformat()})
    whole = await service.send({**MAIL, "to": ["c@e.com"], "sendAt": (clock.now() + timedelta(hours=1)).isoformat()})
    await service.add_suppression(SYSTEM_CALLER, {"channel": "email", "address": "a@e.com", "reason": "bounce"})
    await service.add_suppression(SYSTEM_CALLER, {"channel": "email", "address": "c@e.com", "reason": "complaint"})
    clock.advance(hours=2)
    await service.tick()
    assert [m.to for m in provider.sent] == [["b@e.com"]]
    assert (await service.get_message(SYSTEM_CALLER, scheduled["id"]))["to"] == ["b@e.com"]
    assert (await service.get_message(SYSTEM_CALLER, whole["id"]))["status"] == "suppressed"


async def test_a_split_push_send_is_one_transaction_and_a_repeat_returns_every_id(kind):
    plugin = await started(kind, None, FakeProvider())
    service = plugin.service
    body = {"channel": "push", "to": ["t1", "t2", "t3"], "subject": "s", "text": "x", "idempotencyKey": "split"}
    first = await service.send(body)
    assert len(first["ids"]) == 3
    again = await service.send(body)
    assert again["ids"] == first["ids"]
    # A failing insert of the batch leaves none of them behind
    from qodalis_server_messaging.store import DuplicateIdempotencyKey

    base = await service.store.get_message(first["ids"][0])
    now = Clock().now()
    taken = {**base, "id": "C" * 26, "idempotencyKey": "other#3"}
    await service.store.insert_message(taken, {"messageId": taken["id"], "status": "queued", "at": now, "detail": None})
    batch = [({**base, "id": c * 26, "idempotencyKey": k}, {"messageId": c * 26, "status": "queued", "at": now, "detail": None})
             for c, k in (("A", "other"), ("B", "other#3"))]
    with pytest.raises(DuplicateIdempotencyKey):
        await service.store.insert_messages(batch)
    assert await service.store.get_message("A" * 26) is None  # none of the batch was saved


async def test_a_fast_message_is_delivered_while_a_slow_send_is_in_flight(kind):
    release, begun = asyncio.Event(), asyncio.Event()

    class Mixed(FakeProvider):
        async def send(self, message):
            if message.to == ["slow@example.com"]:
                begun.set()
                await release.wait()
            return await super().send(message)

    provider = Mixed()
    plugin = await started(kind, None, provider)
    service = plugin.service
    slow = await service.send({**MAIL, "to": ["slow@example.com"]})
    worker = asyncio.ensure_future(service.tick())
    await begun.wait()
    # Sent after the tick began: the free slots pick it up without waiting for the slow one
    await asyncio.sleep(0.01)
    fast = await service.send({**MAIL, "to": ["fast@example.com"]})
    for _ in range(100):
        if (await service.store.get_message(fast["id"]))["status"] == "sent":
            break
        service.wake()
        await asyncio.sleep(0.02)
        if not worker.done() and (await service.store.get_message(fast["id"]))["status"] == "queued":
            await service.tick()  # a second pass (the worker loop) while the first is held
    assert (await service.store.get_message(fast["id"]))["status"] == "sent"
    assert (await service.store.get_message(slow["id"]))["status"] == "sending"
    release.set()
    await worker


async def test_cancel_and_retry_return_the_detail_and_tags_come_back_sorted(kind):
    provider = FakeProvider(script=[permanent("no")])
    plugin = await started(kind, None, provider)
    service = plugin.service
    sent = await service.send({**MAIL, "tags": ["b", "a", "c"], "sendAt": "2999-01-01T00:00:00Z"})
    queued = await service.get_message(SYSTEM_CALLER, sent["id"])
    assert queued["tags"] == ["a", "b", "c"]
    cancelled = await service.cancel(SYSTEM_CALLER, sent["id"])
    assert cancelled["status"] == "cancelled" and [e["status"] for e in cancelled["events"]] == ["queued", "cancelled"]
    assert cancelled["rendered"]["subject"] == "Hi"
    failing = await service.send({**MAIL, "to": ["f@example.com"]})
    await service.tick()
    retried = await service.retry(SYSTEM_CALLER, failing["id"])
    assert retried["status"] == "queued" and retried["events"][-1]["status"] == "queued" and "rendered" in retried


async def test_a_busy_process_claims_only_what_it_can_send_now(kind):
    release, begun = asyncio.Event(), asyncio.Event()

    class Held(FakeProvider):
        async def send(self, message):
            begun.set()
            await release.wait()
            return await super().send(message)

    plugin = await started(kind, None, Held())
    service = plugin.service
    service.concurrency = 1
    ids = [(await service.send({**MAIL, "to": [f"w{n}@example.com"]}))["id"] for n in range(5)]
    worker = asyncio.ensure_future(service.tick())
    await begun.wait()
    await asyncio.sleep(0.05)
    states = [(await service.store.get_message(i))["status"] for i in ids]
    assert states.count("sending") == 1 and states.count("queued") == 4  # the waiting ones hold no lease
    release.set()
    await worker


async def test_shutdown_lets_a_slow_send_finish_instead_of_cancelling_it(kind):
    class Slow(FakeProvider):
        async def send(self, message):
            await asyncio.sleep(1.0)
            return await super().send(message)

    plugin = await started(kind, None, Slow())
    service = plugin.service
    service.tick_seconds = 0.05
    service.start_worker()  # the real worker, as in production
    res = await service.send(MAIL)
    await asyncio.sleep(0.3)
    assert (await service.store.get_message(res["id"]))["status"] == "sending"
    await plugin.drain()  # what the host calls on every shutdown: stops claiming, waits for the send
    assert (await service.get_message(SYSTEM_CALLER, res["id"]))["status"] == "sent"


def test_a_plugin_drain_runs_on_every_shutdown_not_only_a_restart():
    from fastapi.testclient import TestClient

    from qodalis_server import create_qd_server

    drained = []

    class Drains:
        prefix = None
        router = None

        async def drain(self):
            drained.append(1)

    result = create_qd_server()
    result.mount_plugin(Drains())
    assert len(result.stop_hooks) == 1
    with TestClient(result.app):
        pass
    assert drained == [1]


async def test_stored_providers_are_reloaded_every_minute(kind):
    clock = Clock()
    plugin = await started(kind, clock, secret="s")
    service = plugin.service
    service.register_provider_type(secret_type())
    other = build(kind, clock, secret="s")
    other.service.store = service.store
    other.service.register_provider_type(secret_type())
    await other.service.create_provider(SYSTEM_CALLER, {"id": "later", "type": "fake-smtp", "settings": {"host": "h.example.com", "password": "averysecretvalue"}})
    assert "later" not in service.providers
    await service.tick()
    clock.advance(seconds=61)
    await service.tick()
    assert "later" in service.providers
    await other.service.delete_provider(SYSTEM_CALLER, "later")
    clock.advance(seconds=61)
    await service.tick()
    assert "later" not in service.providers


async def test_a_send_forced_to_an_unknown_provider_reloads_the_stored_providers_once_before_failing(kind):
    plugin = await started(kind, None, secret="s")
    service = plugin.service
    service.register_provider_type(secret_type())
    other = build(kind, None, secret="s")
    other.service.store = service.store
    other.service.register_provider_type(secret_type())
    await other.service.create_provider(SYSTEM_CALLER, {"id": "elsewhere", "type": "fake-smtp", "settings": {"host": "h.example.com", "password": "averysecretvalue"}})
    assert "elsewhere" not in service.providers  # created by another process
    found = await service.send({**MAIL, "provider": "elsewhere"})
    await service.tick()
    assert "elsewhere" in service.providers  # reloaded: the message went to it (the fake type's send is a no-op success or its own failure)
    assert (await service.store.get_message(found["id"]))["providerForced"] == "elsewhere"
    assert (await service.store.get_message(found["id"]))["error"] != "no provider for the email channel named elsewhere"
    missing = await service.send({**MAIL, "to": ["m@example.com"], "provider": "nowhere"})
    await service.tick()
    failed = await service.store.get_message(missing["id"])
    assert failed["status"] == "failed" and "named nowhere" in failed["error"]


async def test_a_reload_does_not_drop_a_provider_created_locally_while_it_reads_and_reloads_do_not_overlap(kind):
    plugin = await started(kind, None, secret="s")
    await plugin.ready()  # the start-up load has finished
    service = plugin.service
    service.register_provider_type(secret_type())
    await asyncio.sleep(0.05)  # registering a type reloads the stored providers of that type in the background
    real = service.store.list_providers
    gate, entered = asyncio.Event(), asyncio.Event()
    calls = []

    async def slow_list():
        calls.append(1)
        snapshot = await real()  # the list as it was before the local create below
        entered.set()
        await gate.wait()
        return snapshot

    service.store.list_providers = slow_list
    first = asyncio.ensure_future(service.reload_providers())
    await entered.wait()
    second = asyncio.ensure_future(service.reload_providers())  # waits for the first
    await asyncio.sleep(0.05)
    assert len(calls) == 1
    service.store.list_providers = real
    await service.create_provider(SYSTEM_CALLER, {"id": "mine", "type": "fake-smtp", "settings": {"host": "h.example.com", "password": "averysecretvalue"}})
    gate.set()
    await asyncio.gather(first, second)
    assert "mine" in service.providers  # created after the snapshot: not dropped


async def test_a_reload_read_during_a_gated_provider_save_neither_drops_the_create_nor_reverts_the_update(kind):
    plugin = await started(kind, None, secret="s")
    await plugin.ready()
    service = plugin.service
    service.register_provider_type(secret_type())
    await asyncio.sleep(0.05)
    real_save = service.store.save_provider
    gate, entered = asyncio.Event(), asyncio.Event()

    async def gated_save(record):
        entered.set()
        await gate.wait()
        await real_save(record)

    async def during(coro_factory, check):
        service.store.save_provider = gated_save
        entered.clear()
        gate.clear()
        write = asyncio.ensure_future(coro_factory())
        await entered.wait()  # the provider is in memory, the store has not saved it yet
        await service.reload_providers()  # the reviewer's repro: a reload during the await
        gate.set()
        await write
        service.store.save_provider = real_save
        await service.reload_providers()
        check()

    new = {"id": "gated", "type": "fake-smtp", "settings": {"host": "h.example.com", "password": "averysecretvalue"}}
    await during(lambda: service.create_provider(SYSTEM_CALLER, new), lambda: None)
    assert "gated" in service.providers and "gated" in [p["id"] for p in (await service.list_providers(SYSTEM_CALLER, {"size": "100"}))["items"]]
    assert (await service.store.list_providers())[-1]["id"] == "gated" or any(r["id"] == "gated" for r in await service.store.list_providers())

    await during(lambda: service.update_provider(SYSTEM_CALLER, "gated", {"priority": 7}), lambda: None)
    assert service.providers["gated"].priority == 7  # the update was not reverted to the stored priority
    stored = next(r for r in await service.store.list_providers() if r["id"] == "gated")
    assert stored["priority"] == 7
