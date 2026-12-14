"""The SMTP provider against a fake SMTP server in this process (aiosmtpd): delivery, auth, rejected recipients, temporary errors."""

from __future__ import annotations

import socket
from datetime import datetime, timezone

import pytest
from aiosmtpd.controller import Controller
from aiosmtpd.smtp import AuthResult, LoginPassword

from qodalis_cli_messaging.model import OutboundMessage, ProviderDeps, ProviderError
from qodalis_cli_messaging_smtp import PROVIDER_TYPE


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Handler:
    def __init__(self, reject: dict[str, int]) -> None:
        self.reject = reject
        self.received: list[dict] = []

    async def handle_RCPT(self, server, session, envelope, address, rcpt_options):
        code = self.reject.get(address)
        if code:
            return f"{code} {'Mailbox unavailable' if code >= 500 else 'Try again later'}"
        envelope.rcpt_tos.append(address)
        return "250 OK"

    async def handle_DATA(self, server, session, envelope):
        self.received.append({"from": envelope.mail_from, "to": list(envelope.rcpt_tos), "data": envelope.content.decode("utf8", "replace"),
                              "user": getattr(session, "auth_user", None)})
        return "250 OK"


def _authenticator(server, session, envelope, mechanism, auth_data):
    if isinstance(auth_data, LoginPassword) and auth_data.login == b"user" and auth_data.password == b"pass":
        session.auth_user = "user"
        return AuthResult(success=True)
    return AuthResult(success=False, handled=False)


@pytest.fixture
def fake_smtp():
    controllers: list[Controller] = []

    def start(reject: dict[str, int] | None = None, auth_required: bool = False):
        handler = Handler(reject or {})
        kwargs = {"authenticator": _authenticator, "auth_required": auth_required, "auth_require_tls": False}
        port = free_port()
        controller = Controller(handler, hostname="127.0.0.1", port=port, **kwargs)
        controller.start()
        controllers.append(controller)
        return port, handler.received

    yield start
    for c in controllers:
        c.stop()


def deps(**kw) -> ProviderDeps:
    return ProviderDeps(http=None, now=lambda: datetime.now(timezone.utc), **kw)


def make(port: int, **extra):
    settings = {"host": "127.0.0.1", "port": port, "from": "Qodalis <noreply@example.com>", "security": "none", "rejectUnauthorized": False, **extra}
    return PROVIDER_TYPE.create("smtp", settings, deps())


def msg(**extra) -> OutboundMessage:
    base = dict(id="M1", channel="email", to=["ana@example.com"], subject="Hello Ünïcode", text="Plain body")
    base.update(extra)
    return OutboundMessage(**base)


async def failure(coro) -> ProviderError:
    with pytest.raises(ProviderError) as info:
        await coro
    return info.value


class Warnings:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def warn(self, message: str) -> None:
        self.messages.append(message)


def test_certificate_warning():
    log = Warnings()
    loose = PROVIDER_TYPE.create("a", {"host": "mail.example.com", "from": "a@example.com", "rejectUnauthorized": False}, deps(logger=log))
    assert loose.certificate_verified is False
    assert len(log.messages) == 1 and "does not verify the server certificate" in log.messages[0]
    strict = PROVIDER_TYPE.create("b", {"host": "mail.example.com", "from": "a@example.com"}, deps(logger=log))
    assert strict.certificate_verified is True
    assert len(log.messages) == 1


async def test_delivers_text_html_and_headers(fake_smtp):
    port, received = fake_smtp()
    result = await make(port).send(msg(to=["ana@example.com", "bob@example.com"], html="<p>HTML body</p>",
                                       headers={"List-Unsubscribe": "<https://api.example.com/u?t=1>", "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}))
    assert result.status == "sent"
    assert result.provider_message_id.startswith("<") and result.provider_message_id.endswith("@example.com>")
    assert result.invalid_addresses is None
    assert len(received) == 1
    assert received[0]["from"] == "noreply@example.com"
    assert received[0]["to"] == ["ana@example.com", "bob@example.com"]
    raw = received[0]["data"]
    assert "From: Qodalis <noreply@example.com>" in raw
    assert "To: ana@example.com, bob@example.com" in raw
    assert "subject: =?utf-8?" in raw.lower() or "Subject: Hello" in raw
    assert "List-Unsubscribe: <https://api.example.com/u?t=1>" in raw
    assert "List-Unsubscribe-Post: List-Unsubscribe=One-Click" in raw
    assert "Plain body" in raw
    assert "<p>HTML body</p>" in raw
    assert "Content-Type: multipart/alternative" in raw
    assert f"Message-ID: {result.provider_message_id}" in raw


async def test_auth_success_and_failure(fake_smtp):
    port, received = fake_smtp(auth_required=True)
    await make(port, user="user", password="pass").send(msg())
    assert received[0]["user"] == "user"
    bad = make(port, user="user", password="wrong")
    err = await failure(bad.send(msg()))
    assert err.permanent is False and err.code == "auth"
    with pytest.raises(ProviderError):
        await bad.test()
    await make(port, user="user", password="pass").test()


async def test_550_is_invalid_address_451_temporary_554_permanent_without_suppression(fake_smtp):
    port, _ = fake_smtp({"gone@example.com": 550, "busy@example.com": 451, "policy@example.com": 554})
    p = make(port)
    gone = await failure(p.send(msg(to=["gone@example.com"])))
    assert gone.permanent is True and gone.code == "smtp_550" and gone.invalid_addresses == ["gone@example.com"]
    busy = await failure(p.send(msg(to=["busy@example.com"])))
    assert busy.permanent is False and busy.code == "smtp_451"
    policy = await failure(p.send(msg(to=["policy@example.com"])))
    assert policy.permanent is True and policy.code == "smtp_554" and not policy.invalid_addresses


async def test_partial_rejects(fake_smtp):
    port, received = fake_smtp({"gone@example.com": 550, "busy@example.com": 451, "policy@example.com": 554})
    p = make(port)
    partial = await p.send(msg(to=["gone@example.com", "ana@example.com"]))
    assert partial.status == "sent" and partial.invalid_addresses == ["gone@example.com"]
    # a 4xx or non-mailbox 5xx reject among accepted recipients is not reported as invalid
    other = await p.send(msg(to=["busy@example.com", "policy@example.com", "ana@example.com"]))
    assert other.status == "sent" and other.invalid_addresses is None
    assert received[-1]["to"] == ["ana@example.com"]
    # every recipient rejected: temporary as soon as one is 4xx; invalid addresses only for 550/551/553
    mixed = await failure(p.send(msg(to=["gone@example.com", "busy@example.com"])))
    assert mixed.permanent is False
    all_perm = await failure(p.send(msg(to=["gone@example.com", "policy@example.com"])))
    assert all_perm.permanent is True and all_perm.invalid_addresses == ["gone@example.com"]


async def test_closed_port_is_temporary():
    free = free_port()
    err = await failure(make(free).send(msg()))
    assert err.permanent is False


async def test_starttls_is_required_but_not_offered(fake_smtp):
    port, received = fake_smtp()
    await make(port, security="none").send(msg())
    assert len(received) == 1
    err = await failure(make(port, security="starttls").send(msg()))
    assert err.permanent is False and err.code == "EREQUIRETLS"
    assert len(received) == 1  # nothing was sent in the clear


async def test_test_connects(fake_smtp):
    port, _ = fake_smtp()
    await make(port).test()
    free = free_port()
    with pytest.raises(ProviderError):
        await make(free).test()


def test_settings_are_validated():
    def invalid(settings, field):
        with pytest.raises(Exception) as info:
            PROVIDER_TYPE.create("s", settings, None)  # type: ignore[arg-type]
        assert str(info.value) == f"invalid settings: {field}"

    invalid({"from": "a@b.co"}, "host")
    invalid({"host": "h"}, "from")
    invalid({"host": "h", "from": "a@b.co", "port": 70000}, "port")
    invalid({"host": "h", "from": "a@b.co", "port": "abc"}, "port")
    invalid({"host": "h", "from": "a@b.co", "security": "ssl"}, "security")
    assert [s.key for s in PROVIDER_TYPE.settings if s.secret] == ["password"]
    assert PROVIDER_TYPE.type == "smtp" and list(PROVIDER_TYPE.channels) == ["email"]
