"""The Resend provider on recorded responses (httpx.MockTransport, never the network)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

_PLUGIN = Path(__file__).resolve().parent.parent / "plugins" / "messaging-resend"
if str(_PLUGIN) not in sys.path:
    sys.path.insert(0, str(_PLUGIN))

from qodalis_server_messaging.model import (  # noqa: E402
    MessagingError, OutboundMessage, ProviderDeps, ProviderError, ProviderSettingsError, ProviderWebhookRequest,
)
from qodalis_server_messaging_resend import PROVIDER_TYPE  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "messaging"
NOW = datetime(2026, 12, 14, 10, 0, 0, tzinfo=timezone.utc)
CLOCK = {"now": NOW}
SETTINGS = {"apiKey": "re_key_123456", "from": "Qodalis <noreply@example.com>",
            "webhookSecret": "whsec_" + base64.b64encode(b"signing-key-bytes").decode()}
MSG_ID = "49a3999c-0ce1-4ea6-ab68-afcd6dc2e794"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text("utf8")


def make(answers, settings=None, timeout=30.0):
    """answers: list of (status, body, headers) or Exception, consumed in order (the last repeats)."""
    calls: list[httpx.Request] = []
    state = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        answer = answers[min(state["n"], len(answers) - 1)]
        state["n"] += 1
        if isinstance(answer, Exception):
            raise answer
        status, body, headers = (list(answer) + [None, None])[:3] if isinstance(answer, tuple) else (200, "", None)
        return httpx.Response(status, content=body or "", headers=headers or {})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    deps = ProviderDeps(http=client, now=lambda: CLOCK["now"], timeout=timeout)
    return PROVIDER_TYPE.create("resend", SETTINGS if settings is None else settings, deps), calls


def msg(**extra) -> OutboundMessage:
    return OutboundMessage(id="M1", channel="email", to=["ana@example.com"], subject="Hello", text="Body", **extra)


async def rejection(coro) -> ProviderError:
    with pytest.raises(ProviderError) as info:
        await coro
    return info.value


async def test_send_ok_with_key_idempotency_and_body():
    p, calls = make([(200, fixture("resend-send-ok.json"), None)])
    result = await p.send(msg(html="<p>x</p>", headers={"List-Unsubscribe": "<https://u>"}, tags=["order"]))
    assert (result.provider_message_id, result.status) == (MSG_ID, "sent")
    assert str(calls[0].url) == "https://api.resend.com/emails"
    assert calls[0].headers["authorization"] == "Bearer re_key_123456"
    assert calls[0].headers["idempotency-key"] == "M1"
    assert json.loads(calls[0].content) == {
        "from": "Qodalis <noreply@example.com>", "to": ["ana@example.com"], "subject": "Hello", "text": "Body", "html": "<p>x</p>",
        "headers": {"List-Unsubscribe": "<https://u>"}, "tags": [{"name": "tag", "value": "order"}]}


async def test_custom_base_url():
    p, calls = make([(200, fixture("resend-send-ok.json"), None)], {**SETTINGS, "baseUrl": "https://eu.example.com//"})
    await p.send(msg())
    assert str(calls[0].url) == "https://eu.example.com/emails"


async def test_429_retry_after():
    p, _ = make([(429, fixture("resend-error-rate-limit.json"), {"retry-after": "2"})])
    err = await rejection(p.send(msg()))
    assert err.permanent is False and err.retry_after_seconds == 2 and err.code == "http_429"
    assert "Too many" not in str(err)


async def test_5xx_temporary():
    p, _ = make([(500, '{"message":"boom"}', None)])
    err = await rejection(p.send(msg()))
    assert err.permanent is False and err.code == "http_500" and err.retry_after_seconds is None


async def test_401_temporary():
    p, _ = make([(401, '{"message":"API key is invalid"}', None)])
    err = await rejection(p.send(msg()))
    assert err.permanent is False and err.code == "http_401"


async def test_422_invalid_recipient_permanent_with_address():
    p, _ = make([(422, fixture("resend-error-invalid-to.json"), None)])
    err = await rejection(p.send(msg()))
    assert err.permanent is True and err.code == "invalid_to_address" and err.invalid_addresses == ["ana@example.com"]


async def test_422_other_validation_permanent_without_address():
    p, _ = make([(422, '{"name":"validation_error","message":"Missing `subject` field."}', None)])
    err = await rejection(p.send(msg()))
    assert err.permanent is True and err.code == "validation_error" and err.invalid_addresses is None


async def test_timeout_and_network_temporary():
    p, _ = make([httpx.ConnectTimeout("slow")])
    err = await rejection(p.send(msg()))
    assert err.permanent is False and err.code == "timeout"
    p, _ = make([httpx.ConnectError("down")])
    err = await rejection(p.send(msg()))
    assert err.permanent is False and err.code == "network"


async def test_test_checks_the_key():
    p, calls = make([(200, '{"data":[]}', None)])
    await p.test()
    assert calls[0].method == "GET" and calls[0].url.path == "/domains"
    p, _ = make([(401, "", None)])
    with pytest.raises(ProviderError, match="API key is not valid"):
        await p.test()


@pytest.fixture(autouse=True)
def _reset_clock():
    CLOCK["now"] = NOW
    yield
    CLOCK["now"] = NOW


def sign(msg_id: str, ts: str, body: str, key: bytes = b"signing-key-bytes") -> str:
    return "v1," + base64.b64encode(hmac.new(key, f"{msg_id}.{ts}.{body}".encode(), hashlib.sha256).digest()).decode()


def req(body: str, **over) -> ProviderWebhookRequest:
    ts = str(int(NOW.timestamp()))
    headers = {"svix-id": "msg_1", "svix-timestamp": ts, "svix-signature": sign("msg_1", ts, body), **over}
    return ProviderWebhookRequest(headers=headers, body=body)


def parse(body: str, **over):
    p, _ = make([(200, "", None)])
    return p.parse_webhook(req(body, **over))


def status_of(fn) -> int:
    with pytest.raises(MessagingError) as info:
        fn()
    return info.value.status


def test_webhook_events():
    [e] = parse(fixture("resend-webhook-delivered.json"))
    assert (e.provider_message_id, e.status, e.address, e.hard) == (MSG_ID, "delivered", "ana@example.com", False)
    [e] = parse(fixture("resend-webhook-bounced-permanent.json"))
    assert (e.status, e.hard, e.address, e.detail) == ("bounced", True, "ana@example.com", "The recipient's email address does not exist.")
    [e] = parse(fixture("resend-webhook-bounced-transient.json"))
    assert (e.status, e.hard) == ("bounced", False)
    assert parse(fixture("resend-webhook-complained.json"))[0].status == "complained"
    e = parse(fixture("resend-webhook-delayed.json"))[0]
    assert (e.status, e.detail) == ("event", "delivery delayed")
    e = parse(fixture("resend-webhook-failed.json"))[0]
    assert (e.status, e.detail) == ("failed", "reached_daily_quota")
    assert parse(fixture("resend-webhook-opened.json")) == []


def test_webhook_one_good_signature_among_several():
    body = fixture("resend-webhook-delivered.json")
    ts = str(int(NOW.timestamp()))
    bad = "v1," + base64.b64encode(b"nope").decode()
    assert len(parse(body, **{"svix-signature": f"{bad} {sign('msg_1', ts, body)}"})) == 1


def test_webhook_refusals():
    body = fixture("resend-webhook-delivered.json")
    ts = str(int(NOW.timestamp()))
    assert status_of(lambda: parse(body, **{"svix-signature": "v1,AAAA"})) == 401
    p, _ = make([(200, "", None)])
    tampered = ProviderWebhookRequest(headers=req(body).headers, body=body.replace("delivered", "bounced"))
    assert status_of(lambda: p.parse_webhook(tampered)) == 401
    assert status_of(lambda: parse(body, **{"svix-signature": sign("msg_1", ts, body, b"other-key")})) == 401
    assert status_of(lambda: parse(body, **{"svix-id": ""})) == 401
    assert status_of(lambda: parse(body, **{"svix-signature": "v2," + sign("msg_1", ts, body)[3:]})) == 401


def test_webhook_stale_timestamp():
    body = fixture("resend-webhook-delivered.json")
    old = str(int(NOW.timestamp()) - 600)
    assert status_of(lambda: parse(body, **{"svix-timestamp": old, "svix-signature": sign("msg_1", old, body)})) == 401
    future = str(int(NOW.timestamp()) + 600)
    assert status_of(lambda: parse(body, **{"svix-timestamp": future, "svix-signature": sign("msg_1", future, body)})) == 401


def test_webhook_missing_secret():
    p, _ = make([(200, "", None)], {"apiKey": "k", "from": "f@example.com"})
    assert status_of(lambda: p.parse_webhook(req(fixture("resend-webhook-delivered.json")))) == 401


def test_settings_validation_and_definition():
    deps = ProviderDeps(http=None, now=lambda: NOW)
    with pytest.raises(ProviderSettingsError) as e:
        PROVIDER_TYPE.create("r", {"from": "f@example.com"}, deps)
    assert e.value.field == "apiKey"
    with pytest.raises(ProviderSettingsError) as e:
        PROVIDER_TYPE.create("r", {"apiKey": " ", "from": "f@example.com"}, deps)
    assert e.value.field == "apiKey"
    with pytest.raises(ProviderSettingsError) as e:
        PROVIDER_TYPE.create("r", {"apiKey": "k"}, deps)
    assert e.value.field == "from"
    assert PROVIDER_TYPE.type == "resend" and list(PROVIDER_TYPE.channels) == ["email"]
    by_key = {s.key: s for s in PROVIDER_TYPE.settings}
    assert by_key["apiKey"].secret and by_key["apiKey"].required and by_key["webhookSecret"].secret and not by_key["webhookSecret"].required
    assert by_key["baseUrl"].default == "https://api.resend.com"


def test_webhook_replay_ignored_then_processed_after_ten_minutes():
    p, _ = make([(200, "", None)])
    body = fixture("resend-webhook-delivered.json")
    assert len(p.parse_webhook(req(body))) == 1
    assert p.parse_webhook(req(body)) == []
    CLOCK["now"] = datetime.fromtimestamp(NOW.timestamp() + 540, timezone.utc)
    assert p.parse_webhook(req(body, **{"svix-timestamp": str(int(NOW.timestamp()) + 540), "svix-signature": sign("msg_1", str(int(NOW.timestamp()) + 540), body)})) == []
    CLOCK["now"] = datetime.fromtimestamp(NOW.timestamp() + 601, timezone.utc)
    ts = str(int(NOW.timestamp()) + 601)
    assert len(p.parse_webhook(req(body, **{"svix-timestamp": ts, "svix-signature": sign("msg_1", ts, body)}))) == 1


def test_webhook_bad_signature_or_body_is_not_remembered():
    p, _ = make([(200, "", None)])
    body = fixture("resend-webhook-delivered.json")
    assert status_of(lambda: p.parse_webhook(req(body, **{"svix-signature": "v1,AAAA"}))) == 401
    assert len(p.parse_webhook(req(body))) == 1
    bad = '{"type": 5}'
    assert status_of(lambda: p.parse_webhook(req(bad, **{"svix-id": "msg_2", "svix-signature": sign("msg_2", str(int(NOW.timestamp())), bad)}))) == 400
    assert status_of(lambda: p.parse_webhook(req(bad, **{"svix-id": "msg_2", "svix-signature": sign("msg_2", str(int(NOW.timestamp())), bad)}))) == 400


@pytest.mark.parametrize("body", [
    "[]", '"x"', "null", "not json", '{"data": {}}', '{"type": 5, "data": {}}', '{"type": "email.delivered", "data": []}',
    '{"type": "email.delivered", "data": {"email_id": 7}}', '{"type": "email.delivered", "data": {"email_id": "e", "to": "ana@example.com"}}',
    '{"type": "email.delivered", "data": {"email_id": "e", "to": [1]}}',
])
def test_webhook_wrong_types_are_400(body):
    assert status_of(lambda: parse(body)) == 400


def test_webhook_unknown_type_ignored():
    assert parse('{"type": "email.whatever", "data": {"email_id": "e", "to": ["a@example.com"]}}') == []


async def test_send_bounded_by_timeout():
    async def slow(request):
        await asyncio.sleep(5)
        return httpx.Response(200, json={"id": "x"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(slow))
    p = PROVIDER_TYPE.create("resend", SETTINGS, ProviderDeps(http=client, now=lambda: NOW, timeout=0.05))
    err = await rejection(p.send(msg()))
    assert err.permanent is False and err.code == "timeout"
