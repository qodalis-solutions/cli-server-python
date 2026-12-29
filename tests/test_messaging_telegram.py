"""The Telegram provider on recorded responses (httpx.MockTransport, never the network)."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "messaging"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "messaging-telegram"))

from qodalis_server_messaging.model import OutboundMessage, ProviderDeps, ProviderError, ProviderSettingsError  # noqa: E402
from qodalis_server_messaging_telegram import PROVIDER_TYPE  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "messaging"
TOKEN = "123:SECRET-TOKEN"


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def make(answers, settings=None):
    """answers: list of (status, body dict) or an Exception, consumed in order (the last repeats)."""
    calls: list[httpx.Request] = []
    state = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        answer = answers[min(state["n"], len(answers) - 1)]
        state["n"] += 1
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer[0], json=answer[1])

    deps = ProviderDeps(http=httpx.AsyncClient(transport=httpx.MockTransport(handler)), now=lambda: datetime.now(timezone.utc))
    return PROVIDER_TYPE.create("tg", settings or {"botToken": TOKEN}, deps), calls


def msg(**extra) -> OutboundMessage:
    base = dict(id="M1", channel="chat", to=["123456"], subject=None, text="Body")
    base.update(extra)
    return OutboundMessage(**base)


async def rejection(coro) -> ProviderError:
    with pytest.raises(ProviderError) as info:
        await coro
    return info.value


async def test_send_ok_and_parse_mode():
    provider, calls = make([(200, fixture("telegram-send-ok.json"))])
    result = await provider.send(msg(subject="Alert", text="*bold*", data={"parseMode": "Markdown"}))
    assert result.provider_message_id == "123456:4711" and result.status == "sent" and result.invalid_addresses is None
    assert str(calls[0].url) == f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    assert json.loads(calls[0].content) == {"chat_id": "123456", "text": "Alert\n*bold*", "parse_mode": "Markdown"}
    await provider.send(msg(to=["1"], text="plain", data={"parseMode": "Evil"}))
    assert json.loads(calls[1].content) == {"chat_id": "1", "text": "plain"}


async def test_blocked_is_permanent_and_invalid():
    provider, _ = make([(403, fixture("telegram-error-blocked.json"))])
    err = await rejection(provider.send(msg(to=["777"])))
    assert err.permanent and err.code == "blocked" and err.invalid_addresses == ["777"]


async def test_chat_not_found():
    provider, _ = make([(400, fixture("telegram-error-chat-not-found.json"))])
    err = await rejection(provider.send(msg(to=["777"])))
    assert err.permanent and err.code == "chat_not_found" and err.invalid_addresses == ["777"]


async def test_rate_limit_retry_after():
    provider, _ = make([(429, fixture("telegram-error-rate-limit.json"))])
    err = await rejection(provider.send(msg()))
    assert not err.permanent and err.retry_after_seconds == 17


async def test_unauthorized_is_temporary():
    provider, _ = make([(401, {"ok": False, "description": "Unauthorized"})])
    err = await rejection(provider.send(msg()))
    assert not err.permanent and err.code == "unauthorized"


async def test_server_error_temporary_and_bad_markup_permanent():
    provider, _ = make([(502, {"ok": False}), (400, fixture("telegram-error-bad-markup.json"))])
    assert not (await rejection(provider.send(msg()))).permanent
    err = await rejection(provider.send(msg()))
    assert err.permanent and not err.invalid_addresses


async def test_timeout_and_network_are_temporary_without_the_token():
    provider, _ = make([httpx.ReadTimeout(f"timed out https://api.telegram.org/bot{TOKEN}/sendMessage")])
    err = await rejection(provider.send(msg()))
    assert not err.permanent and err.code == "timeout" and "SECRET-TOKEN" not in str(err)
    provider, _ = make([httpx.ConnectError(f"failed for https://api.telegram.org/bot{TOKEN}/sendMessage")])
    err = await rejection(provider.send(msg()))
    assert not err.permanent and err.code == "network" and "SECRET-TOKEN" not in str(err)


async def test_several_chats_partial_and_test_call():
    provider, calls = make([(200, fixture("telegram-send-ok.json")), (403, fixture("telegram-error-blocked.json")), (200, fixture("telegram-getme.json"))])
    result = await provider.send(msg(to=["1", "2"]))
    assert result.invalid_addresses == ["2"] and result.provider_message_id == "1:4711"
    await provider.test()
    assert str(calls[-1].url).endswith("/getMe")
    bad, _ = make([(401, {"ok": False, "description": "Unauthorized"})])
    with pytest.raises(Exception, match="Unauthorized") as info:
        await bad.test()
    assert "SECRET-TOKEN" not in str(info.value)


async def test_all_chats_dead_raises_with_every_invalid():
    provider, _ = make([(403, fixture("telegram-error-blocked.json"))])
    err = await rejection(provider.send(msg(to=["1", "2"])))
    assert err.permanent and err.invalid_addresses == ["1", "2"]


def test_settings_validation_and_base_url():
    deps = ProviderDeps(http=None, now=lambda: datetime.now(timezone.utc))
    for bad in ({}, {"botToken": ""}, {"botToken": "not a token"}):
        with pytest.raises(ProviderSettingsError) as info:
            PROVIDER_TYPE.create("tg", bad, deps)
        assert info.value.field == "botToken"
    with pytest.raises(ProviderSettingsError):
        PROVIDER_TYPE.create("tg", {"botToken": TOKEN, "baseUrl": "ftp://x"}, deps)
    assert PROVIDER_TYPE.type == "telegram" and tuple(PROVIDER_TYPE.channels) == ("chat",)
    assert PROVIDER_TYPE.settings[0].secret and PROVIDER_TYPE.settings[0].required


async def test_custom_base_url():
    provider, calls = make([(200, fixture("telegram-send-ok.json"))], {"botToken": TOKEN, "baseUrl": "http://localhost:9/"})
    await provider.send(msg())
    assert str(calls[0].url) == f"http://localhost:9/bot{TOKEN}/sendMessage"
