"""The messaging service: send (validation, templates, suppression, rate limit, idempotency), the delivery worker (retries,
failover), providers, templates, suppressions, webhooks and unsubscribe links — the logic behind the API, the commands and
MCP (a port of the Node reference, decisions 1-29 of the spec)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import os
import re
from contextlib import contextmanager
import secrets as _secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Iterator, Optional

import httpx

from qodalis_server_abstractions import register_plugin_health

from .builtin_providers import BUILTIN_PROVIDER_TYPES
from .model import (BACKOFF_SECONDS, CATEGORIES, CHANNELS, DEFAULT_MAX_ATTACHMENT_BYTES, MAX_ATTACHMENTS, MESSAGE_STATUSES, MESSAGING_ADMIN, MESSAGING_MANAGE, MESSAGING_READ,
                    MESSAGING_SEND, MESSAGING_STATUS_EVENT, PRIORITIES, SECRET_MASK_PREFIX, SUPPRESSION_REASONS, MessagingError,
                    MessageAttachment, OutboundMessage, ProviderDeps, ProviderError, ProviderSettingsError, ProviderType, ProviderWebhookRequest,
                    iso, mask_address, mask_secret, new_id, parse_time, utcnow)
from .store import DuplicateIdempotencyKey, MessageQuery, MessagingStore, Record
from .template import TemplateSyntaxError, check_template, compile_template, render_template

Resolver = Callable[[str, str], Any]
AuditFn = Callable[[dict[str, Any]], Awaitable[None]]

#: FROZEN (rename to qd, 3.1.0): the scrypt salt of the key that signs stored message links; changing it invalidates every link
#: already sent.  Allow-listed in scripts/check-names.allow.
_MESSAGING_SCRYPT_SALT = b"qcli-messaging"
_EMAIL = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
_LANGUAGE = re.compile(r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$")
_ATTACHMENT_NAME_BAD = re.compile(r"[\\/\x00-\x1f\x7f]")
_MEDIA_TYPE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]*(\s*;[ -~]*)?\Z")
_BASE64 = re.compile(r"^[A-Za-z0-9+/]*={0,2}$")
_PROVIDER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_TEMPLATE_KEY = re.compile(r"^[\w.:-]{1,200}$")
#: Settings that say where a provider connects: changing one of a stored provider needs its secrets again.
ENDPOINT_SETTINGS = frozenset({"host", "port", "security", "baseUrl", "url", "rejectUnauthorized"})
DAY = timedelta(days=1)
STUCK = timedelta(minutes=10)  # only for rows without a lease
LEASE = timedelta(minutes=5)
STUCK_CHECK = timedelta(minutes=1)
DRAIN_SECONDS = 30.0
PROVIDER_RELOAD = timedelta(seconds=60)


@dataclass
class MessagingCaller:
    """Who is calling: a signed-in user with permissions, or (code, jobs, a server without sign-in) the system, which may do
    everything (``can_fn`` is ``None``)."""

    name: Optional[str] = None
    user_id: Optional[str] = None
    signed_in: bool = False
    can_fn: Optional[Callable[[str], bool]] = None

    def can(self, permission: str) -> bool:
        return True if self.can_fn is None else bool(self.can_fn(permission))


SYSTEM_CALLER = MessagingCaller()


@dataclass
class TemplateDefault:
    key: str
    channel: str
    text: str
    language: str = "en"
    subject: Optional[str] = None
    html: Optional[str] = None


@dataclass
class _Entry:
    provider: Any
    priority: int
    read_only: bool
    record: Optional[Record] = None


class SecretError(Exception):
    """A stored secret that cannot be decrypted."""

    def __init__(self, key: str) -> None:
        super().__init__("secret cannot be decrypted; enter it again")
        self.key = key


class _WithChannels:
    """A provider whose channels the admin narrowed (the provider object itself is left alone)."""

    def __init__(self, provider: Any, channels: list[str]) -> None:
        self._provider = provider
        self.channels = channels

    def __getattr__(self, name: str) -> Any:
        return getattr(self._provider, name)


def _is_obj(value: Any) -> bool:
    return isinstance(value, dict)


class MessagingService:
    """See the module docstring.  ``audit`` records an entry; ``event_bus`` (set by the plugin) publishes ``messaging:status``."""

    def __init__(
        self, store: MessagingStore, *, now: Callable[[], datetime] = utcnow, audit: Optional[AuditFn] = None,
        logger: Optional[logging.Logger] = None, http: Optional[httpx.AsyncClient] = None, per_recipient_per_hour: int = 20,
        retention_days: int = 90, recipient_resolver: Optional[Resolver] = None, secret: Optional[str] = None,
        public_url: Optional[str] = None, tick_seconds: float = 2.0, provider_timeout: float = 30.0,
        allow_private_webhook_hosts: bool = False, send_deadline: float = 120.0, concurrency: int = 4,
        max_attachment_bytes: int = DEFAULT_MAX_ATTACHMENT_BYTES,
    ) -> None:
        self.store = store
        self._now = now
        self._audit_fn = audit
        self.log = logger or logging.getLogger("qd.messaging")
        self.per_recipient_per_hour = per_recipient_per_hour
        self.retention_days = retention_days
        #: The most decoded bytes of attachments one message takes (default 10 MB).
        self.max_attachment_bytes = max_attachment_bytes
        self.recipient_resolver = recipient_resolver
        self.secret = secret or None
        self.public_url = (public_url or "").rstrip("/") or None
        self.tick_seconds = tick_seconds
        self.provider_timeout = provider_timeout
        #: The overall time limit of one send (every protocol step included); below the 5-minute lease.
        self.send_deadline = min(send_deadline, LEASE.total_seconds() - 30)
        self.concurrency = max(1, concurrency)
        self._stopping = False
        self._inflight: set[asyncio.Task[Any]] = set()
        self._key_locks: dict[str, asyncio.Lock] = {}
        self.event_bus: Any = None
        self._owns_http = http is None
        self._http = http or httpx.AsyncClient(timeout=provider_timeout, follow_redirects=False)
        self._sign_secret = secret or _secrets.token_hex(32)
        self._key = hashlib.scrypt(self._sign_secret.encode(), salt=_MESSAGING_SCRYPT_SALT, n=2 ** 14, r=8, p=1, dklen=32)
        self.provider_types: dict[str, ProviderType] = {t.type: t for t in BUILTIN_PROVIDER_TYPES}
        self.providers: dict[str, _Entry] = {}
        self.defaults: dict[tuple[str, str, str], TemplateDefault] = {}
        #: Stored providers that failed to start (type unknown, settings invalid): shown in the list.
        self.provider_errors: dict[str, str] = {}
        #: The health list (contract 37): one entry per provider that reaches something outside the process, ``messaging:<provider id>``.
        self._health_services: Any = None
        self._health_handles: dict[str, Any] = {}
        self._deps = ProviderDeps(http=self._http, now=self._now, logger=self.log, allow_files=True, capture=self._capture, timeout=provider_timeout,
                                 allow_private_hosts=allow_private_webhook_hosts)
        self._stored_deps = ProviderDeps(http=self._http, now=self._now, logger=self.log, allow_files=False, capture=self._capture,
                                         timeout=provider_timeout, allow_private_hosts=allow_private_webhook_hosts)
        self._task: Optional[asyncio.Task[None]] = None
        self._wake_event: Optional[asyncio.Event] = None
        self._tick_lock = asyncio.Lock()
        self._again = False
        self._rescan = asyncio.Event()  # set by wake() / a second tick: the running tick looks for new work
        self._last_stuck: Optional[datetime] = None
        self._last_reload: Optional[datetime] = None
        self._reload_lock = asyncio.Lock()
        #: The announcements of provider changes still being published (kept so they are not collected).
        self._announcing: set = set()
        self._writes_in_flight = 0
        self._write_epoch = 0
        self._background: set[asyncio.Task[Any]] = set()
        if not secret:
            self.log.warning("messaging: no secret is set: unsubscribe links stop working and stored provider secrets are not encrypted "
                             "across a restart")

    # -- helpers --------------------------------------------------------------------------------------------------

    def now(self) -> datetime:
        return self._now()

    async def audit(self, event: str, caller: MessagingCaller, target: str, details: str, properties: Optional[dict[str, Any]] = None) -> None:
        if self._audit_fn is None:
            return
        try:
            who = caller.name or (caller.user_id if caller.signed_in else None) or "system"
            entry: dict[str, Any] = {"event": event, "username": who, "actor": who, "target": target, "details": details}
            if caller.user_id:
                entry["actor_id"] = caller.user_id
            if properties:
                entry["properties"] = properties
            await self._audit_fn(entry)
        except Exception as exc:  # noqa: BLE001 - the audit log is best effort
            self.log.warning("messaging: audit failed: %s", exc)

    @staticmethod
    def require(caller: MessagingCaller, permission: str) -> None:
        if not caller.can(permission):
            raise MessagingError(f"requires {permission}", 403)

    # -- secrets --------------------------------------------------------------------------------------------------

    def _encrypt(self, text: str) -> str:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        iv = os.urandom(12)
        sealed = AESGCM(self._key).encrypt(iv, text.encode(), None)
        body, tag = sealed[:-16], sealed[-16:]
        b64 = lambda b: base64.b64encode(b).decode()  # noqa: E731
        return f"enc1:{b64(iv)}.{b64(tag)}.{b64(body)}"

    def _decrypt(self, value: str) -> str:
        if not value.startswith("enc1:"):
            return value
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        iv, tag, body = (base64.b64decode(p) for p in value[5:].split("."))
        return AESGCM(self._key).decrypt(iv, body + tag, None).decode()

    def _secret_keys(self, type_name: str) -> set[str]:
        t = self.provider_types.get(type_name)
        return {s.key for s in (t.settings if t else []) if s.secret}

    def _seal(self, type_name: str, settings: dict[str, Any]) -> dict[str, Any]:
        if not self.secret:
            return settings
        keys = self._secret_keys(type_name)
        return {k: (self._encrypt(v) if k in keys and isinstance(v, str) and v and not v.startswith("enc1:") else v) for k, v in settings.items()}

    def _open(self, type_name: str, settings: dict[str, Any], strict: bool = True) -> dict[str, Any]:
        """The settings with their secrets decrypted.  A secret sealed with another key (the ``secret`` option changed or went away)
        counts as missing: ``strict`` raises :class:`SecretError` (the provider is not started), else it is left empty."""
        keys = self._secret_keys(type_name)
        out = {}
        for k, v in settings.items():
            try:
                out[k] = self._decrypt(v) if k in keys and isinstance(v, str) else v
            except Exception:  # noqa: BLE001
                if strict:
                    raise SecretError(k) from None
                out[k] = ""
        return out

    # -- provider types and instances -----------------------------------------------------------------------------

    def register_provider_type(self, type_: ProviderType) -> None:
        self.provider_types[type_.type] = type_
        self._spawn(self.start_stored())  # stored providers of this type that could not start before

    def list_provider_types(self) -> list[ProviderType]:
        return list(self.provider_types.values())

    def set_health_services(self, services: Any) -> None:
        """Gets the server's plugin services: the providers are listed in the health list from now on (and again after every change)."""
        self._health_services = services
        self._sync_health()

    def _sync_health(self) -> None:
        """Lists every provider that reaches something outside the process (not ``console`` and ``capture``) as ``messaging:<id>``: ``unknown`` until its first send."""
        if self._health_services is None:
            return
        wanted = {
            pid: getattr(entry.provider, "type", None) or "custom"
            for pid, entry in self.providers.items() if getattr(entry.provider, "type", None) not in ("console", "capture")
        }
        for pid in [pid for pid in self._health_handles if pid not in wanted]:
            self._health_handles.pop(pid).unregister()
        for pid, type_ in wanted.items():
            if pid not in self._health_handles:
                self._health_handles[pid] = register_plugin_health(self._health_services, f"messaging:{pid}", f"Messaging: {pid}", f"{type_} provider")

    def clear_health(self) -> None:
        """Takes the entries out of the health list (the plugin stops)."""
        for handle in self._health_handles.values():
            handle.unregister()
        self._health_handles.clear()

    def add_provider(self, provider: Any, priority: int = 100) -> None:
        """A provider instance made in code (read-only in the Console); ``priority`` orders the failover (lower first)."""
        self.providers[provider.id] = _Entry(provider, priority, True)
        self._sync_health()

    def add_builtin_provider(self, type_name: str, provider_id: Optional[str] = None, priority: int = 1000) -> None:
        pid = provider_id or type_name
        self.add_provider(self.provider_types[type_name].create(pid, {}, self._deps), priority)

    def _spawn(self, coro: Awaitable[Any]) -> None:
        try:
            task = asyncio.get_running_loop().create_task(coro)  # type: ignore[arg-type]
        except RuntimeError:  # no loop yet: the startup does it
            coro.close()  # type: ignore[attr-defined]
            return
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def start(self) -> None:
        await self.store.ready()
        await self.start_stored()
        await self.store.requeue_stuck(self.now() - STUCK, self.now())

    @contextmanager
    def _provider_write(self) -> Iterator[None]:
        """Brackets a local provider write (create, update, delete): a reload that overlaps it gives way (see :meth:`reload_providers`)."""
        self._writes_in_flight += 1
        self._write_epoch += 1
        try:
            yield
        finally:
            self._writes_in_flight -= 1
            self._write_epoch += 1

    async def reload_providers(self) -> None:
        """Another process may have created, changed or removed a stored provider: picks up the differences (every 60 s, and once
        for a send forced to an unknown provider).  One reload runs at a time (a concurrent caller waits for it).  A local provider
        write that overlaps the read (before, during or just after it) makes the reload read again, up to 3 times, and then give
        way (the next reload retries): a list read around a write could drop the new provider or put the old settings back.  The list
        is applied in one synchronous step."""
        async with self._reload_lock:
            for _ in range(3):
                if self._writes_in_flight:
                    await asyncio.sleep(0.01)
                    continue
                epoch = self._write_epoch
                records = await self.store.list_providers()
                if self._writes_in_flight or epoch != self._write_epoch:
                    continue
                ids = {r["id"] for r in records}
                for pid, entry in list(self.providers.items()):
                    if not entry.read_only and entry.record is not None and pid not in ids:
                        self.providers.pop(pid, None)
                        self.provider_errors.pop(pid, None)
                await self.start_stored(records, only_changed=True)  # no await inside: one step (it also syncs the health list)
                return

    async def start_stored(self, records: Optional[list[Record]] = None, only_changed: bool = False) -> None:
        for record in records if records is not None else await self.store.list_providers():
            known = self.providers.get(record["id"])
            if known is not None and known.read_only:
                continue
            if only_changed and known is not None and known.record == record:
                continue
            try:
                self._instantiate(record)
                self.provider_errors.pop(record["id"], None)
            except SecretError as exc:
                self.providers.pop(record["id"], None)
                self.provider_errors[record["id"]] = str(exc)
                self.log.warning("messaging: provider %s did not start: %s", record["id"], exc)
            except Exception as exc:  # noqa: BLE001
                text = exc.args[0] if isinstance(exc, (ProviderSettingsError, KeyError)) or str(exc).startswith("unknown provider type") else "invalid settings"
                self.provider_errors[record["id"]] = str(text)
                self.log.warning("messaging: provider %s did not start: %s", record["id"], text)
        self._sync_health()

    def _instantiate(self, record: Record) -> None:
        t = self.provider_types.get(record["type"])
        if t is None:
            raise ValueError(f"unknown provider type: {record['type']} (is its package installed?)")
        provider = t.create(record["id"], self._open(record["type"], record["settings"]), self._stored_deps)
        self.providers[record["id"]] = _Entry(provider, record["priority"], False, record)

    # -- templates ------------------------------------------------------------------------------------------------

    def register_template(self, template: TemplateDefault) -> None:
        try:
            for source in (template.text, template.subject, template.html):
                if source:
                    compile_template(source)
        except TemplateSyntaxError as exc:
            raise ValueError(f"default template {template.key}: {exc}") from exc
        self.defaults[(template.key, template.channel, template.language or "en")] = template

    @staticmethod
    def _default_record(t: TemplateDefault) -> Record:
        return {"key": t.key, "language": t.language, "channel": t.channel, "subject": t.subject, "text": t.text, "html": t.html,
                "version": 1, "updatedAt": None, "updatedBy": None, "isDefault": True}

    @staticmethod
    def template_json(t: Record) -> Record:
        return {"key": t["key"], "language": t["language"], "channel": t["channel"], "subject": t.get("subject"), "text": t["text"],
                "html": t.get("html"), "version": t["version"], "updatedAt": iso(t.get("updatedAt")), "updatedBy": t.get("updatedBy"),
                "isDefault": bool(t.get("isDefault"))}

    async def find_template(self, key: str, channel: str, language: str) -> Optional[Record]:
        """(key, channel, language), then the language's base (``pt-BR`` to ``pt``), then ``en``; an override wins at each step."""
        languages: list[str] = []
        for lang in (language, language.split("-")[0], "en"):
            if lang and lang not in languages:
                languages.append(lang)
        for lang in languages:
            override = await self.store.get_template(key, channel, lang)
            if override:
                return override
            d = self.defaults.get((key, channel, lang))
            if d:
                return self._default_record(d)
        return None

    async def template_choices(self) -> list[Record]:
        """The template keys (defaults and stored), one per key with the channels it has: what a form picks from (the choice provider checks the caller's permission)."""
        out: dict[str, set[str]] = {}
        for d in self.defaults.values():
            out.setdefault(d.key, set()).add(d.channel)
        for o in await self.store.list_templates():
            out.setdefault(o["key"], set()).add(o["channel"])
        return [{"key": key, "channels": sorted(channels)} for key, channels in sorted(out.items())]

    def channel_choices(self) -> list[Record]:
        """The channels and the providers that send on them (enabled ones only)."""
        return [
            {"channel": channel, "providers": sorted(
                pid for pid, e in self.providers.items() if (e.record["enabled"] if e.record else True) and channel in tuple(e.provider.channels))}
            for channel in CHANNELS
        ]

    async def list_templates(self, caller: MessagingCaller, q: Optional[dict[str, Any]] = None) -> Record:
        self.require(caller, MESSAGING_MANAGE)
        skip, take = self.paging(q or {})
        out: dict[tuple[str, str, str], Record] = {k: self._default_record(d) for k, d in self.defaults.items()}
        for o in await self.store.list_templates():
            out[(o["key"], o["channel"], o["language"])] = o
        ordered = [self.template_json(v) for _, v in sorted(out.items())]
        return {"items": ordered[skip:skip + take], "total": len(ordered)}

    @staticmethod
    def check_channel(channel: Any) -> str:
        if not isinstance(channel, str) or channel not in CHANNELS:
            raise MessagingError(f"channel must be one of: {', '.join(CHANNELS)}", 400, "channel")
        return channel

    @staticmethod
    def check_language(language: Any) -> str:
        lang = language if isinstance(language, str) and language else "en"
        if len(lang) > 35 or not _LANGUAGE.match(lang):
            raise MessagingError("language must be a language code such as en or pt-BR", 400, "language")
        return lang

    async def get_template(self, caller: MessagingCaller, key: str, channel: str, language: str) -> Record:
        self.require(caller, MESSAGING_MANAGE)
        c = self.check_channel(channel)
        found = await self.store.get_template(key, c, language)
        if found is None and (key, c, language) in self.defaults:
            found = self._default_record(self.defaults[(key, c, language)])
        if found is None:
            raise MessagingError("template not found", 404)
        return self.template_json(found)

    @staticmethod
    def _compile_all(parts: dict[str, Optional[str]]) -> None:
        for field_name in ("subject", "text", "html"):
            source = parts.get(field_name)
            if isinstance(source, str) and source:
                check_template(source, field_name)

    async def save_template(self, caller: MessagingCaller, key: str, channel_raw: str, language: str, body: Any) -> Record:
        self.require(caller, MESSAGING_MANAGE)
        channel = self.check_channel(channel_raw)
        self.check_language(language)
        if not _TEMPLATE_KEY.match(key):
            raise MessagingError("the template key may contain letters, digits and . _ : -", 400, "key")
        b = body if _is_obj(body) else {}
        text = b.get("text") if isinstance(b.get("text"), str) else ""
        if not text.strip():
            raise MessagingError("text is required", 400, "text")
        subject = b["subject"] if isinstance(b.get("subject"), str) and b["subject"] else None
        html = b["html"] if isinstance(b.get("html"), str) and b["html"] else None
        if len(text) > 100_000 or len(html or "") > 200_000 or len(subject or "") > 500:
            raise MessagingError("the template is too long", 400, "text")
        self._compile_all({"subject": subject, "text": text, "html": html})
        existing = await self.store.get_template(key, channel, language)
        if existing is None and (key, channel, language) in self.defaults:
            existing = self._default_record(self.defaults[(key, channel, language)])
        record: Record = {"key": key, "channel": channel, "language": language, "subject": subject, "text": text, "html": html,
                          "version": (existing["version"] if existing else 0) + 1, "updatedAt": self.now(),
                          "updatedBy": caller.name[:200] if caller.name else None, "isDefault": False}
        await self.store.save_template(record)
        await self.audit("messaging.template.save", caller, f"messaging:template/{key}/{channel}/{language}",
                         f"Template saved: {key} {channel} {language}", {"key": key, "channel": channel, "language": language, "version": record["version"]})
        return self.template_json(record)

    async def reset_template(self, caller: MessagingCaller, key: str, channel_raw: str, language: str) -> None:
        self.require(caller, MESSAGING_MANAGE)
        channel = self.check_channel(channel_raw)
        if not await self.store.delete_template(key, channel, language):
            raise MessagingError("there is no override to reset", 404)
        await self.audit("messaging.template.reset", caller, f"messaging:template/{key}/{channel}/{language}",
                         f"Template reset to its default: {key} {channel} {language}", {"key": key, "channel": channel, "language": language})

    @staticmethod
    def _render_parts(t: dict[str, Any], data: dict[str, Any], time_zone: Optional[str] = None) -> Record:
        try:
            return {"subject": render_template(t["subject"], data, False, time_zone) if t.get("subject") else None,
                    "text": render_template(t["text"], data, False, time_zone) if t.get("text") else None,
                    "html": render_template(t["html"], data, True, time_zone) if t.get("html") else None}
        except TemplateSyntaxError as exc:
            raise MessagingError(exc.message, 400, None, exc.position) from exc
        except ValueError as exc:  # a runaway template
            raise MessagingError(str(exc) or "the template is too large to render", 400) from exc

    async def preview(self, caller: MessagingCaller, body: Any) -> Record:
        self.require(caller, MESSAGING_MANAGE)
        b = body if _is_obj(body) else {}
        data = b["data"] if _is_obj(b.get("data")) else {}
        if _is_obj(b.get("source")):
            src = {k: (b["source"][k] if isinstance(b["source"].get(k), str) else None) for k in ("subject", "text", "html")}
            self._compile_all(src)
            return self._render_parts(src, data)
        channel = self.check_channel(b.get("channel"))
        t = await self.find_template(str(b.get("key") or ""), channel, self.check_language(b.get("language")))
        if t is None:
            raise MessagingError("template not found", 404, "key")
        return self._render_parts(t, data)

    async def test_send(self, caller: MessagingCaller, body: Any) -> Record:
        self.require(caller, MESSAGING_MANAGE)
        b = body if _is_obj(body) else {}
        to = [b["to"]] if isinstance(b.get("to"), str) else (b["to"] if isinstance(b.get("to"), list) else [])
        result = await self._enqueue({"channel": self.check_channel(b.get("channel")), "to": to, "template": str(b.get("key") or ""),
                                      "language": b.get("language") if isinstance(b.get("language"), str) else None,
                                      "data": b["data"] if _is_obj(b.get("data")) else {}, "tags": ["test"], "priority": "high"}, caller)
        return {"id": result["id"], **({"ids": result["ids"]} if len(result["ids"]) > 1 else {})}

    # -- send -----------------------------------------------------------------------------------------------------

    @staticmethod
    def _normalize_address(channel: str, address: Any) -> str:
        if not isinstance(address, str) or not address.strip():
            raise MessagingError("every recipient must be a non-empty string", 400, "to")
        a = address.strip()
        if len(a) > 320:
            raise MessagingError("a recipient is too long", 400, "to")
        if channel == "email":
            if not _EMAIL.match(a):
                raise MessagingError(f"not a valid email address: {a}", 400, "to")
            return a.lower()
        return a

    def supports_attachments(self, channel: str, provider: Optional[str] = None) -> bool:
        """True when a provider that would send on this channel (the named one, when given) supports attachments."""
        return len(self._chain_for({"channel": channel, "providerForced": provider, "attachments": [{"name": "", "contentType": "", "size": 0}]})) > 0

    def _too_large(self) -> MessagingError:
        return MessagingError(f"attachments: at most {self.max_attachment_bytes} bytes in all", 400, "attachments", code="attachments_too_large")

    def _normalize_attachments(self, raw: Any) -> list[MessageAttachment]:
        """Checks the attachments of a send and returns them as base64 with the size taken from the decoded bytes."""
        if raw is None:
            return []
        if not isinstance(raw, (list, tuple)):
            raise MessagingError("attachments must be a list", 400, "attachments", code="invalid_attachment")
        if len(raw) > MAX_ATTACHMENTS:
            raise MessagingError(f"attachments: at most {MAX_ATTACHMENTS}", 400, "attachments", code="too_many_attachments")
        maximum = self.max_attachment_bytes

        def bad(message: str, n: int) -> MessagingError:
            return MessagingError(f"attachments[{n}]: {message}", 400, "attachments", code="invalid_attachment")

        total = 0
        out: list[MessageAttachment] = []
        for n, item in enumerate(raw):
            if not _is_obj(item):
                raise bad("must be an object", n)
            name, content = item.get("name"), item.get("content")
            # A name is shown and saved by receivers: a path or a control character would let a sender choose where it lands
            if not isinstance(name, str) or not 1 <= len(name) <= 200 or _ATTACHMENT_NAME_BAD.search(name) or name in (".", ".."):
                raise bad("name: 1 to 200 characters, no path separators or control characters", n)
            content_type = item.get("contentType")
            if content_type is None or content_type == "":
                content_type = "application/octet-stream"
            if not isinstance(content_type, str) or len(content_type) > 255 or not _MEDIA_TYPE.match(content_type):
                raise bad("contentType must be a media type such as application/pdf", n)
            if isinstance(content, str):
                b64 = re.sub(r"\s+", "", content)
                if len(b64) % 4 != 0 or not _BASE64.match(b64):
                    raise bad("content must be base64", n)
                # Refused from the length alone, before decoding a huge text
                if (len(b64) * 3) // 4 - 2 > maximum - total:
                    raise self._too_large()
                try:
                    data = base64.b64decode(b64, validate=True)
                except ValueError:
                    raise bad("content must be base64", n) from None
            elif isinstance(content, (bytes, bytearray, memoryview)):
                data = bytes(content)
            else:
                raise bad("content must be base64 text or bytes", n)
            total += len(data)
            if total > maximum:
                raise self._too_large()
            out.append(MessageAttachment(name, content_type.strip(), base64.b64encode(data).decode("ascii"), len(data)))
        return out

    async def send(self, message: dict[str, Any], caller: MessagingCaller = SYSTEM_CALLER) -> Record:
        """Queues a message: ``{id, status, ids}`` (see ``IQdMessaging.send``)."""
        self.require(caller, MESSAGING_SEND)
        return await self._enqueue(message, caller)

    async def _enqueue(self, inp: Any, caller: MessagingCaller) -> Record:
        """Same idempotency key at once: one at a time per key, so a concurrent duplicate finds the first message and returns it."""
        key = inp.get("idempotencyKey") if isinstance(inp, dict) else None
        if not isinstance(key, str) or not key:
            return await self._enqueue_once(inp, caller)
        lock = self._key_locks.setdefault(key, asyncio.Lock())
        try:
            async with lock:
                return await self._enqueue_once(inp, caller)
        finally:
            if not lock.locked() and self._key_locks.get(key) is lock and not getattr(lock, "_waiters", None):
                self._key_locks.pop(key, None)

    async def _first_with_key(self, key: str, since: datetime) -> Optional[Record]:
        first = await self.store.find_by_idempotency_key(key, since)
        if first is None:
            return None
        ids = [first["id"]]  # push and chat made one message per recipient: the others carry the key with #2, #3, ...
        n = 2
        while True:
            nxt = await self.store.find_by_idempotency_key(f"{key}#{n}", since)
            if not nxt:
                break
            ids.append(nxt["id"])
            n += 1
        return {"id": first["id"], "status": first["status"], "ids": ids}

    async def _prepare(self, inp: Any) -> Record:
        """Every check of a send, the one place both ``send`` and ``check_send`` get them from: the shape of the message, the category, priority, tags,
        idempotency key, provider, language and time, a key already used within 24 hours (``{"duplicate": ...}``: the answer is the first message), the
        recipients, the content with the template rendered, the attachments and the providers that take them.  Writes nothing."""
        if not _is_obj(inp):
            raise MessagingError("the message must be an object", 400)
        channel = self.check_channel(inp.get("channel"))
        category = inp.get("category", "transactional")
        if category not in CATEGORIES:
            raise MessagingError(f"category must be one of: {', '.join(CATEGORIES)}", 400, "category")
        priority = inp.get("priority", "normal")
        if priority not in PRIORITIES:
            raise MessagingError(f"priority must be one of: {', '.join(PRIORITIES)}", 400, "priority")
        tags_in = inp.get("tags", [])
        if not isinstance(tags_in, list) or len(tags_in) > 20 or any(not isinstance(t, str) or not t or len(t) > 64 for t in tags_in):
            raise MessagingError("tags: up to 20 texts of up to 64 characters", 400, "tags")
        tags = sorted(dict.fromkeys(tags_in))
        key = inp.get("idempotencyKey")
        if key is not None and (not isinstance(key, str) or not key or len(key) > 190 or "#" in key):
            raise MessagingError("idempotencyKey: a text of up to 190 characters without #", 400, "idempotencyKey")
        forced = inp.get("provider")
        if forced is not None and (not isinstance(forced, str) or len(forced) > 64):
            raise MessagingError("provider: a provider id", 400, "provider")
        language = self.check_language(inp.get("language"))
        send_at: Optional[datetime] = None
        raw_at = inp.get("sendAt")
        if raw_at not in (None, ""):
            send_at = parse_time(raw_at)
            if send_at is None:
                raise MessagingError("sendAt must be a date and time (ISO 8601)", 400, "sendAt")

        now = self.now()
        if key:
            since = now - DAY
            existing = await self._first_with_key(key, since)
            if existing is not None:
                return {"duplicate": existing, "now": now}

        to_in = inp.get("to")
        if to_in is not None and not isinstance(to_in, list):
            raise MessagingError("to must be a list", 400, "to")
        recipients: list[Any] = list(to_in or [])
        if not recipients and inp.get("userId"):
            if self.recipient_resolver is None:
                raise MessagingError("no recipients: to is empty and the host has no recipient resolver", 400, "to")
            resolved = self.recipient_resolver(str(inp["userId"]), channel)
            recipients = list(await resolved if asyncio.iscoroutine(resolved) or isinstance(resolved, Awaitable) else resolved)
        if not recipients:
            raise MessagingError("to: at least one recipient is required", 400, "to")
        if len(recipients) > 50:
            raise MessagingError("to: at most 50 recipients", 400, "to")
        everyone = list(dict.fromkeys(self._normalize_address(channel, a) for a in recipients))

        subject, text, html = inp.get("subject"), inp.get("text"), inp.get("html")
        for name, value in (("subject", subject), ("text", text), ("html", html)):
            if value is not None and not isinstance(value, str):
                raise MessagingError(f"{name} must be a text", 400, name)
        data = inp.get("data")
        if data is not None and not _is_obj(data):
            raise MessagingError("data must be an object", 400, "data")
        template = inp.get("template")
        if template:
            t = await self.find_template(str(template), channel, language)
            if t is None:
                raise MessagingError(f"unknown template: {template} ({channel}, {language})", 400, "template")
            rendered = self._render_parts(t, data or {}, inp.get("timeZone") if isinstance(inp.get("timeZone"), str) else None)
            subject, text, html = rendered["subject"], rendered["text"], rendered["html"]
        if isinstance(subject, str):
            subject = re.sub(r"[\r\n]+", " ", subject)  # a header never carries a line break
        if not text and not html:
            raise MessagingError("text or html is required (or a template)", 400, "text")
        if channel == "email" and not subject:
            raise MessagingError("subject is required for email", 400, "subject")
        if len(subject or "") > 500:
            raise MessagingError("subject is too long (500 characters)", 400, "subject")
        if len(text or "") + len(html or "") > 1_000_000:
            raise MessagingError("the message is too large", 400, "text")
        attachments = self._normalize_attachments(inp.get("attachments"))
        # Providers exist for the channel but none sends files: the caller decides what to do (the reports plugin sends links)
        if attachments and not self.supports_attachments(channel, inp.get("provider")) and self._providers_for(channel, inp.get("provider")):
            named = f" named {inp.get('provider')}" if inp.get("provider") else ""
            raise MessagingError(f"no {channel} provider{named} supports attachments", 400, "attachments", code="attachments_unsupported")
        attachment_info = [{"name": a.name, "contentType": a.content_type, "size": a.size} for a in attachments]

        return {"channel": channel, "category": category, "priority": priority, "tags": tags, "key": key, "forced": forced, "language": language, "send_at": send_at,
                "now": now, "everyone": everyone, "subject": subject, "text": text, "html": html, "data": data, "template": template, "attachments": attachments,
                "attachment_info": attachment_info}

    async def _screen(self, channel: str, everyone: list[str], category: str, priority: str, now: datetime) -> tuple[list[str], list[str], bool]:
        """Suppression and the rate limit, per recipient: who would get the message (``kept``), why the others would not (``dropped``) and whether a
        suppression was among the reasons."""
        dropped: list[str] = []
        kept: list[str] = []
        suppressed_any = False
        exempt = priority == "high" and category == "transactional"
        for address in everyone:
            s = await self.store.get_suppression(channel, address)
            if s and (s["reason"] != "unsubscribe" or category == "marketing"):
                dropped.append(f"{mask_address(address)} suppressed ({s['reason']})")
                suppressed_any = True
                continue
            if not exempt and self.per_recipient_per_hour > 0 and \
                    await self.store.count_recent(channel, address, now - timedelta(hours=1)) >= self.per_recipient_per_hour:
                dropped.append(f"{mask_address(address)} rate limited")
                continue
            kept.append(address)
        return kept, dropped, suppressed_any

    async def check_send(self, message: Any, caller: MessagingCaller = SYSTEM_CALLER) -> Record:
        """What ``send`` would do with ``message``, without doing it: the same checks (``_prepare``), the template rendered with its data and per recipient
        whether the message would be kept or dropped (suppressed, rate limited); a repeated idempotency key answers with the first message and sends nothing.
        Nothing is queued, no provider is called and no key is released."""
        self.require(caller, MESSAGING_SEND)
        p = await self._prepare(message)
        if "duplicate" in p:
            return {"channel": self.check_channel(message.get("channel")), "to": [], "dropped": [], "subject": None, "text": None, "html": None, "template": None,
                    "priority": "normal", "sendAt": None, "duplicateOf": p["duplicate"]["id"], "attachments": []}
        _kept, dropped, _suppressed = await self._screen(p["channel"], p["everyone"], p["category"], p["priority"], p["now"])
        return {"channel": p["channel"], "to": p["everyone"], "dropped": dropped, "subject": p["subject"] or None, "text": p["text"] or None, "html": p["html"] or None,
                "template": str(p["template"]) if p["template"] else None, "priority": p["priority"], "sendAt": p["send_at"].isoformat() if p["send_at"] else None,
                "attachments": [a["name"] for a in p["attachment_info"]]}

    async def _enqueue_once(self, inp: Any, caller: MessagingCaller) -> Record:
        p = await self._prepare(inp)
        if "duplicate" in p:
            return p["duplicate"]
        channel, category, priority, tags, key, forced = p["channel"], p["category"], p["priority"], p["tags"], p["key"], p["forced"]
        language, send_at, now, everyone = p["language"], p["send_at"], p["now"], p["everyone"]
        subject, text, html, data, template, attachments, attachment_info = p["subject"], p["text"], p["html"], p["data"], p["template"], p["attachments"], p["attachment_info"]
        if key:
            await self.store.release_idempotency_keys(key, now - DAY)  # a key older than 24 hours is free again
        kept, dropped, suppressed_any = await self._screen(channel, everyone, category, priority, now)
        base: Record = {
            "id": new_id(), "channel": channel, "to": everyone, "userId": str(inp["userId"])[:200] if inp.get("userId") else None,
            "subject": subject or None, "text": text or None, "html": html or None, "template": str(template) if template else None,
            "data": data or None, "language": language if template else None, "category": category, "tags": tags, "priority": priority,
            "sendAt": send_at, "idempotencyKey": key, "providerForced": forced, "provider": None, "providerMessageId": None,
            "status": "queued", "attempts": 0, "providerAttempts": 0, "nextAttemptAt": None, "error": None, "createdAt": now,
            "updatedAt": now, "createdBy": caller.name[:200] if caller.name else None, "attachments": attachment_info,
        }
        if not kept:  # nothing is sent: the final status is the answer
            status = "suppressed" if suppressed_any else "rate_limited"
            message = {**base, "status": status}
            try:
                await self.store.insert_message(message, {"messageId": message["id"], "status": status, "at": now, "detail": "; ".join(dropped)})
            except DuplicateIdempotencyKey:
                existing = await self._first_with_key(key or "", now - DAY)
                if existing is None:
                    raise
                return existing
            await self.audit("messaging.send", caller, f"messaging:message/{message['id']}", f"Message {status}", {"id": message["id"]})
            await self._publish(message)
            return {"id": message["id"], "status": status, "ids": [message["id"]]}
        # Push and chat: one message per recipient (a retry never repeats a delivery that worked for another device or chat);
        # email keeps one message for all its recipients
        groups = [kept] if channel == "email" else [[a] for a in kept]
        batch: list[tuple] = []
        stored_content = [a.to_record() for a in attachments]
        for n, to in enumerate(groups):
            message = {**base, "id": base["id"] if n == 0 else new_id(), "to": to,
                       "idempotencyKey": f"{key}#{n + 1}" if key and n > 0 else key}
            detail = f"dropped: {'; '.join(dropped)}" if n == 0 and dropped else None
            # The content is kept per message (a retry, even after a restart, sends it again) and goes with the message's retention
            batch.append((message, {"messageId": message["id"], "status": "queued", "at": now, "detail": detail}, stored_content))
        try:
            await self.store.insert_messages(batch)  # one transaction: a repeat of the key finds every id
        except DuplicateIdempotencyKey:  # two sends of one key raced (another process): the first message wins
            existing = await self._first_with_key(key or "", now - DAY)
            if existing is None:
                raise
            return existing
        ids: list[str] = []
        for message, *_ in batch:
            await self.audit("messaging.send", caller, f"messaging:message/{message['id']}", "Message queued", {"id": message["id"]})
            await self._publish(message)
            ids.append(message["id"])
        self.wake()
        return {"id": ids[0], "status": "queued", "ids": ids}

    # -- worker ---------------------------------------------------------------------------------------------------

    def start_worker(self) -> None:
        """Starts the delivery worker (a tick every ``tick_seconds``, plus a wake-up on send); 0 seconds: tests call ``tick()``."""
        if self._task is not None or self.tick_seconds <= 0:
            return
        self._stopping = False
        self._wake_event = asyncio.Event()
        self._task = asyncio.get_running_loop().create_task(self._run_worker())

    async def stop_worker(self) -> None:
        """Stops claiming and lets the sends in flight finish (up to 30 s); it does not cancel them."""
        self._stopping = True
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        inflight = [t for t in self._inflight if not t.done()]
        if inflight:
            _, pending = await asyncio.wait(inflight, timeout=DRAIN_SECONDS)
            if pending:
                self.log.warning("messaging: %d send(s) still running after %s s; their leases expire and they are requeued", len(pending), DRAIN_SECONDS)
        for t in list(self._background):
            t.cancel()

    async def close(self) -> None:
        await self.stop_worker()
        if self._owns_http:
            await self._http.aclose()

    def wake(self) -> None:
        self._rescan.set()
        if self._wake_event is not None:
            self._wake_event.set()

    async def _run_worker(self) -> None:
        assert self._wake_event is not None
        while True:
            try:
                await asyncio.wait_for(self._wake_event.wait(), self.tick_seconds)
            except asyncio.TimeoutError:
                pass
            self._wake_event.clear()
            try:
                await self.tick()
            except Exception as exc:  # noqa: BLE001
                self.log.warning("messaging: delivery tick failed: %s", exc)

    async def tick(self) -> int:
        """One pass of the worker: claims the queued messages that are due (a batch of 50, oldest first) and delivers up to
        ``concurrency`` of them at once; the number handled."""
        if self._tick_lock.locked():
            self._again = True
            self._rescan.set()
            return 0
        handled = 0
        async with self._tick_lock:
            await self._requeue_stuck_sometimes()  # outside the delivery loop
            running: set[asyncio.Task[Any]] = set()

            async def one(message: Record) -> None:
                try:
                    await self._deliver(message)
                except Exception as exc:  # noqa: BLE001
                    self.log.warning("messaging: delivering %s failed: %s", message["id"], exc)

            seen: set[str] = set()
            while True:
                self._again = False
                self._rescan.clear()
                # Claim whenever a slot is free (a fast message does not wait for a slow send of the same batch)
                while not self._stopping and len(running) < self.concurrency:
                    fresh = [m for m in await self.store.list_due(self.now(), 50) if m["id"] not in seen]
                    started = False
                    for listed in fresh:
                        if len(running) >= self.concurrency:
                            break
                        seen.add(listed["id"])
                        # One conditional step: still queued and due now; the row delivered is the one claimed
                        message = await self.store.claim(listed["id"], self.now(), lease_until=self.now() + LEASE)
                        if message is not None:
                            handled += 1
                            started = True
                            task = asyncio.ensure_future(one(message))
                            running.add(task)
                            self._inflight.add(task)
                    if not started:
                        break
                if not running:
                    if self._stopping or not self._again:
                        break
                    continue
                waiter = asyncio.ensure_future(self._rescan.wait())
                try:
                    done, _ = await asyncio.wait({*running, waiter}, timeout=self.tick_seconds, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    waiter.cancel()
                done = {t for t in done if t is not waiter}
                running -= done
                self._inflight.difference_update(done)
        return handled

    async def _requeue_stuck_sometimes(self) -> None:
        now = self.now()
        if self._last_stuck is not None and now - self._last_stuck < STUCK_CHECK:
            return
        self._last_stuck = now
        await self.store.requeue_stuck(now - STUCK, now)
        if self._last_reload is None or now - self._last_reload >= PROVIDER_RELOAD:
            first, self._last_reload = self._last_reload is None, now
            if not first:
                try:
                    await self.reload_providers()
                except Exception as exc:  # noqa: BLE001
                    self.log.warning("messaging: reloading the providers failed: %s", exc)

    def _providers_for(self, channel: str, forced: Optional[str] = None) -> list[Any]:
        """The enabled providers of a channel (the named one only, when given)."""
        return [e.provider for e in self.providers.values() if (e.record["enabled"] if e.record else True) and channel in e.provider.channels
                and (not forced or e.provider.id == forced)]

    def _chain_for(self, message: Record) -> list[_Entry]:
        # A message with attachments goes only to providers that send them
        files = bool(message.get("attachments"))
        enabled = [e for e in self.providers.values() if (e.record["enabled"] if e.record else True) and message["channel"] in e.provider.channels
                   and (not files or getattr(e.provider, "attachments", False) is True)]
        if message.get("providerForced"):
            return [e for e in enabled if e.provider.id == message["providerForced"]]
        return sorted(enabled, key=lambda e: (e.priority, e.provider.id))

    async def _move(self, message: Record, status: str, detail: Optional[str], *, token: Optional[str] = None,
                    expect_statuses: Optional[tuple[str, ...]] = None) -> bool:
        """Writes the new status (and the event).  With ``token`` (the sending lease) or ``expect_statuses`` the write is conditional:
        a lost lease or a changed status writes nothing and the result is discarded with a warning."""
        at = self.now()
        previous = dict(message)
        message["status"], message["updatedAt"] = status, at
        if status != "sending":
            message["claimToken"] = message["leaseUntil"] = None
        if status in ("failed", "sent", "delivered", "bounced", "complained", "cancelled"):
            message["nextAttemptAt"] = None
        if token is None and expect_statuses is None:
            await self.store.update_message(message, {"messageId": message["id"], "status": status, "at": at, "detail": detail})
            await self._publish(message)
            return True
        ok = await self.store.update_message(message, {"messageId": message["id"], "status": status, "at": at, "detail": detail},
                                             expect_token=token, expect_statuses=expect_statuses)
        if not ok:
            message.update(previous)
            self.log.warning("messaging: %s moved on meanwhile (lease lost or status changed): the %s result is discarded", message["id"], status)
            return False
        await self._publish(message)
        return True

    async def _deliver(self, message: Record) -> None:
        chain = self._chain_for(message)
        if not chain and message.get("providerForced"):
            # Forced to a provider this process does not know: another process may have created it, so the stored providers are
            # reloaded once before the message fails permanently
            try:
                await self.reload_providers()
            except Exception as exc:  # noqa: BLE001
                self.log.warning("messaging: reloading the providers failed: %s", exc)
            chain = self._chain_for(message)
        # The position in the failover chain follows the provider's id, so reordering the providers never moves a message in flight
        index = next((i for i, c in enumerate(chain) if c.provider.id == message["provider"]), -1) if message.get("provider") else 0
        if index < 0:  # the provider it was on is gone or disabled: from the start of the chain
            index = 0
            message["providerAttempts"] = 0
        if index >= len(chain):
            forced = f" named {message['providerForced']}" if message.get("providerForced") else ""
            files = " that supports attachments" if message.get("attachments") else ""
            message["error"] = f"no provider for the {message['channel']} channel{forced}{files}" if not chain else "every provider failed"
            await self._move(message, "failed", message["error"], token=message.get("claimToken"))
            return
        token = message.get("claimToken")
        # Suppression is checked again now (a sendAt or retried message may have waited for hours): suppressed recipients are dropped
        live = []
        for address in message["to"]:
            s = await self.store.get_suppression(message["channel"], address)
            if not s or (s["reason"] == "unsubscribe" and message["category"] != "marketing"):
                live.append(address)
        if len(live) != len(message["to"]):
            if not live:
                await self._move(message, "suppressed", "every recipient was suppressed before delivery", token=token)
                return
            message["to"] = live
        provider = chain[index].provider
        # The content of the attachments is read from the store on every attempt: a retry never depends on memory
        attachments: list[MessageAttachment] = []
        if message.get("attachments"):
            attachments = [MessageAttachment.from_record(a) for a in await self.store.get_attachments(message["id"])]
            if len(attachments) != len(message["attachments"]):
                message["error"] = "the attachments of this message are no longer stored"
                await self._move(message, "failed", message["error"], token=token)
                return
        message["provider"] = provider.id
        message["attempts"] += 1
        message["providerAttempts"] += 1
        outbound = OutboundMessage(id=message["id"], channel=message["channel"], to=list(message["to"]), subject=message.get("subject"),
                                   text=message.get("text"), html=message.get("html"), data=message.get("data"), category=message["category"],
                                   tags=list(message["tags"]), priority=message["priority"], headers=self._headers_for(message),
                                   attachments=attachments)
        try:
            try:
                result = await asyncio.wait_for(provider.send(outbound), self.send_deadline)  # every protocol step included
            except asyncio.TimeoutError as exc:
                raise ProviderError("the provider timed out", False, "timeout") from exc
            for address in result.invalid_addresses or []:
                await self._suppress(message["channel"], address, "invalid", "the provider refused the address")
            message["providerMessageId"] = result.provider_message_id
            message["error"] = None
            message["nextAttemptAt"] = None
            if provider.id in self._health_handles:
                self._health_handles[provider.id].ok()
            note = getattr(result, "note", None)
            await self._move(message, result.status, f"{provider.id} accepted it (attempt {message['providerAttempts']})" + (f"; {note}" if note else ""),
                             token=token)
        except Exception as exc:  # noqa: BLE001 - every failure of a provider is handled, never lost
            await self._on_failure(message, chain, index, exc, token)

    async def _on_failure(self, message: Record, chain: list[_Entry], index: int, err: Exception, token: Optional[str]) -> None:
        provider_id = chain[index].provider.id
        pe = err if isinstance(err, ProviderError) else ProviderError(str(err) or type(err).__name__, False, "unexpected")
        message["error"] = str(pe)[:500]
        # A temporary error (the provider unreachable, a deadline, a rate limit) fails the entry; a permanent one is about the message, not the provider
        if not pe.permanent and provider_id in self._health_handles:
            self._health_handles[provider_id].failing(str(pe))
        if pe.permanent:
            for address in pe.invalid_addresses or []:
                await self._suppress(message["channel"], address, "invalid", str(pe))
            await self._move(message, "failed", f"{provider_id}: {pe}", token=token)
            return
        now = self.now()
        if message["providerAttempts"] <= len(BACKOFF_SECONDS):  # the first try + 5 retries on one provider
            delay = min(pe.retry_after_seconds, BACKOFF_SECONDS[-1]) if pe.retry_after_seconds is not None else BACKOFF_SECONDS[message["providerAttempts"] - 1]
            message["nextAttemptAt"] = now + timedelta(seconds=delay)
            await self._move(message, "queued", f"{provider_id}: {pe}; retry {message['providerAttempts']} in {int(delay)} s", token=token)
            return
        if index + 1 < len(chain):  # this provider is out of attempts: the next one, from the start
            message["provider"] = chain[index + 1].provider.id
            message["providerAttempts"] = 0
            message["nextAttemptAt"] = now
            await self._move(message, "queued", f"{provider_id}: {pe}; failing over to the next provider", token=token)
            return
        await self._move(message, "failed", f"{provider_id}: {pe}; no provider is left", token=token)

    def _headers_for(self, message: Record) -> dict[str, str]:
        if message["channel"] != "email" or message["category"] != "marketing" or not self.public_url or len(message["to"]) != 1:
            return {}
        url = self.unsubscribe_url(message["channel"], message["to"][0])
        return {"List-Unsubscribe": f"<{url}>", "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}

    async def _publish(self, message: Record) -> None:
        bus = self.event_bus
        if bus is None:
            return
        try:
            from qodalis_server_abstractions import QdEventAudience

            await bus.publish(MESSAGING_STATUS_EVENT, {"id": message["id"], "channel": message["channel"], "status": message["status"]},
                              QdEventAudience(permission=MESSAGING_READ))
        except Exception:  # noqa: BLE001 - a live update is a courtesy
            self.log.debug("messaging: could not publish a status", exc_info=True)

    # -- messages -------------------------------------------------------------------------------------------------

    def view(self, m: Record, caller: MessagingCaller) -> Record:
        """A caller without ``messaging:manage`` sees masked addresses and no bodies."""
        full = caller.can(MESSAGING_MANAGE)
        return {
            "id": m["id"], "channel": m["channel"], "to": list(m["to"]) if full else [mask_address(a) for a in m["to"]], "userId": m.get("userId"),
            "subject": m.get("subject") if full else None, "text": m.get("text") if full else None, "html": m.get("html") if full else None,
            "template": m.get("template"), "data": m.get("data") if full else None, "language": m.get("language"), "category": m["category"],
            "tags": sorted(m["tags"]), "priority": m["priority"], "sendAt": iso(m.get("sendAt")), "idempotencyKey": m.get("idempotencyKey"),
            "provider": m.get("provider"), "providerMessageId": m.get("providerMessageId"), "status": m["status"], "attempts": m["attempts"],
            "nextAttemptAt": iso(m.get("nextAttemptAt")), "error": m.get("error") if full else None,
            # Name, type and size only, never the content
            "attachments": list(m.get("attachments") or []), "createdAt": iso(m["createdAt"]),
            "updatedAt": iso(m["updatedAt"]), "createdBy": m.get("createdBy"),
        }

    def parse_query(self, q: dict[str, Any]) -> MessageQuery:
        def one(v: Any) -> Optional[str]:
            return v if isinstance(v, str) and v else None

        status = one(q.get("status"))
        if status and status not in MESSAGE_STATUSES:
            raise MessagingError(f"status must be one of: {', '.join(MESSAGE_STATUSES)}", 400, "status")
        channel = one(q.get("channel"))
        if channel:
            self.check_channel(channel)

        def date(v: Any, name: str) -> Optional[datetime]:
            s = one(v)
            if not s:
                return None
            d = parse_time(s)
            if d is None:
                raise MessagingError(f"{name} must be a date", 400, name)
            return d

        skip, size = self.paging(q)
        to = one(q.get("to"))
        return MessageQuery(status=status, channel=channel, to=to.lower() if to else None, template=one(q.get("template")),
                            tag=one(q.get("tag")), since=date(q.get("since"), "since"), until=date(q.get("until"), "until"),
                            skip=skip, take=size)

    @staticmethod
    def paging(q: dict[str, Any]) -> tuple[int, int]:
        """``(skip, take)`` of a list request: ``page`` (>= 1, default 1) and ``size`` (1..100, default 20), else a 400 (no clamping).
        The terminal commands pass ``skip`` / ``take`` themselves."""
        def whole(v: Any, name: str, low: int, high: Optional[int], default: int) -> int:
            if v in (None, ""):
                return default
            try:
                n = int(v)
            except (TypeError, ValueError, OverflowError):
                n = low - 1
            if isinstance(v, bool) or n < low or (high is not None and n > high):
                raise MessagingError(f"{name} must be a whole number from {low}" + (f" to {high}" if high else ""), 400, name)
            return n

        if q.get("take") not in (None, ""):
            return whole(q.get("skip"), "skip", 0, None, 0), whole(q.get("take"), "take", 1, 100, 20)
        size = whole(q.get("size"), "size", 1, 100, 20)
        return (whole(q.get("page"), "page", 1, 1_000_000, 1) - 1) * size, size

    async def list_messages(self, caller: MessagingCaller, query: MessageQuery) -> Record:
        self.require(caller, MESSAGING_READ)
        items, total = await self.store.list_messages(query)
        return {"items": [self.view(m, caller) for m in items], "total": total}

    async def get_message(self, caller: MessagingCaller, message_id: str) -> Record:
        self.require(caller, MESSAGING_READ)
        return await self._detail(caller, message_id)

    async def _detail(self, caller: MessagingCaller, message_id: str) -> Record:
        m = await self.store.get_message(message_id)
        if m is None:
            raise MessagingError("message not found", 404)
        events = await self.store.list_events(message_id)
        v = self.view(m, caller)
        full = caller.can(MESSAGING_MANAGE)
        return {**v, "rendered": {"subject": v["subject"], "text": v["text"], "html": v["html"]},
                "events": [{"status": e["status"], "at": iso(e["at"]), "detail": e.get("detail") if full else None} for e in events]}

    async def retry(self, caller: MessagingCaller, message_id: str) -> Record:
        self.require(caller, MESSAGING_MANAGE)
        m = await self.store.get_message(message_id)
        if m is None:
            raise MessagingError("message not found", 404)
        if m["status"] != "failed":
            raise MessagingError("only a failed message can be retried", 409)
        m["provider"], m["providerAttempts"], m["nextAttemptAt"], m["error"] = None, 0, None, None
        if not await self._move(m, "queued", f"retried by {caller.name or 'system'}", expect_statuses=("failed",)):
            raise MessagingError("only a failed message can be retried", 409)
        await self.audit("messaging.retry", caller, f"messaging:message/{message_id}", "Message retried", {"id": message_id})
        self.wake()
        return await self._detail(caller, message_id)

    async def cancel(self, caller: MessagingCaller, message_id: str) -> Record:
        self.require(caller, MESSAGING_MANAGE)
        m = await self.store.get_message(message_id)
        if m is None:
            raise MessagingError("message not found", 404)
        if m["status"] != "queued":
            raise MessagingError("only a queued message can be cancelled", 409)
        claimed = await self.store.claim(message_id, self.now(), ignore_due=True)  # due or not: the worker cannot take it meanwhile
        if claimed is None:
            raise MessagingError("only a queued message can be cancelled", 409)
        if not await self._move(claimed, "cancelled", f"cancelled by {caller.name or 'system'}", token=claimed.get("claimToken")):
            raise MessagingError("only a queued message can be cancelled", 409)
        await self.audit("messaging.cancel", caller, f"messaging:message/{message_id}", "Message cancelled", {"id": message_id})
        return await self._detail(caller, message_id)

    async def stats(self, caller: MessagingCaller, since_raw: Any = None) -> Record:
        self.require(caller, MESSAGING_READ)
        since = self.now() - DAY
        if isinstance(since_raw, str) and since_raw:
            since = parse_time(since_raw)  # type: ignore[assignment]
            if since is None:
                raise MessagingError("since must be a date", 400, "since")
        return {"since": iso(since), **(await self.store.stats(since))}

    async def cleanup(self) -> int:
        """The daily cleanup: finished messages and capture items older than ``retention_days``; the count."""
        before = self.now() - timedelta(days=self.retention_days)
        captured = await self.store.delete_capture_older_than(before)
        return await self.store.delete_older_than(before) + captured

    # -- suppressions ---------------------------------------------------------------------------------------------

    async def _suppress(self, channel: str, address: str, reason: str, detail: Optional[str]) -> bool:
        a = address.strip().lower() if channel == "email" else address.strip()
        return await self.store.add_suppression({"channel": channel, "address": a, "reason": reason, "createdAt": self.now(), "detail": detail})

    @staticmethod
    def suppression_json(s: Record) -> Record:
        return {"channel": s["channel"], "address": s["address"], "reason": s["reason"], "createdAt": iso(s["createdAt"]), "detail": s.get("detail")}

    async def list_suppressions(self, caller: MessagingCaller, q: dict[str, Any]) -> Record:
        self.require(caller, MESSAGING_ADMIN)

        skip, size = self.paging(q)
        channel = self.check_channel(q["channel"]) if isinstance(q.get("channel"), str) and q["channel"] else None
        items, total = await self.store.list_suppressions(channel, q["q"] if isinstance(q.get("q"), str) and q["q"] else None, skip, size)
        return {"items": [self.suppression_json(s) for s in items], "total": total}

    async def add_suppression(self, caller: MessagingCaller, body: Any) -> Record:
        self.require(caller, MESSAGING_ADMIN)
        b = body if _is_obj(body) else {}
        channel = self.check_channel(b.get("channel"))
        address = self._normalize_address(channel, b.get("address"))
        reason = b.get("reason", "manual")
        if not isinstance(reason, str) or reason not in SUPPRESSION_REASONS:
            raise MessagingError(f"reason must be one of: {', '.join(SUPPRESSION_REASONS)}", 400, "reason")
        record = {"channel": channel, "address": address, "reason": reason, "createdAt": self.now(),
                  "detail": b["detail"][:500] if isinstance(b.get("detail"), str) else None}
        if not await self.store.add_suppression(record):
            raise MessagingError("the address is suppressed already", 409)
        await self.audit("messaging.suppression.add", caller, f"messaging:suppression/{channel}/{mask_address(address)}",
                         f"Suppressed {channel} {mask_address(address)} ({reason})", {"channel": channel, "reason": reason})
        return self.suppression_json(record)

    async def remove_suppression(self, caller: MessagingCaller, channel_raw: str, address_raw: str) -> None:
        self.require(caller, MESSAGING_ADMIN)
        channel = self.check_channel(channel_raw)
        address = address_raw.strip().lower() if channel == "email" else address_raw.strip()
        if not await self.store.remove_suppression(channel, address):
            raise MessagingError("suppression not found", 404)
        await self.audit("messaging.suppression.remove", caller, f"messaging:suppression/{channel}/{mask_address(address)}",
                         f"Suppression removed: {channel} {mask_address(address)}", {"channel": channel})

    # -- unsubscribe ----------------------------------------------------------------------------------------------

    def _sign(self, payload: str) -> str:
        return hmac.new(self._sign_secret.encode(), payload.encode(), hashlib.sha256).hexdigest()

    def unsubscribe_url(self, channel: str, address: str) -> str:
        """A signed link that unsubscribes the address from marketing messages (``/api/qd/messaging/unsubscribe?t=``)."""
        payload = base64.urlsafe_b64encode(f"{channel}\n{address}".encode()).decode().rstrip("=")
        return f"{self.public_url or ''}/api/qd/messaging/unsubscribe?t={payload}.{self._sign(payload)}"

    def verify_unsubscribe(self, token: str) -> tuple[str, str]:
        """The channel and address of a valid link; ``MessagingError`` 400 for any other text (never anything else)."""
        invalid = MessagingError("the unsubscribe link is not valid", 400)
        parts = str(token).split(".")
        if len(parts) != 2 or not parts[0] or not parts[1]:
            raise invalid
        payload, mac = parts
        if not hmac.compare_digest(mac.encode("utf-8", "replace"), self._sign(payload).encode()):
            raise invalid
        try:
            text = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)).decode()
            channel, address = text.split("\n", 1)
        except Exception:  # noqa: BLE001
            raise invalid from None
        if not address or channel not in CHANNELS:
            raise invalid
        return channel, address

    async def unsubscribe(self, token: str) -> tuple[str, str]:
        channel, address = self.verify_unsubscribe(token)
        await self._suppress(channel, address, "unsubscribe", "unsubscribed through the link")
        await self.audit("messaging.suppression.add", SYSTEM_CALLER, f"messaging:suppression/{channel}/{mask_address(address)}",
                         f"Unsubscribed {channel} {mask_address(address)}", {"channel": channel, "reason": "unsubscribe"})
        return channel, address

    # -- providers (the API) --------------------------------------------------------------------------------------

    def _provider_json(self, provider_id: str) -> Record:
        entry = self.providers.get(provider_id)
        record = entry.record if entry else None
        type_name = (record["type"] if record else (entry.provider.type if entry else "")) or ""
        secrets_ = self._secret_keys(type_name)
        settings = {k: (mask_secret(v) if k in secrets_ else v) for k, v in (self._open(record["type"], record["settings"], strict=False) if record else {}).items()}
        out: Record = {"id": provider_id, "type": entry.provider.type if entry else (record or {}).get("type"),
                       "channels": list(entry.provider.channels) if entry else (record or {}).get("channels"), "settings": settings,
                       "priority": entry.priority if entry else (record or {}).get("priority", 100),
                       "enabled": record["enabled"] if record else True, "readOnly": entry.read_only if entry else False,
                       "attachments": getattr(entry.provider if entry else None, "attachments", False) is True}
        if getattr(entry.provider if entry else None, "certificate_verified", True) is False:
            out["certificateVerified"] = False  # present only when a provider says it does not verify its server's certificate
        if provider_id in self.provider_errors:
            out["error"] = self.provider_errors[provider_id]
        return out

    async def list_providers(self, caller: MessagingCaller, q: Optional[dict[str, Any]] = None) -> Record:
        self.require(caller, MESSAGING_ADMIN)
        skip, take = self.paging(q or {})
        stored = {p["id"]: p for p in await self.store.list_providers()}
        items = []
        for pid in dict.fromkeys([*self.providers.keys(), *stored.keys()]):
            j = self._provider_json(pid)
            if j["type"] is None and pid in stored:
                j.update(type=stored[pid]["type"], channels=stored[pid]["channels"], priority=stored[pid]["priority"], enabled=stored[pid]["enabled"])
            items.append(j)
        items.sort(key=lambda p: (p["priority"], p["id"]))
        return {"items": items[skip:skip + take], "total": len(items)}

    async def _save_provider(self, caller: MessagingCaller, provider_id: str, body: Any, creating: bool) -> Record:
        self.require(caller, MESSAGING_ADMIN)
        if not _PROVIDER_ID.match(provider_id):
            raise MessagingError("the provider id may contain letters, digits and . _ - (up to 64)", 400, "id")
        existing = self.providers.get(provider_id)
        if existing is not None and existing.read_only:
            raise MessagingError("this provider is registered in code and cannot be changed here", 409)
        stored = next((p for p in await self.store.list_providers() if p["id"] == provider_id), None)
        if creating and (existing or stored):
            raise MessagingError("a provider with this id exists", 409, "id")
        if not creating and not stored:
            raise MessagingError("provider not found", 404)
        b = body if _is_obj(body) else {}
        type_name = str(b.get("type") or (stored["type"] if stored else ""))
        t = self.provider_types.get(type_name)
        if t is None:
            raise MessagingError(f"unknown provider type: {type_name or '(missing)'}. Known: {', '.join(self.provider_types)}", 400, "type")
        incoming = b["settings"] if _is_obj(b.get("settings")) else {}
        secrets_ = self._secret_keys(t.type)
        for key_, value_ in incoming.items():  # a sealed value is ours to write, never the caller's
            if isinstance(value_, str) and value_.startswith("enc1:"):
                raise MessagingError("values starting with enc1: are not accepted", 400, key_)
        previous = self._open(stored["type"], stored["settings"], strict=False) if stored else {}
        merged: dict[str, Any] = dict(previous) if stored and stored["type"] == t.type else {}
        # Pointing a stored provider at another endpoint would hand its secrets to whoever runs it: the secrets must be sent again
        if stored and stored["type"] == t.type:
            moved = any(d.key in ENDPOINT_SETTINGS and d.key in incoming and str(incoming[d.key] if incoming[d.key] is not None else "")
                        != str(previous.get(d.key) if previous.get(d.key) is not None else (d.default if d.default is not None else ""))
                        for d in t.settings)
            if moved:
                for key in secrets_:
                    if not previous.get(key):
                        continue
                    v = incoming.get(key)
                    if not isinstance(v, str) or v == "" or v.startswith(SECRET_MASK_PREFIX):
                        raise MessagingError("secrets required: a changed endpoint needs its secrets sent again", 400, key)
                    merged.pop(key, None)
        for d in t.settings:
            if d.key not in incoming:
                continue
            v = incoming[d.key]
            if d.key in secrets_ and (v in (None, "") or (isinstance(v, str) and v.startswith(SECRET_MASK_PREFIX))):  # the mask means "unchanged"
                continue
            merged[d.key] = v
        for d in t.settings:
            if d.default is not None and merged.get(d.key) is None:
                merged[d.key] = d.default
        for d in t.settings:
            if d.required and merged.get(d.key) in (None, ""):
                raise MessagingError(f"{d.key} is required", 400, d.key)
        channels = [self.check_channel(c) for c in b["channels"]] if isinstance(b.get("channels"), list) else (stored["channels"] if stored else list(t.channels))
        if not channels:
            raise MessagingError("channels: at least one", 400, "channels")
        for c in channels:
            if c not in t.channels:
                raise MessagingError(f"the {t.type} provider does not support the {c} channel", 400, "channels")
        try:
            priority = int(b["priority"]) if b.get("priority") is not None and not isinstance(b["priority"], bool) else (stored["priority"] if stored else 100)
        except (TypeError, ValueError):
            priority = stored["priority"] if stored else 100
        enabled = (stored["enabled"] if stored else True) if b.get("enabled") is None else b["enabled"] is True
        record = {"id": provider_id, "type": t.type, "channels": channels, "settings": self._seal(t.type, merged), "priority": priority, "enabled": enabled}
        with self._provider_write():
            try:  # it must start with these settings
                provider = t.create(provider_id, merged, self._stored_deps)
                self.providers[provider_id] = _Entry(_WithChannels(provider, channels), priority, False, record)
            except ProviderSettingsError as exc:
                raise MessagingError(str(exc), 400, exc.field) from exc  # never the provider's own words: a file it read, a library's message
            except Exception as exc:  # noqa: BLE001
                raise MessagingError("invalid settings", 400, "settings") from exc
            await self.store.save_provider(record)
            self.provider_errors.pop(provider_id, None)
        self._sync_health()
        self._providers_changed(provider_id)
        await self.audit("messaging.provider.create" if creating else "messaging.provider.update", caller, f"messaging:provider/{provider_id}",
                         f"Provider {'created' if creating else 'updated'}: {provider_id} ({t.type})",
                         {"id": provider_id, "type": t.type, "channels": channels, "enabled": enabled})
        return self._provider_json(provider_id)

    def _providers_changed(self, provider_id: str) -> None:
        """Tells every copy to read the providers again at once (contract 35.7); the one-minute reload is the safety net when this fails.  Not awaited: a slow
        transport never delays the save."""
        bus = self.event_bus
        if bus is None:
            return
        try:
            task = asyncio.get_running_loop().create_task(self._announce_providers(bus, provider_id))
        except RuntimeError:
            return
        self._announcing.add(task)
        task.add_done_callback(self._announcing.discard)

    @staticmethod
    async def _announce_providers(bus: Any, provider_id: str) -> None:
        try:
            await bus.publish("messaging:providers-changed", {"id": provider_id})
        except Exception:  # noqa: BLE001
            pass

    async def create_provider(self, caller: MessagingCaller, body: Any) -> Record:
        return await self._save_provider(caller, str(body.get("id") or "") if _is_obj(body) else "", body, True)

    async def update_provider(self, caller: MessagingCaller, provider_id: str, body: Any) -> Record:
        return await self._save_provider(caller, provider_id, body, False)

    async def delete_provider(self, caller: MessagingCaller, provider_id: str) -> None:
        self.require(caller, MESSAGING_ADMIN)
        entry = self.providers.get(provider_id)
        if entry is not None and entry.read_only:
            raise MessagingError("this provider is registered in code and cannot be deleted here", 409)
        with self._provider_write():
            if not await self.store.delete_provider(provider_id):
                raise MessagingError("provider not found", 404)
            self.providers.pop(provider_id, None)
            self.provider_errors.pop(provider_id, None)
        self._sync_health()
        self._providers_changed(provider_id)
        await self.audit("messaging.provider.delete", caller, f"messaging:provider/{provider_id}", f"Provider deleted: {provider_id}", {"id": provider_id})

    async def test_provider(self, caller: MessagingCaller, provider_id: str) -> Record:
        self.require(caller, MESSAGING_ADMIN)
        entry = self.providers.get(provider_id)
        if entry is None:
            raise MessagingError("provider not found", 404)
        test = getattr(entry.provider, "test", None)
        try:
            if test is not None:
                await asyncio.wait_for(test(), self.provider_timeout + 5)
            return {"ok": True}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": (str(exc) or type(exc).__name__)[:500]}

    # -- webhooks -------------------------------------------------------------------------------------------------

    async def handle_webhook(self, provider_id: str, request: ProviderWebhookRequest) -> int:
        """A provider's webhook: verified by the provider, then statuses and suppressions follow.  401 for a bad signature, 404 for
        an unknown provider; the number of statuses applied."""
        entry = self.providers.get(provider_id)
        parse = getattr(entry.provider, "parse_webhook", None) if entry else None
        if entry is None or parse is None:
            raise MessagingError("unknown provider", 404)
        try:
            events = parse(request)
        except MessagingError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise MessagingError(str(exc) or "bad webhook", 400) from exc
        allowed = {"delivered": ("sent",), "bounced": ("sent", "delivered"), "complained": ("sent", "delivered"), "failed": ("sent", "sending")}
        applied = 0
        for event in events:
            message = await self.store.find_by_provider_message_id(provider_id, event.provider_message_id)
            if message is None:
                continue  # not ours (or deleted): ignored
            detail = event.detail
            if event.status == "event":
                await self.store.update_message(message, {"messageId": message["id"], "status": message["status"], "at": self.now(),
                                                          "detail": f"{provider_id}: {detail or 'event'}"})
                continue
            if message["status"] not in allowed.get(event.status, ()):  # late events never move a message backwards
                continue
            if event.status in ("bounced", "complained"):
                # One address of several: the message was delivered to the others, so only the event is recorded
                single = len(message["to"]) == 1 and bool(event.address) and event.address.lower() == message["to"][0].lower()
                if not single:
                    who = mask_address(event.address) if event.address else "a recipient"
                    await self.store.update_message(message, {"messageId": message["id"], "status": message["status"], "at": self.now(),
                                                              "detail": f"{provider_id}: {event.status} for {who} (one of {len(message['to'])})"})
                    continue
            if not await self._move(message, event.status, f"{provider_id}: {detail or event.status}", expect_statuses=allowed[event.status]):
                continue  # the message moved on meanwhile
            applied += 1
            if event.status == "complained" or (event.status == "bounced" and event.hard):
                await self._suppress(message["channel"], message["to"][0], "complaint" if event.status == "complained" else "bounce", detail)
        return applied

    # -- capture --------------------------------------------------------------------------------------------------

    async def _capture(self, m: OutboundMessage) -> None:
        info = [{"name": a.name, "contentType": a.content_type, "size": a.size} for a in m.attachments]
        await self.store.add_capture({"id": new_id(), "messageId": m.id, "channel": m.channel, "to": list(m.to), "subject": m.subject, "text": m.text,
                                      "html": m.html, "data": m.data, "attachments": info, "createdAt": self.now()},
                                     [a.to_record() for a in m.attachments])

    async def get_capture_attachment(self, caller: MessagingCaller, capture_id: str, index: int) -> Record:
        """One attachment of a capture item (``messaging:manage``, like the bodies): ``{name, contentType, content (bytes)}``."""
        self.require(caller, MESSAGING_MANAGE)
        item = await self.store.get_capture(capture_id)
        found = (await self.store.get_attachments(capture_id)) if item is not None and index >= 0 else []
        if item is None or not 0 <= index < len(found):
            raise MessagingError("not found", 404)
        a = found[index]
        return {"name": a["name"], "contentType": a["contentType"], "content": base64.b64decode(a["content"])}

    async def list_capture(self, caller: MessagingCaller, q: Optional[dict[str, Any]] = None) -> Record:
        self.require(caller, MESSAGING_READ)
        skip, take = self.paging(q or {})
        captured, total = await self.store.list_capture_page(skip, take)
        full = caller.can(MESSAGING_MANAGE)
        return {"items": [{"id": c["id"], "channel": c["channel"], "to": list(c["to"]) if full else [mask_address(a) for a in c["to"]],
                           "subject": c.get("subject") if full else None, "text": c.get("text") if full else None,
                           "html": c.get("html") if full else None, "data": c.get("data") if full else None,
                           "attachments": list(c.get("attachments") or []), "createdAt": iso(c["createdAt"])}
                          for c in captured], "total": total}

    async def clear_capture(self, caller: MessagingCaller) -> None:
        self.require(caller, MESSAGING_MANAGE)
        await self.store.clear_capture()
        await self.audit("messaging.capture.clear", caller, "messaging:capture", "Capture inbox cleared")
