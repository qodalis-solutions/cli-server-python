"""The built-in webhook provider: signed JSON POST, error mapping, and the private-target guard."""

from __future__ import annotations

import hashlib
import hmac
import socket

import httpx
import pytest

from qodalis_server_messaging import OutboundMessage, ProviderDeps, ProviderError, WEBHOOK_PROVIDER_TYPE
from qodalis_server_messaging.model import ProviderSettingsError, utcnow


def provider(handler, allow_private=False, url="https://hooks.example.com/x", secret="s3cr3t"):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    deps = ProviderDeps(http=client, now=utcnow, allow_private_hosts=allow_private)
    return WEBHOOK_PROVIDER_TYPE.create("hook", {"url": url, "secret": secret}, deps)


def public_dns(monkeypatch, address="93.184.216.34"):
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, **kw: [(2, 1, 6, "", (address, port))])


MSG = OutboundMessage(id="M1", channel="chat", to=["c1"], text="hi", data={"a": 1})


async def test_posts_signed_json(monkeypatch):
    public_dns(monkeypatch)
    seen = {}

    def handler(request):
        seen["body"], seen["sig"] = request.content, request.headers["x-qd-signature"]
        return httpx.Response(200, headers={"x-message-id": "ext-1"})

    result = await provider(handler).send(MSG)
    assert result.provider_message_id == "ext-1" and result.status == "sent"
    assert seen["sig"] == "sha256=" + hmac.new(b"s3cr3t", seen["body"], hashlib.sha256).hexdigest()
    assert b'"to":["c1"]' in seen["body"]


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.5", "169.254.169.254", "192.168.1.1", "100.64.0.1", "::1", "fd00::1", "::ffff:10.0.0.1"])
async def test_private_targets_are_refused_unless_allowed(monkeypatch, address):
    public_dns(monkeypatch, address)
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200)

    with pytest.raises(ProviderError) as err:
        await provider(handler).send(MSG)
    assert not err.value.permanent and err.value.code == "blocked_target" and calls == []
    assert (await provider(handler, allow_private=True).send(MSG)).status == "sent" and len(calls) == 1


async def test_one_private_answer_among_public_ones_refuses_and_an_unresolvable_host_is_temporary(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, **kw: [(2, 1, 6, "", ("8.8.8.8", port)), (2, 1, 6, "", ("10.0.0.1", port))])
    with pytest.raises(ProviderError, match="not a public"):
        await provider(lambda r: httpx.Response(200)).send(MSG)

    def fail(host, port, **kw):
        raise socket.gaierror("nope")

    monkeypatch.setattr(socket, "getaddrinfo", fail)
    with pytest.raises(ProviderError) as err:
        await provider(lambda r: httpx.Response(200)).send(MSG)
    assert not err.value.permanent


async def test_status_mapping_and_redirects_are_not_followed(monkeypatch):
    public_dns(monkeypatch)
    for status, permanent in ((500, False), (429, False), (408, False), (400, True), (404, True), (302, True)):
        with pytest.raises(ProviderError) as err:
            await provider(lambda r, s=status: httpx.Response(s, headers={"retry-after": "7", "location": "http://127.0.0.1/"})).send(MSG)
        assert err.value.permanent is permanent, status
    with pytest.raises(ProviderError) as err:
        await provider(lambda r: httpx.Response(429, headers={"retry-after": "7"})).send(MSG)
    assert err.value.retry_after_seconds == 7

    def boom(request):
        raise httpx.ConnectTimeout("t")

    with pytest.raises(ProviderError) as err:
        await provider(boom).send(MSG)
    assert err.value.code == "timeout" and not err.value.permanent


def test_settings_are_validated():
    deps = ProviderDeps(http=None, now=utcnow)
    for settings in ({}, {"url": "ftp://x"}, {"url": "nonsense"}):
        with pytest.raises(ProviderSettingsError):
            WEBHOOK_PROVIDER_TYPE.create("h", settings, deps)


async def test_the_connection_goes_to_the_checked_address_with_the_original_host_and_sni(monkeypatch):
    public_dns(monkeypatch, "93.184.216.34")
    seen = {}

    def handler(request):
        seen["url"], seen["host"], seen["sni"] = str(request.url), request.headers["host"], request.extensions.get("sni_hostname")
        return httpx.Response(200)

    await provider(handler, url="https://hooks.example.com:8443/x?y=1").send(MSG)
    assert seen["url"] == "https://93.184.216.34:8443/x?y=1" and seen["host"] == "hooks.example.com:8443" and seen["sni"] == "hooks.example.com"
    # A second DNS answer (rebinding) changes nothing: the lookup happens once, before the connection
    answers = iter(["93.184.216.34", "10.0.0.1"])
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, **kw: [(2, 1, 6, "", (next(answers), port))])
    await provider(handler).send(MSG)
    assert seen["url"].startswith("https://93.184.216.34/")
    # With private hosts allowed the URL is used as given
    await provider(handler, allow_private=True, url="http://localhost:9/x").send(MSG)
    assert seen["url"] == "http://localhost:9/x"
