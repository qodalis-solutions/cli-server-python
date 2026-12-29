"""Sends email through an SMTP server with ``aiosmtplib`` (nothing blocks the event loop)."""

from __future__ import annotations

import asyncio
import base64
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from email.policy import SMTP as SMTP_POLICY
from email.utils import make_msgid, parseaddr
from typing import Any, Optional

import aiosmtplib
from qodalis_server_messaging.model import (
    IQdMessageProvider,
    OutboundMessage,
    ProviderDeps,
    ProviderError,
    ProviderSendResult,
    ProviderSettingDefinition,
    ProviderSettingsError,
    ProviderType,
)

class _PlainHeadersPolicy(type(SMTP_POLICY)):  # type: ignore[misc]
    """Headers that are plain ASCII and fit RFC 5322's 998-character line go out as written on one line: never RFC 2047
    encoded-words and never folded (a long ``List-Unsubscribe`` URL stays whole).  Others use the standard folding."""

    def fold(self, name: str, value: str) -> str:
        text = str(value)
        if text.isascii() and "\r" not in text and "\n" not in text and len(name) + 2 + len(text) <= 998:
            return f"{name}: {text}{self.linesep}"
        return super().fold(name, value)


POLICY = _PlainHeadersPolicy(**{k: getattr(SMTP_POLICY, k) for k in ("linesep", "cte_type", "raise_on_defect", "mangle_from_")}, max_line_length=998)
CONNECT_TIMEOUT = 15.0
TIMEOUT_MESSAGE = "the SMTP server did not answer in time"


@dataclass
class SmtpSettings:
    host: str
    port: int
    #: ``none``: plain (STARTTLS is not used); ``starttls``: upgrade, and refuse to send without it; ``tls``: implicit TLS (port 465).
    security: str
    from_address: str
    reject_unauthorized: bool = True
    user: Optional[str] = None
    password: Optional[str] = None


def smtp_settings_of(settings: dict[str, Any]) -> SmtpSettings:
    host = str(settings.get("host") or "").strip()
    if not host:
        raise ProviderSettingsError("host")
    from_address = str(settings.get("from") or "").strip()
    if not from_address:
        raise ProviderSettingsError("from")
    security_raw = settings.get("security")
    security = "starttls" if security_raw is None else str(security_raw)
    if security not in ("none", "starttls", "tls"):
        raise ProviderSettingsError("security")
    port_raw = settings.get("port")
    try:
        if isinstance(port_raw, bool):
            raise ValueError
        port_f = 587.0 if port_raw is None or port_raw == "" else float(port_raw)
    except (TypeError, ValueError):
        raise ProviderSettingsError("port") from None
    if port_f != int(port_f) or not 1 <= int(port_f) <= 65535:
        raise ProviderSettingsError("port")
    reject = settings.get("rejectUnauthorized")
    return SmtpSettings(
        host=host,
        port=int(port_f),
        security=security,
        from_address=from_address,
        reject_unauthorized=not (reject is False or reject == "false"),
        user=str(settings["user"]) if settings.get("user") else None,
        password=str(settings["password"]) if settings.get("password") else None,
    )


def _clean(value: Any) -> str:
    """A header value on one line: CR and LF become a space, so no value can add a header of its own."""
    return str(value).replace("\r", " ").replace("\n", " ")


def _warn(logger: Any, message: str) -> None:
    if logger is None:
        return
    fn = getattr(logger, "warn", None) or getattr(logger, "warning", None)
    if fn:
        fn(message)


def _is_invalid_mailbox(code: int) -> bool:
    """The mailbox is gone or invalid: 550, 551, 553 (other 5xx are about size, policy or the transaction)."""
    return code in (550, 551, 553)


class SmtpProvider:
    """Email through an SMTP server."""

    type = "smtp"
    channels = ("email",)
    attachments = True

    def __init__(self, id: str, settings: SmtpSettings, logger: Any = None, timeout: float = 30.0) -> None:
        self.id = id
        self._settings = settings
        self._timeout = timeout
        #: False when the server's certificate is not verified (``rejectUnauthorized`` off): shown in the provider list.
        self.certificate_verified = settings.reject_unauthorized
        if not settings.reject_unauthorized:
            _warn(logger, f"messaging: SMTP provider {id} does not verify the server certificate (rejectUnauthorized is off); mail to {settings.host} can be intercepted")

    def _client(self) -> aiosmtplib.SMTP:
        s = self._settings
        context: Optional[ssl.SSLContext] = None
        if not s.reject_unauthorized:
            context = ssl.create_default_context()
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        return aiosmtplib.SMTP(
            hostname=s.host,
            port=s.port,
            username=s.user,
            password=(s.password or "") if s.user else None,
            use_tls=s.security == "tls",
            # True: upgrade and fail when the server does not offer it; False: never upgrade
            start_tls=s.security == "starttls",
            validate_certs=s.reject_unauthorized,
            tls_context=context,
            timeout=CONNECT_TIMEOUT,
        )

    def _build(self, m: OutboundMessage) -> EmailMessage:
        msg = EmailMessage(policy=POLICY)
        for name, value in (m.headers or {}).items():
            name = _clean(name).strip()
            if name:
                msg[name] = _clean(value)
        msg["From"] = _clean(self._settings.from_address)
        msg["To"] = _clean(", ".join(m.to))
        msg["Subject"] = _clean(m.subject or "")
        domain = parseaddr(self._settings.from_address)[1].rpartition("@")[2] or None
        msg["Message-ID"] = make_msgid(domain=domain)
        if m.html:
            msg.set_content(m.text or "")
            msg.add_alternative(m.html, subtype="html")
        else:
            msg.set_content(m.text or "")
        for a in m.attachments or []:
            maintype, _, subtype = a.content_type.partition("/")
            subtype = subtype.split(";")[0].strip() or "octet-stream"
            msg.add_attachment(base64.b64decode(a.content), maintype=maintype.strip() or "application", subtype=subtype, filename=_clean(a.name))
        return msg

    async def send(self, m: OutboundMessage) -> ProviderSendResult:
        msg = self._build(m)
        sender = parseaddr(self._settings.from_address)[1] or self._settings.from_address
        try:
            errors = await asyncio.wait_for(self._deliver(msg, sender, list(m.to)), timeout=self._timeout)
        except Exception as err:  # noqa: BLE001 - mapped to a ProviderError
            raise to_provider_error(err, m.to) from err
        # Some accepted: the message is sent; only 550/551/553 rejects are invalid addresses (a 4xx reject is that address's temporary trouble)
        invalid = [a for a, r in errors.items() if _is_invalid_mailbox(int(r.code))]
        note = f"not accepted by the server: {', '.join(f'{a} ({int(r.code)})' for a, r in errors.items())}" if errors else None
        return ProviderSendResult(provider_message_id=str(msg["Message-ID"]), status="sent", invalid_addresses=invalid or None, note=note)

    async def _deliver(self, msg: EmailMessage, sender: str, to: list[str]) -> dict[str, Any]:
        client = self._client()
        await client.connect()
        try:
            # aiosmtplib's own flattening would replace the message's policy; ours keeps plain headers whole
            errors, _ = await client.sendmail(sender, to, msg.as_bytes())
        except BaseException:
            client.close()  # no QUIT: the server may be stalled, and the deadline must hold
            raise
        try:
            await client.quit()
        except Exception:  # noqa: BLE001 - the message is already accepted
            client.close()
        return dict(errors)

    async def test(self) -> None:
        try:
            async def check() -> None:
                client = self._client()
                await client.connect()
                try:
                    await client.noop()
                finally:
                    try:
                        await client.quit()
                    except Exception:  # noqa: BLE001
                        client.close()

            await asyncio.wait_for(check(), timeout=self._timeout)
        except Exception as err:  # noqa: BLE001
            raise to_provider_error(err, []) from err


def _rejections(err: Exception) -> list[tuple[str, int]]:
    """The addresses the server rejected, with the reply code of each."""
    if isinstance(err, aiosmtplib.SMTPRecipientsRefused):
        return [(r.recipient, int(r.code)) for r in err.recipients]
    if isinstance(err, aiosmtplib.SMTPRecipientRefused):
        return [(err.recipient, int(err.code))]
    return []


def to_provider_error(err: BaseException, to: list[str]) -> ProviderError:
    """5xx replies are permanent (an invalid mailbox suppresses its address); 4xx replies, network errors and a refused login are temporary."""
    if isinstance(err, ProviderError):
        return err
    message = str(err) or err.__class__.__name__
    # A refused login is the settings' fault, not the message's: the next provider may work
    if isinstance(err, aiosmtplib.SMTPAuthenticationError):
        return ProviderError(message, False, "auth")
    rejected = _rejections(err) if isinstance(err, Exception) else []
    if rejected:
        # Every recipient was rejected: permanent when all were 5xx, temporary as soon as one was a 4xx
        temporary = next((c for _, c in rejected if c < 500), None)
        if temporary is not None:
            return ProviderError(message, False, f"smtp_{temporary or 'reject'}")
        invalid = [a for a, c in rejected if _is_invalid_mailbox(c)]
        return ProviderError(message, True, f"smtp_{rejected[0][1]}", None, invalid)
    code = int(getattr(err, "code", 0) or 0) if isinstance(err, aiosmtplib.SMTPResponseException) else 0
    # A refused MAIL FROM (any code) is a configuration error: temporary, so the next provider is tried; nobody is suppressed
    if isinstance(err, aiosmtplib.SMTPSenderRefused):
        return ProviderError(message, False, f"smtp_{code}" if code else "sender_refused")
    # A DATA-stage (or other transaction) 5xx fails the message for good, but no address is at fault
    if 500 <= code < 600:
        return ProviderError(message, True, f"smtp_{code}")
    if isinstance(err, aiosmtplib.SMTPNotSupported) or "STARTTLS" in message:
        return ProviderError(message, False, "EREQUIRETLS")
    if isinstance(err, (asyncio.TimeoutError, TimeoutError, aiosmtplib.SMTPTimeoutError)):
        return ProviderError(TIMEOUT_MESSAGE, False, "timeout")
    return ProviderError(message, False, f"smtp_{code}" if code else "network")


def _create(id: str, settings: dict[str, Any], deps: ProviderDeps) -> IQdMessageProvider:
    parsed = smtp_settings_of(settings)
    return SmtpProvider(id, parsed, getattr(deps, "logger", None), float(getattr(deps, "timeout", 30.0) or 30.0))


PROVIDER_TYPE = ProviderType(
    type="smtp",
    title="SMTP (email)",
    channels=["email"],
    settings=[
        ProviderSettingDefinition(key="host", label="Host", type="string", required=True),
        ProviderSettingDefinition(key="port", label="Port", type="number", default=587),
        ProviderSettingDefinition(key="security", label="Security", type="string", default="starttls", description="none, starttls (upgrade, required) or tls (implicit TLS, port 465)"),
        ProviderSettingDefinition(key="user", label="User", type="string"),
        ProviderSettingDefinition(key="password", label="Password", type="string", secret=True),
        ProviderSettingDefinition(key="from", label="From", type="string", required=True, description="Ana <ana@example.com>"),
        ProviderSettingDefinition(key="rejectUnauthorized", label="Verify the certificate", type="boolean", default=True),
    ],
    create=_create,
)
