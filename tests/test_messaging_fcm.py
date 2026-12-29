"""The FCM provider on recorded responses (httpx.MockTransport, never the network)."""

from __future__ import annotations

import base64
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from qodalis_server_messaging.model import OutboundMessage, ProviderDeps, ProviderError, ProviderSettingsError
from qodalis_server_messaging_fcm import PROVIDER_TYPE

FIXTURES = Path(__file__).parent / "fixtures" / "messaging"
_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PRIVATE_PEM = _KEY.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
ACCOUNT = {"project_id": "demo-project", "client_email": "sa@demo-project.iam.gserviceaccount.com", "private_key": PRIVATE_PEM}
ACCOUNT_JSON = json.dumps(ACCOUNT)
T0 = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text()


def unb64(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


class Harness:
    def __init__(self, sends=None, tokens=None, allow_files=True, account=ACCOUNT_JSON):
        self.calls: list[httpx.Request] = []
        self.now = T0
        self.sends = list(sends or [(200, fixture("fcm-send-ok.json"), {})])
        self.tokens = list(tokens or [(200, json.dumps({"access_token": "ya29.token-1", "expires_in": 3600}), {})])
        self.n = 0
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))
        self.deps = ProviderDeps(http=self.client, now=lambda: self.now, allow_files=allow_files)
        self.provider = PROVIDER_TYPE.create("fcm", {"serviceAccount": account}, self.deps)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if "messages:send" in str(request.url):
            sends = self.of("messages:send")
            item = self.sends[min(len(sends) - 1, len(self.sends) - 1)]
        else:
            self.n += 1
            item = self.tokens[min(self.n - 1, len(self.tokens) - 1)]
            if self.n > len(self.tokens) and len(self.tokens) == 1:  # a single recorded token: later ones are numbered
                item = (200, json.dumps({"access_token": f"ya29.token-{self.n}", "expires_in": 3600}), {})
        if isinstance(item, Exception):
            raise item
        status, body, headers = item
        return httpx.Response(status, content=body, headers=headers)

    def of(self, what: str) -> list[httpx.Request]:
        if what == "oauth2":
            return [c for c in self.calls if "messages:send" not in str(c.url)]
        return [c for c in self.calls if what in str(c.url)]


def msg(**kw) -> OutboundMessage:
    base = dict(id="m1", channel="push", to=["tok-1"])
    base.update(kw)
    return OutboundMessage(**base)


async def test_signs_assertion_sends_data_as_strings_and_caches_token():
    h = Harness(tokens=[(200, json.dumps({"access_token": "ya29.token-1", "expires_in": 3600}), {}),
                        (200, json.dumps({"access_token": "ya29.token-2", "expires_in": 3600}), {})])
    result = await h.provider.send(msg(subject="Title", text="Body", data={"n": 5, "s": "x", "o": {"a": 1}}, priority="high"))
    assert "projects/demo-project/messages/" in result.provider_message_id
    assert result.status == "sent" and result.invalid_addresses is None
    oauth = h.of("oauth2")[0]
    form = parse_qs(oauth.content.decode())
    assert form["grant_type"] == ["urn:ietf:params:oauth:grant-type:jwt-bearer"]
    header, claims, sig = form["assertion"][0].split(".")
    assert json.loads(unb64(header)) == {"alg": "RS256", "typ": "JWT"}
    c = json.loads(unb64(claims))
    assert c["iss"] == ACCOUNT["client_email"] and c["scope"] == "https://www.googleapis.com/auth/firebase.messaging"
    assert c["aud"] == "https://oauth2.googleapis.com/token" and c["iat"] == int(T0.timestamp())
    _KEY.public_key().verify(unb64(sig), f"{header}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256())
    send = h.of("messages:send")[0]
    assert str(send.url) == "https://fcm.googleapis.com/v1/projects/demo-project/messages:send"
    assert send.headers["authorization"] == "Bearer ya29.token-1"
    assert json.loads(send.content) == {"message": {"token": "tok-1", "notification": {"title": "Title", "body": "Body"},
                                                     "data": {"n": "5", "s": "x", "o": '{"a":1}'}, "android": {"priority": "HIGH"}}}
    await h.provider.send(msg())
    assert len(h.of("oauth2")) == 1  # cached
    h.now = T0 + timedelta(seconds=3600 - 59)  # inside the 60 s margin: refreshed
    await h.provider.send(msg())
    assert len(h.of("oauth2")) == 2
    assert h.of("messages:send")[-1].headers["authorization"] == "Bearer ya29.token-2"


async def test_token_kept_until_expiry_minus_60s():
    h = Harness()
    await h.provider.send(msg())
    h.now = T0 + timedelta(seconds=3600 - 61)
    await h.provider.send(msg())
    assert len(h.of("oauth2")) == 1


def reject_with(h: Harness):
    async def run(m=None):
        with pytest.raises(ProviderError) as info:
            await h.provider.send(m or msg(to=["tok-x"]))
        return info.value
    return run


async def test_error_mapping():
    h = Harness(sends=[
        (404, fixture("fcm-error-unregistered.json"), {}),
        (400, fixture("fcm-error-invalid-token.json"), {}),
        (400, fixture("fcm-error-invalid-payload.json"), {}),
        (503, fixture("fcm-error-unavailable.json"), {}),
        (429, fixture("fcm-error-quota.json"), {"retry-after": "30"}),
        (500, "oops", {}),
        (418, "{}", {}),
        httpx.ReadTimeout("slow"),
        httpx.ConnectError("down"),
    ])
    run = reject_with(h)
    e = await run()
    assert (e.permanent, e.code, e.invalid_addresses) == (True, "UNREGISTERED", ["tok-x"])
    e = await run()
    assert (e.permanent, e.code, e.invalid_addresses) == (True, "INVALID_ARGUMENT", ["tok-x"])
    e = await run()
    assert (e.permanent, e.code, e.invalid_addresses) == (True, "INVALID_ARGUMENT", [])
    e = await run()
    assert (e.permanent, e.code) == (False, "UNAVAILABLE")
    e = await run()
    assert (e.permanent, e.code, e.retry_after_seconds) == (False, "QUOTA_EXCEEDED", 30)
    e = await run()
    assert (e.permanent, e.code) == (False, "http_500")
    e = await run()
    assert (e.permanent, e.code) == (True, "http_418")
    e = await run()
    assert (e.permanent, e.code) == (False, "network")
    e = await run()
    assert (e.permanent, e.code) == (False, "network")


async def test_401_refetches_token_once_then_is_temporary():
    h = Harness(sends=[(401, '{"error":{"code":401,"status":"UNAUTHENTICATED"}}', {}), (200, fixture("fcm-send-ok.json"), {})])
    await h.provider.send(msg(to=["t"]))
    kinds = ["oauth" if "messages:send" not in str(c.url) else c.headers["authorization"] for c in h.calls]
    assert kinds == ["oauth", "Bearer ya29.token-1", "oauth", "Bearer ya29.token-2"]
    h2 = Harness(sends=[(401, "{}", {})])
    e = await reject_with(h2)()
    assert e.permanent is False
    assert len(h2.of("oauth2")) == 2 and len(h2.of("messages:send")) == 2


async def test_403_is_temporary_and_drops_the_token():
    h = Harness(sends=[(403, '{"error":{"status":"PERMISSION_DENIED"}}', {}), (200, fixture("fcm-send-ok.json"), {})])
    e = await reject_with(h)()
    assert e.permanent is False
    await h.provider.send(msg())
    assert len(h.of("oauth2")) == 2


async def test_several_tokens_partial_and_all_failed():
    ok = (200, fixture("fcm-send-ok.json"), {})
    h = Harness(sends=[ok, (404, fixture("fcm-error-unregistered.json"), {}), ok])
    result = await h.provider.send(msg(to=["good-1", "dead", "good-2"]))
    assert result.invalid_addresses == ["dead"]
    assert len(h.of("messages:send")) == 3
    dead = (404, fixture("fcm-error-unregistered.json"), {})
    e = await reject_with(Harness(sends=[dead]))(msg(to=["a", "b"]))
    assert e.permanent and e.invalid_addresses == ["a", "b"]
    temp = Harness(sends=[ok, (503, fixture("fcm-error-unavailable.json"), {})])
    assert (await reject_with(temp)(msg(to=["a", "b"]))).permanent is False


async def test_test_fetches_a_token_and_reports_failures():
    h = Harness()
    await h.provider.test()
    assert len(h.of("oauth2")) == 1
    bad = Harness(tokens=[(400, '{"error":"invalid_grant"}', {})])
    with pytest.raises(ProviderError, match="HTTP 400"):
        await bad.provider.test()
    net = Harness(tokens=[httpx.ConnectError("down")])
    with pytest.raises(ProviderError) as info:
        await net.provider.test()
    assert info.value.permanent is False


async def test_overrides_and_token_uri():
    h = Harness()
    custom = PROVIDER_TYPE.create("f", {"serviceAccount": json.dumps({**ACCOUNT, "token_uri": "https://tokens.example/t"}),
                                        "baseUrl": "https://fcm.example/"}, h.deps)
    await custom.send(msg())
    assert str(h.calls[0].url) == "https://tokens.example/t"
    assert str(h.calls[1].url) == "https://fcm.example/v1/projects/demo-project/messages:send"
    h2 = Harness()
    p = PROVIDER_TYPE.create("f", {"serviceAccount": ACCOUNT_JSON, "tokenUrl": "https://other.example/oauth2"}, h2.deps)
    await p.test()
    assert str(h2.calls[0].url) == "https://other.example/oauth2"


def test_settings_validation(tmp_path):
    deps = Harness().deps
    for bad in ["not json", "", "{}", "[1]", json.dumps({"project_id": "x"}),
                json.dumps({**ACCOUNT, "client_email": ""}), json.dumps({k: v for k, v in ACCOUNT.items() if k != "private_key"}),
                json.dumps({k: v for k, v in ACCOUNT.items() if k != "project_id"}),
                json.dumps({**ACCOUNT, "private_key": "not a key"}), "/no/such/file.json"]:
        with pytest.raises(ProviderSettingsError) as info:
            PROVIDER_TYPE.create("f", {"serviceAccount": bad}, deps)
        assert str(info.value) == "invalid settings: serviceAccount"
    with pytest.raises(ProviderSettingsError):
        PROVIDER_TYPE.create("f", {}, deps)


def test_file_path_only_when_allowed(tmp_path):
    path = tmp_path / "sa.json"
    path.write_text(ACCOUNT_JSON)
    refused = Harness(allow_files=False, account=ACCOUNT_JSON).deps
    with pytest.raises(ProviderSettingsError) as info:
        PROVIDER_TYPE.create("f", {"serviceAccount": str(path)}, refused)
    assert str(path) not in str(info.value)
    assert PROVIDER_TYPE.create("f", {"serviceAccount": str(path)}, Harness().deps).id == "f"


def test_type_definition():
    assert PROVIDER_TYPE.type == "fcm" and tuple(PROVIDER_TYPE.channels) == ("push",)
    sa = PROVIDER_TYPE.settings[0]
    assert (sa.key, sa.type, sa.required, sa.secret) == ("serviceAccount", "text", True, True)


async def test_configuration_errors_do_not_suppress_tokens():
    h = Harness(sends=[
        (404, '{"error":{"code":404,"status":"NOT_FOUND","message":"Requested entity was not found."}}', {}),
        (404, fixture("fcm-error-unregistered.json"), {}),
        (403, '{"error":{"code":403,"status":"PERMISSION_DENIED","details":[{"errorCode":"SENDER_ID_MISMATCH"}]}}', {}),
        (400, fixture("fcm-error-invalid-payload.json"), {}),
        (400, fixture("fcm-error-invalid-token.json"), {}),
    ])
    run = reject_with(h)
    e = await run()
    assert (e.permanent, e.invalid_addresses) == (False, None)
    e = await run()
    assert (e.permanent, e.code, e.invalid_addresses) == (True, "UNREGISTERED", ["tok-x"])
    e = await run()
    assert (e.permanent, e.code, e.invalid_addresses) == (False, "SENDER_ID_MISMATCH", None)
    e = await run()
    assert (e.permanent, e.invalid_addresses) == (True, [])
    e = await run()
    assert (e.permanent, e.invalid_addresses) == (True, ["tok-x"])


async def test_overall_deadline_is_a_temporary_timeout():
    import asyncio

    h = Harness()
    h.deps.timeout = 0.05

    async def slow(request):
        await asyncio.sleep(1)
        return httpx.Response(200, json={})

    h.provider._deps.http = httpx.AsyncClient(transport=httpx.MockTransport(slow))
    e = await reject_with(h)()
    assert (e.permanent, e.code) == (False, "timeout")
