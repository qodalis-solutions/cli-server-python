"""Attachments in messaging: validation, the provider capability, retries, records, capture and the providers' wire shapes
(the cases of the Node reference ``messaging-attachments.test.ts``)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import socket
import sys
from datetime import datetime, timezone
from email import message_from_bytes
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "messaging"))

from qodalis_server import QdServerOptions, create_qd_server  # noqa: E402
from qodalis_server_messaging import QdMessagingBuilder  # noqa: E402
from qodalis_server_messaging.builtin_providers import CAPTURE_PROVIDER_TYPE, CONSOLE_PROVIDER_TYPE, WEBHOOK_PROVIDER_TYPE  # noqa: E402
from qodalis_server_messaging.model import MessageAttachment, OutboundMessage, ProviderDeps, ProviderError  # noqa: E402
from qodalis_server_messaging_fcm import PROVIDER_TYPE as FCM_TYPE  # noqa: E402
from qodalis_server_messaging_resend import PROVIDER_TYPE as RESEND_TYPE  # noqa: E402
from qodalis_server_messaging_smtp import PROVIDER_TYPE as SMTP_TYPE  # noqa: E402
from qodalis_server_messaging_telegram import PROVIDER_TYPE as TELEGRAM_TYPE  # noqa: E402

from .command_helpers import add_users, protect  # noqa: E402
from .messaging_helpers import ADMIN, ADMINISTRATOR, KINDS, Clock, FakeProvider, build, client_of, started  # noqa: E402

PDF = b"%PDF-1.4 hello \xc3\xa9\x00\x01\xff binary"


def att(name: str = "report.pdf", data: bytes = PDF, **extra: Any) -> dict[str, Any]:
    return {"name": name, "contentType": "application/pdf", "content": base64.b64encode(data).decode(), **extra}


def mail(**extra: Any) -> dict[str, Any]:
    return {"channel": "email", "to": ["ana@example.com"], "subject": "Report", "text": "Attached", **extra}


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


class Env:
    def __init__(self, plugin: Any, provider: FakeProvider, clock: Clock, client: Any) -> None:
        self.plugin, self.service, self.provider, self.clock, self.c = plugin, plugin.service, provider, clock, client

    async def post(self, body: Any, path: str = "/send") -> Any:
        return await self.c.post(f"{ADMIN}{path}", json=body)


@pytest.fixture(params=KINDS)
async def kind(request):
    return request.param


async def start(kind: str, *, max: int | None = None, supports: bool = True) -> Any:
    provider = FakeProvider("p1")
    provider.attachments = supports  # type: ignore[attr-defined]
    clock = Clock()
    options = {"max_attachment_bytes": max} if max is not None else {}
    plugin = build(kind, clock, provider, **options)
    await plugin.start()
    client = client_of(plugin, headers=ADMINISTRATOR)
    return Env(plugin, provider, clock, client)


class TestService:
    async def test_sends_them_to_a_capable_provider_as_base64_and_gives_the_size_from_the_decoded_bytes_never_the_given_one(self, kind):
        e = await start(kind)
        result = await e.service.send({"channel": "email", "to": ["ana@example.com"], "subject": "S", "text": "T",
                                       "attachments": [{"name": "a.pdf", "contentType": "application/pdf", "content": b64(PDF), "size": 1}]})
        await e.service.tick()
        assert len(e.provider.sent) == 1
        [a] = e.provider.sent[0].attachments
        assert a == MessageAttachment("a.pdf", "application/pdf", b64(PDF), len(PDF))
        assert base64.b64decode(a.content) == PDF
        assert (await e.service.store.get_message(result["id"]))["status"] == "sent"

    async def test_takes_bytes_from_code_and_normalizes_them_to_base64(self, kind):
        e = await start(kind)
        await e.service.send({"channel": "email", "to": ["ana@example.com"], "subject": "S", "text": "T",
                              "attachments": [{"name": "a.bin", "content": PDF}, {"name": "b.bin", "contentType": "application/x-bin", "content": bytes([1, 2, 3])}]})
        await e.service.tick()
        sent = e.provider.sent[0].attachments
        assert [(x.name, x.content_type, x.size) for x in sent] == [("a.bin", "application/octet-stream", len(PDF)), ("b.bin", "application/x-bin", 3)]
        assert base64.b64decode(sent[1].content) == bytes([1, 2, 3])

    async def test_the_record_and_the_list_keep_name_type_and_size_only_never_the_content(self, kind):
        e = await start(kind)
        res = await e.post(mail(attachments=[att()]))
        assert res.status_code == 202
        expected = [{"name": "report.pdf", "contentType": "application/pdf", "size": len(PDF)}]
        log = await e.c.get(f"{ADMIN}/messages")
        assert log.json()["items"][0]["attachments"] == expected
        assert b64(PDF) not in log.text
        one = await e.c.get(f"{ADMIN}/messages/{res.json()['id']}")
        assert one.json()["attachments"] == expected and b64(PDF) not in one.text
        assert (await e.service.store.get_message(res.json()["id"]))["attachments"] == expected

    async def test_a_message_without_attachments_has_an_empty_list(self, kind):
        e = await start(kind)
        res = await e.post(mail())
        assert (await e.c.get(f"{ADMIN}/messages/{res.json()['id']}")).json()["attachments"] == []

    async def test_the_total_size_over_max_attachment_bytes_is_a_400_attachments_too_large(self, kind):
        e = await start(kind, max=100)
        ok = await e.post(mail(attachments=[att("a", bytes(60)), att("b", bytes(40))]))
        assert ok.status_code == 202
        over = await e.post(mail(attachments=[att("a", bytes(60)), att("b", bytes(41))]))
        assert over.status_code == 400
        assert over.json()["code"] == "attachments_too_large" and over.json()["field"] == "attachments"
        huge = await e.post(mail(attachments=[att("a", bytes(5000))]))
        assert huge.json()["code"] == "attachments_too_large"
        from qodalis_server_messaging.model import MessagingError

        with pytest.raises(MessagingError) as raised:
            await e.service.send({"channel": "email", "to": ["ana@example.com"], "subject": "S", "text": "T", "attachments": [{"name": "a", "content": bytes(101)}]})
        assert raised.value.code == "attachments_too_large"

    async def test_the_default_limit_is_10_mb(self, kind):
        e = await start(kind)
        res = await e.post(mail(attachments=[att("a", bytes(10_485_761))]))
        assert res.json()["code"] == "attachments_too_large"

    async def test_at_most_10_attachments(self, kind):
        e = await start(kind)
        ten = [att(f"f{i}.txt", b"x") for i in range(10)]
        assert (await e.post(mail(attachments=ten))).status_code == 202
        res = await e.post(mail(attachments=[*ten, att("f10.txt", b"x")]))
        assert res.status_code == 400 and res.json()["code"] == "too_many_attachments"

    @pytest.mark.parametrize("label,bad", [
        ("an empty name", att("")),
        ("a name over 200 characters", att("a" * 201)),
        ("a slash", att("../etc/passwd")),
        ("a backslash", att("dir\\file.txt")),
        ("a control character", att("a\nb.txt")),
        ("a dot name", att("..")),
        ("a content type that is not one", att("a.txt", PDF, contentType="not a type")),
        ("a content type with a trailing line break", att("a.txt", PDF, contentType="application/pdf\n")),
        ("content that is not base64", {"name": "a.txt", "contentType": "text/plain", "content": "not base64!!"}),
        ("a missing content", {"name": "a.txt", "contentType": "text/plain"}),
        ("a non-object", "a.txt"),
    ])
    async def test_refuses_bad_items_as_invalid_attachment(self, kind, label, bad):
        e = await start(kind)
        res = await e.post(mail(attachments=[bad]))
        assert res.status_code == 400, label
        assert res.json()["code"] == "invalid_attachment", label

    async def test_attachments_that_are_not_a_list_are_invalid(self, kind):
        e = await start(kind)
        res = await e.post(mail(attachments={"name": "a"}))
        assert (res.status_code, res.json()["code"]) == (400, "invalid_attachment")

    async def test_a_name_of_200_characters_and_a_unicode_name_are_fine(self, kind):
        e = await start(kind)
        assert (await e.post(mail(attachments=[att("a" * 200), att("Raport lunar ăîș.pdf")]))).status_code == 202

    async def test_a_provider_without_support_is_attachments_unsupported_and_no_attachments_still_sends(self, kind):
        e = await start(kind, supports=False)
        assert e.service.supports_attachments("email") is False
        res = await e.post(mail(attachments=[att()]))
        assert res.status_code == 400 and res.json()["code"] == "attachments_unsupported"
        from qodalis_server_messaging.model import MessagingError

        with pytest.raises(MessagingError) as raised:
            await e.service.send({"channel": "email", "to": ["ana@example.com"], "subject": "S", "text": "T", "attachments": [{"name": "a", "content": b"x"}]})
        assert raised.value.code == "attachments_unsupported"
        assert (await e.post(mail())).status_code == 202
        await e.service.tick()
        assert len(e.provider.sent) == 1 and e.provider.sent[0].attachments == []

    async def test_supports_attachments_follows_the_provider_of_the_channel_and_the_named_one(self, kind):
        e = await start(kind)
        assert e.service.supports_attachments("email") is True
        assert e.service.supports_attachments("email", "p1") is True
        assert e.service.supports_attachments("email", "other") is False
        assert e.service.supports_attachments("sms") is True  # the fake provider takes every channel
        solo = FakeProvider("mail-only", ("email",))
        solo.attachments = True  # type: ignore[attr-defined]
        plugin = build(kind, Clock(), solo)
        assert plugin.service.supports_attachments("push") is False

    async def test_with_several_providers_the_message_goes_to_the_one_that_supports_attachments(self, kind):
        plain, capable = FakeProvider("plain"), FakeProvider("capable")
        capable.attachments = True  # type: ignore[attr-defined]
        plugin = await started(kind, Clock(), plain, capable)
        assert plugin.service.supports_attachments("email") is True
        await plugin.service.send({"channel": "email", "to": ["ana@example.com"], "subject": "S", "text": "T", "attachments": [{"name": "a", "content": b"x"}]})
        await plugin.service.tick()
        assert plain.sent == [] and len(capable.sent) == 1

    async def test_a_retry_sends_the_content_again(self, kind):
        e = await start(kind)
        from qodalis_server_messaging import ProviderSendResult

        e.provider.script = [ProviderError("try later", False), ProviderSendResult("ok", "sent")]
        result = await e.service.send({"channel": "email", "to": ["ana@example.com"], "subject": "S", "text": "T",
                                       "attachments": [{"name": "a.pdf", "contentType": "application/pdf", "content": PDF}]})
        await e.service.tick()
        assert len(e.provider.sent) == 1
        assert (await e.service.store.get_message(result["id"]))["status"] == "queued"
        e.clock.advance(seconds=60)
        await e.service.tick()
        assert len(e.provider.sent) == 2
        assert e.provider.sent[1].attachments[0].content == b64(PDF)

    async def test_a_manual_retry_of_a_failed_message_still_has_the_content(self, kind):
        e = await start(kind)
        from qodalis_server_messaging import ProviderSendResult

        e.provider.script = [ProviderError("bad", True), ProviderSendResult("ok", "sent")]
        result = await e.service.send({"channel": "email", "to": ["ana@example.com"], "subject": "S", "text": "T", "attachments": [{"name": "a.pdf", "content": PDF}]})
        await e.service.tick()
        assert (await e.service.store.get_message(result["id"]))["status"] == "failed"
        res = await e.c.post(f"{ADMIN}/messages/{result['id']}/retry")
        assert res.status_code == 200
        await e.service.tick()
        assert e.provider.sent[1].attachments[0].size == len(PDF)

    async def test_if_the_content_is_gone_the_message_fails_with_a_clear_error_instead_of_sending_without_the_files(self, kind):
        e = await start(kind)
        result = await e.service.send({"channel": "email", "to": ["ana@example.com"], "subject": "S", "text": "T", "attachments": [{"name": "a.pdf", "content": PDF}]})

        async def nothing(owner_id: str) -> list:
            return []

        e.service.store.get_attachments = nothing  # simulates a store that lost the content
        await e.service.tick()
        assert e.provider.sent == []
        m = await e.service.store.get_message(result["id"])
        assert m["status"] == "failed" and "no longer stored" in m["error"]

    async def test_the_content_goes_with_the_message_when_it_is_cleaned_up(self, kind):
        e = await start(kind)
        result = await e.service.send({"channel": "email", "to": ["ana@example.com"], "subject": "S", "text": "T", "attachments": [{"name": "a.pdf", "content": PDF}]})
        await e.service.tick()
        assert len(await e.service.store.get_attachments(result["id"])) == 1
        e.clock.advance(days=100)
        assert await e.service.cleanup() > 0
        assert await e.service.store.get_attachments(result["id"]) == []

    async def test_chat_is_split_per_recipient_and_each_message_keeps_the_files(self, kind):
        chat = FakeProvider("chat", ("chat",))
        chat.attachments = True  # type: ignore[attr-defined]
        plugin = await started(kind, Clock(), chat)
        await plugin.service.send({"channel": "chat", "to": ["1", "2"], "text": "T", "attachments": [{"name": "a.txt", "contentType": "text/plain", "content": b"hi"}]})
        await plugin.service.tick()
        await plugin.service.tick()
        assert sorted(m.to[0] for m in chat.sent) == ["1", "2"]
        for m in chat.sent:
            assert (m.attachments[0].name, m.attachments[0].size) == ("a.txt", 2)

    async def test_the_providers_list_says_which_take_attachments(self, kind):
        e = await start(kind)
        res = await e.c.get(f"{ADMIN}/providers")
        assert next(x for x in res.json()["items"] if x["id"] == "p1")["attachments"] is True

    async def test_the_api_takes_a_body_of_several_mb_on_send_only_other_routes_stop_at_1_mb(self, kind):
        e = await start(kind)
        res = await e.post(mail(attachments=[att("big.bin", bytes([7]) * 5_000_000)]))
        assert res.status_code == 202
        other = await e.c.post(f"{ADMIN}/suppressions", json={"channel": "email", "address": "x@example.com", "reason": "manual", "detail": "y" * 2_000_000})
        assert other.status_code == 413
        # Over 16 MB is refused on /send too
        huge = await e.c.post(f"{ADMIN}/send", json=mail(attachments=[att("huge.bin", bytes([7]) * 13_000_000)]))
        assert huge.status_code == 413


class TestCaptureAndConsole:
    async def with_builtin(self, kind: str, type_name: str, logs: list[str] | None = None) -> Any:
        import logging

        class Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                logs.append(record.getMessage())  # type: ignore[union-attr]

        logger = logging.getLogger(f"qd-test-{type_name}-{kind}")
        logger.setLevel(logging.INFO)
        if logs is not None:
            logger.addHandler(Capture())
        plugin = build(kind, Clock(), set_logger=logger) if False else build(kind, Clock())
        plugin.service.log = logger
        plugin.service._deps.logger = logger
        await plugin.start()
        plugin.service.add_builtin_provider(type_name)
        client = client_of(plugin, headers=ADMINISTRATOR)
        return plugin, client

    async def test_capture_keeps_the_attachments_names_and_sizes_in_the_list_the_bytes_by_id(self, kind):
        plugin, c = await self.with_builtin(kind, "capture")
        service = plugin.service
        assert service.supports_attachments("email") is True
        await service.send({"channel": "email", "to": ["ana@example.com"], "subject": "S", "text": "T", "attachments": [
            {"name": "report.pdf", "contentType": "application/pdf", "content": PDF}, {"name": "b.csv", "contentType": "text/csv", "content": b"a,b\n1,2\n"}]})
        await service.tick()
        listed = await c.get(f"{ADMIN}/capture")
        assert listed.json()["total"] == 1
        item = listed.json()["items"][0]
        assert item["attachments"] == [{"name": "report.pdf", "contentType": "application/pdf", "size": len(PDF)},
                                       {"name": "b.csv", "contentType": "text/csv", "size": 8}]
        assert b64(PDF) not in listed.text
        file = await c.get(f"{ADMIN}/capture/{item['id']}/attachments/0")
        assert file.status_code == 200
        assert "application/pdf" in file.headers["content-type"]
        assert "report.pdf" in file.headers["content-disposition"] and file.headers["x-content-type-options"] == "nosniff"
        assert file.content == PDF
        for path in (f"{item['id']}/attachments/2", f"{item['id']}/attachments/x", "nope/attachments/0"):
            assert (await c.get(f"{ADMIN}/capture/{path}")).status_code == 404

    async def test_downloading_a_capture_attachment_needs_manage(self, kind):
        from .messaging_helpers import READER

        plugin, c = await self.with_builtin(kind, "capture")
        await plugin.service.send({"channel": "email", "to": ["ana@example.com"], "subject": "S", "text": "T", "attachments": [{"name": "a.pdf", "content": PDF}]})
        await plugin.service.tick()
        item = (await c.get(f"{ADMIN}/capture")).json()["items"][0]
        assert (await c.get(f"{ADMIN}/capture/{item['id']}/attachments/0", headers=READER)).status_code == 403

    async def test_clearing_the_capture_inbox_drops_the_content_too(self, kind):
        plugin, c = await self.with_builtin(kind, "capture")
        await plugin.service.send({"channel": "email", "to": ["ana@example.com"], "subject": "S", "text": "T", "attachments": [{"name": "a.pdf", "content": PDF}]})
        await plugin.service.tick()
        capture_id = (await c.get(f"{ADMIN}/capture")).json()["items"][0]["id"]
        assert len(await plugin.service.store.get_attachments(capture_id)) == 1
        assert (await c.delete(f"{ADMIN}/capture")).status_code == 204
        assert await plugin.service.store.get_attachments(capture_id) == []

    async def test_console_logs_names_and_sizes_only(self, kind):
        logs: list[str] = []
        plugin, _ = await self.with_builtin(kind, "console", logs)
        await plugin.service.send({"channel": "email", "to": ["ana@example.com"], "subject": "S", "text": "T", "attachments": [{"name": "report.pdf", "content": PDF}]})
        await plugin.service.tick()
        line = next(entry for entry in logs if "report.pdf" in entry)
        assert f"report.pdf ({len(PDF)} bytes)" in line and b64(PDF) not in line


# ------------------------------------------------------------------ the providers' wire shapes

A = [MessageAttachment("report.pdf", "application/pdf", b64(PDF), len(PDF)), MessageAttachment("data.csv", "text/csv", b64(b"a,b\n"), 4)]


def msg_with(attachments: list[MessageAttachment], **extra: Any) -> OutboundMessage:
    base: dict[str, Any] = dict(id="M1", channel="email", to=["ana@example.com"], subject="Hello", text="Body", attachments=attachments)
    base.update(extra)
    return OutboundMessage(**base)


def deps(handler: Any = None) -> ProviderDeps:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler or (lambda request: httpx.Response(200, json={}))))
    return ProviderDeps(http=http, now=lambda: datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc), allow_private_hosts=True)


class TestProvidersDeclareTheCapability:
    def test_console_capture_webhook_smtp_resend_telegram_yes_fcm_no(self):
        d = deps()
        assert CONSOLE_PROVIDER_TYPE.create("c", {}, d).attachments is True
        assert CAPTURE_PROVIDER_TYPE.create("c", {}, d).attachments is True
        assert WEBHOOK_PROVIDER_TYPE.create("w", {"url": "https://x.example/h"}, d).attachments is True
        assert SMTP_TYPE.create("s", {"host": "h", "from": "a@b.co"}, d).attachments is True
        assert RESEND_TYPE.create("r", {"apiKey": "k", "from": "a@b.co"}, d).attachments is True
        assert TELEGRAM_TYPE.create("t", {"botToken": "1:x"}, d).attachments is True
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        pem = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
        service_account = json.dumps({"project_id": "p", "client_email": "e@p.iam", "private_key": pem})
        assert getattr(FCM_TYPE.create("f", {"serviceAccount": service_account}, d), "attachments", False) is False


class TestWebhook:
    async def test_puts_them_in_the_json_body_base64_and_the_signature_covers_them(self):
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(200)

        provider = WEBHOOK_PROVIDER_TYPE.create("hook", {"url": "https://hooks.example/in", "secret": "s3cret"}, deps(handler))
        # The host resolves nowhere in tests: the check is switched off through allow_private_hosts
        await provider.send(msg_with(A, channel="chat", to=["room"]))
        body = json.loads(calls[0].content)
        assert body["attachments"] == [{"name": a.name, "contentType": a.content_type, "size": a.size, "content": a.content} for a in A]
        assert base64.b64decode(body["attachments"][0]["content"]) == PDF
        assert calls[0].headers["x-qd-signature"] == "sha256=" + hmac.new(b"s3cret", calls[0].content, hashlib.sha256).hexdigest()
        tampered = calls[0].content.replace(A[1].content.encode(), b64(b"zzzz").encode())
        assert "sha256=" + hmac.new(b"s3cret", tampered, hashlib.sha256).hexdigest() != calls[0].headers["x-qd-signature"]

    async def test_without_attachments_the_body_has_no_attachments_key(self):
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(200)

        provider = WEBHOOK_PROVIDER_TYPE.create("hook", {"url": "https://hooks.example/in"}, deps(handler))
        await provider.send(msg_with([], channel="chat", to=["r"]))
        assert "attachments" not in json.loads(calls[0].content)


class TestResend:
    async def test_sends_attachments_with_filename_base64_content_and_content_type(self):
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(200, json={"id": "re_1"})

        provider = RESEND_TYPE.create("r", {"apiKey": "key", "from": "Qodalis <a@b.co>"}, deps(handler))
        await provider.send(msg_with(A))
        assert json.loads(calls[0].content)["attachments"] == [
            {"filename": "report.pdf", "content": A[0].content, "content_type": "application/pdf"},
            {"filename": "data.csv", "content": A[1].content, "content_type": "text/csv"},
        ]


class TestTelegram:
    async def test_sends_the_text_then_one_send_document_multipart_per_attachment(self):
        calls: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(200, json={"ok": True, "result": {"message_id": len(calls)}})

        provider = TELEGRAM_TYPE.create("tg", {"botToken": "123:SECRET"}, deps(handler))
        await provider.send(msg_with(A, channel="chat", to=["100"], subject=None))
        assert [c.url.path.rsplit("/", 1)[-1] for c in calls] == ["sendMessage", "sendDocument", "sendDocument"]
        assert calls[1].headers["content-type"].startswith("multipart/form-data; boundary=")
        mime = message_from_bytes(b"Content-Type: " + calls[1].headers["content-type"].encode() + b"\r\n\r\n" + calls[1].content)
        parts = {p.get_param("name", header="content-disposition"): p for p in mime.get_payload()}
        assert parts["chat_id"].get_payload(decode=True) == b"100"
        document = parts["document"]
        assert document.get_filename() == "report.pdf" and document.get_content_type() == "application/pdf"
        assert document.get_payload(decode=True) == PDF
        second = message_from_bytes(b"Content-Type: " + calls[2].headers["content-type"].encode() + b"\r\n\r\n" + calls[2].content)
        assert [p.get_filename() for p in second.get_payload() if p.get_filename()] == ["data.csv"]

    async def test_a_failed_document_is_handled_like_the_text_blocked_is_permanent_and_suppressed_429_is_temporary(self):
        def provider_for(status: int, body: dict) -> Any:
            def handler(request: httpx.Request) -> httpx.Response:
                if request.url.path.endswith("sendMessage"):
                    return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
                return httpx.Response(status, json=body)

            return TELEGRAM_TYPE.create("tg", {"botToken": "123:SECRET"}, deps(handler))

        with pytest.raises(ProviderError) as blocked:
            await provider_for(403, {"ok": False, "description": "Forbidden: bot was blocked by the user"}).send(msg_with(A, channel="chat", to=["100"]))
        assert blocked.value.permanent is True and blocked.value.invalid_addresses == ["100"]
        with pytest.raises(ProviderError) as limited:
            await provider_for(429, {"ok": False, "description": "Too Many Requests", "parameters": {"retry_after": 7}}).send(msg_with(A, channel="chat", to=["100"]))
        assert limited.value.permanent is False and limited.value.retry_after_seconds == 7


class TestSmtp:
    async def test_the_attachments_reach_the_mail_as_mime_parts_with_their_name_type_and_exact_bytes(self):
        from aiosmtpd.controller import Controller

        received: list[bytes] = []

        class Handler:
            async def handle_DATA(self, server, session, envelope):
                received.append(envelope.content)
                return "250 OK"

        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        controller = Controller(Handler(), hostname="127.0.0.1", port=port)
        controller.start()
        try:
            provider = SMTP_TYPE.create("smtp", {"host": "127.0.0.1", "port": port, "from": "Qodalis <noreply@example.com>", "security": "none"}, deps())
            await provider.send(msg_with(A))
        finally:
            controller.stop()
        mail_ = message_from_bytes(received[0])
        assert mail_.get_content_type() == "multipart/mixed"
        files = {p.get_filename(): p for p in mail_.walk() if p.get_filename()}
        assert set(files) == {"report.pdf", "data.csv"}
        assert files["report.pdf"].get_content_type() == "application/pdf" and files["report.pdf"].get_payload(decode=True) == PDF
        assert files["data.csv"].get_content_type() == "text/csv" and files["data.csv"].get_payload(decode=True) == b"a,b\n"
        assert "Body" in mail_.get_payload()[0].get_payload(decode=True).decode()


class TestProtectedServer:
    def test_a_5_mb_send_is_refused_with_401_before_its_body_is_read_and_accepted_with_a_token(self):
        result = create_qd_server(QdServerOptions())
        protect(result)
        provider = FakeProvider()
        provider.attachments = True  # type: ignore[attr-defined]
        plugin = QdMessagingBuilder().set_clock(Clock().now).tick_seconds(0).discover_provider_packages(False).add_provider(provider).build()
        result.mount_plugin(plugin)
        body = mail(attachments=[att("big.bin", bytes([7]) * 5_000_000)])
        with TestClient(result.app) as client:
            tokens = add_users(client, {"sender": ["messaging:send"]})
            anonymous = client.post(f"{ADMIN}/send", json=body)
            assert anonymous.status_code == 401
            bearer = {"Authorization": f"Bearer {tokens['sender']}"}
            other = client.post(f"{ADMIN}/suppressions", headers=bearer, json={"detail": "y" * 2_000_000})
            assert other.status_code in (403, 413)  # a sender may not manage suppressions; never reads past 1 MB either way
            ok = client.post(f"{ADMIN}/send", headers=bearer, json=body)
            assert ok.status_code == 202, ok.text

    async def test_an_anonymous_send_is_answered_without_reading_the_body_at_all(self):
        """The server's sign-in check runs before the route: the body stream is never pulled for an unauthenticated request."""
        result = create_qd_server(QdServerOptions())
        protect(result)
        plugin = QdMessagingBuilder().set_clock(Clock().now).tick_seconds(0).discover_provider_packages(False).add_provider(FakeProvider()).build()
        result.mount_plugin(plugin)
        pulled = {"calls": 0}

        async def receive() -> dict:
            pulled["calls"] += 1
            return {"type": "http.request", "body": b"x" * 65536, "more_body": True}

        sent: list[dict] = []

        async def send(message: dict) -> None:
            sent.append(message)

        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http", "path": f"{ADMIN}/send",
                 "raw_path": f"{ADMIN}/send".encode(), "query_string": b"", "root_path": "", "server": ("test", 80), "client": ("127.0.0.1", 1),
                 "headers": [(b"host", b"test"), (b"content-type", b"application/json"), (b"content-length", str(5_000_000).encode())]}
        async with result.app.router.lifespan_context(result.app):
            await result.app(scope, receive, send)
        assert sent[0]["status"] == 401
        assert pulled["calls"] == 0
