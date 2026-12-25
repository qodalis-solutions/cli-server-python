from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from fastapi import WebSocket

from qodalis_cli_server_abstractions.events import (
    CliEvent,
    CliEventAudience,
    CliEventPrincipal,
    ICliEventBus,
    audience_allows,
    limit_wire_data,
)
from qodalis_cli_server_abstractions.permission_aliases import equivalent_cli_permissions

from .event_socket_protocol import MAX_PATTERNS, MAX_SUBSCRIPTIONS, EventSocketProtocol
from .session_bound_sockets import SessionBoundSockets

logger = logging.getLogger(__name__)

#: Rewrites an event's message for one socket (its principal, ``None`` on a server without sign-in), e.g. the
#: caller's own unread count of ``notification:changed``.  Returning ``None`` skips that socket.
CliEventPersonalizer = Callable[[dict[str, Any], Any], "dict[str, Any] | None"]

#: Limits of the events sockets (contract 3A.4): per user, in all, queued events and queued bytes per socket.
DEFAULT_SOCKET_LIMITS = {"perUser": 20, "total": 1000, "queueEvents": 1000, "queueBytes": 4 * 1024 * 1024}
MAX_INBOUND_FRAME_BYTES = 8 * 1024
MAX_INBOUND_FRAMES = 20
INBOUND_WINDOW_S = 10.0
SLOW_SOCKET_S = 30.0
PRINCIPAL_REFRESH_S = 30.0
#: How long a socket of a session that cannot be resolved waits for the session binding's ``session-kicked`` before it is closed anyway.
SESSION_NOTICE_GRACE_S = 0.4
CLOSE_LOGIN_REQUIRED = 4401
CLOSE_TOO_MANY_MESSAGES = 4408
CLOSE_TOO_SLOW = 4409
CLOSE_TOO_BIG = 1009
#: Events delivered only to sockets authenticated as the event's user.
USER_SCOPED_EVENTS = {"session-kicked"}


@dataclass(eq=False)
class _Client:
    id: str
    websocket: WebSocket
    connected_at: str
    remote_address: str
    #: Identity from a WS ticket, when one was presented (its permissions are re-resolved while the socket is open).
    identity: Any
    #: Protocol v2 (``/ws/v2/qcli/events``): nothing arrives before a subscribe.  v1 has the implicit subscription ``*``.
    v2: bool
    protocol: EventSocketProtocol = field(default_factory=EventSocketProtocol)
    outbox: "asyncio.Queue" = field(default_factory=asyncio.Queue)
    sender: Optional["asyncio.Task"] = None
    #: Frames queued (and the one being written) and their bytes.
    inflight: int = 0
    inflight_bytes: int = 0
    #: Events dropped since the queue last drained; when the drop began (a socket that stays full for 30 s is closed).
    dropped: int = 0
    lag_since: Optional[float] = None
    dropped_total: int = 0
    sent: int = 0
    #: Times of the inbound frames of the last 10 s.
    frames: list = field(default_factory=list)
    #: The revalidations of this socket run one at a time and the newest wins.
    revalidate_wanted: int = 0
    revalidate_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    forwarded_for: str = ""
    closing: bool = False

    @property
    def user_id(self) -> Optional[str]:
        user = getattr(self.identity, "user", None)
        return getattr(user, "id", None) if user is not None else None


async def refuse_upgrade(websocket: WebSocket, status: int, code: int = 1008) -> None:
    """Refuses a socket before the handshake: the client sees ``status`` when the server supports denial responses, else HTTP 403."""
    try:
        from starlette.responses import Response

        await websocket.send_denial_response(Response(status_code=status))
    except Exception:  # noqa: BLE001 - a server without the denial extension
        try:
            await websocket.close(code=code)
        except Exception:  # noqa: BLE001
            pass


class CliEventSocketManager(SessionBoundSockets):
    """Manages WebSocket connections for broadcasting server events to clients.

    Subscribed to the server's event bus (:meth:`attach`), it sends each event to the sockets its **declaration** allows (the bus puts the
    audience on the event): a socket's principal (the users plugin's auth context) must hold the permission or be the user.  Sockets without
    a principal receive every declared event while the server does not require authentication.

    Publishing never waits on a client: each socket has its own queue (at most ``queueEvents`` frames or ``queueBytes`` bytes) and sender task,
    so its events keep their order and a slow socket delays nobody else; beyond the queue events for it are dropped and counted (a v2 socket is
    told with ``lagged`` when it drains) and a socket that stays full for 30 seconds is closed with 4409.

    Authenticated sockets are bound to their session: once it ends (logout, revoke, user disabled/deleted, expiry) the socket is closed with
    4401 ``session ended`` (see :class:`SessionBoundSockets`); what a socket may receive is checked against its principal's permissions **now**:
    resolved again when the auth provider says a principal changed and at least every 30 seconds."""

    def __init__(self, sockets: Optional[dict] = None, instance_id: Optional[str] = None) -> None:
        super().__init__()
        self._clients: set = set()
        self._by_socket: dict = {}
        self._limits = {**DEFAULT_SOCKET_LIMITS, **(sockets or {})}
        self.instance_id = instance_id or str(uuid.uuid4())
        self._authentication_required: Callable[[], bool] | None = None
        self._login_required: Callable[[], bool] | None = None
        self._personalizers: dict[str, CliEventPersonalizer] = {}
        self._personalizer_owners: dict[str, str] = {}
        self._next_client_id = 1
        #: Sockets that passed the limit check and are being accepted (slot -> user id).
        self._reserved: dict = {}
        self._bus: Optional[ICliEventBus] = None
        #: The event numbers (``set_stats``): frames sent and dropped are counted there.
        self._stats: Any = None
        self._schema_of: Callable[[str], Optional[dict]] = lambda type: None
        self._revalidate: Optional[Callable[[Any], Any]] = None
        self._has_server_access: Optional[Callable[[Any], bool]] = None
        self._tasks: set = set()
        self._timers: list = []
        self._warned_drops: set = set()
        self._trust_proxy: bool | int = False

    # ------------------------------------------------------------------ configuration

    def set_authentication_required(self, check: Callable[[], bool] | None) -> None:
        """``check()`` tells whether the server has an auth provider (an auth plugin installs it when mounted); called on every event."""
        self._authentication_required = check

    def set_login_required(self, check: Callable[[], bool] | None) -> None:
        """``check()`` tells whether a socket needs a signed-in principal to open (a protected server); an unprotected server with a users plugin opens it anonymously."""
        self._login_required = check

    def _requires_login(self) -> bool:
        check = self._login_required
        return bool(check()) if check is not None else False

    def _requires_authentication(self) -> bool:
        check = self._authentication_required
        if check is None:
            return False
        try:
            return bool(check())
        except Exception:
            logger.debug("Authentication check failed", exc_info=True)
            return True

    def set_stats(self, stats: Any) -> None:
        """The event numbers, when the server keeps them (frames sent and dropped, contract 27.1): any object with ``sockets_sent`` and ``sockets_dropped``."""
        self._stats = stats

    def set_event_bus(self, bus: Optional[ICliEventBus]) -> None:
        """The bus the raw ``broadcast_message`` path publishes through."""
        self._bus = bus

    def set_schema_lookup(self, lookup: Callable[[str], Optional[dict]]) -> None:
        """The schema of an event type's data (the catalog's): only the properties it names leave the server."""
        self._schema_of = lookup

    def set_revalidate(self, revalidate: Optional[Callable[[Any], Any]], has_server_access: Optional[Callable[[Any], bool]] = None) -> None:
        """``revalidate(identity)`` resolves a socket's principal again (a fresh identity, or ``None`` when it cannot be resolved any more: user
        disabled or deleted, token revoked, session ended).  An auth plugin installs it."""
        self._revalidate = revalidate
        self._has_server_access = has_server_access

    def set_trust_proxy(self, trust_proxy: bool | int) -> None:
        self._trust_proxy = trust_proxy

    def attach(self, bus: ICliEventBus) -> Callable[[], None]:
        """Deliver every event of ``bus`` to the connected sockets of its audience; returns the unsubscribe function."""
        self._bus = bus
        # The fan-out to the sockets is not a handler: the ``socket`` entries of ``GET /events/subscribers`` are it
        return (getattr(bus, "subscribe_unlisted", None) or bus.subscribe)("*", self.deliver_event)

    def set_personalizer(self, type: str, personalizer: CliEventPersonalizer | None, owner: str = "server") -> None:  # noqa: A002
        """Personalizes every message of ``type`` per socket (one per type; the server's ``notification:changed``).  The first owner of a type keeps
        it: a personalizer another owner sets for the same type is refused with a warning."""
        if personalizer is not None:
            current = self._personalizer_owners.get(type)
            if type in self._personalizers and current != owner:
                logger.warning("Event %s already has a personalizer from %s; the one from %s is ignored", type, current or "server", owner)
                return
            self._personalizers[type] = personalizer
            self._personalizer_owners[type] = owner
        elif type not in self._personalizer_owners or self._personalizer_owners.get(type) == owner:
            self._personalizers.pop(type, None)
            self._personalizer_owners.pop(type, None)

    def _spawn(self, coroutine: Any) -> "asyncio.Task":
        task = asyncio.get_running_loop().create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # ------------------------------------------------------------------ delivery

    def _principal(self, identity: Any) -> Optional[CliEventPrincipal]:
        if identity is None:
            return None
        user = getattr(identity, "user", None)
        can = getattr(identity, "can", None)

        def holds(permission: str) -> bool:
            if not callable(can):
                return False
            try:
                return any(can(p) for p in equivalent_cli_permissions(permission))
            except Exception:  # noqa: BLE001
                logger.debug("Permission check failed", exc_info=True)
                return False

        return CliEventPrincipal(can=holds, user_id=getattr(user, "id", None))

    def _allows(self, identity: Any, audience: CliEventAudience, sign_in_required: bool) -> bool:
        return audience_allows(audience, self._principal(identity), sign_in_required)

    async def deliver_event(self, event: CliEvent) -> None:
        """Sends a bus event to the sockets its audience allows (the subscriber of ``*`` that ``create_cli_server`` installs)."""
        # Nothing leaves for an internal event (an undeclared type, or one declared internal)
        if event.audience.internal:
            return
        if event.type in USER_SCOPED_EVENTS:
            self._deliver_kicked(event)
            return
        wire = limit_wire_data(self._schema_of(event.type), event.data)
        # In development the fields the schema does not name are reported once per type (in production they are dropped silently)
        if os.environ.get("QCLI_ENV", "").lower() != "production" and event.type not in self._warned_drops and "truncated" not in wire:
            dropped = [k for k in event.data if k not in wire]
            if dropped:
                self._warned_drops.add(event.type)
                logger.warning("%s: the fields %s are not in its schema and do not leave the server", event.type, ", ".join(dropped))
        message = {**wire, "type": event.type, "timestamp": event.timestamp}
        self._send(message, event)

    def _send(self, message: dict, event: CliEvent) -> None:
        personalize = self._personalizers.get(event.type)
        sign_in_required = self._requires_authentication()
        shared = None if personalize is not None else json.dumps(message, default=str)
        for client in list(self._clients):
            # A socket whose session ended only waits for its session-kicked
            if client.closing:
                continue
            subs: list = []
            if client.v2:
                subs = client.protocol.matching(event.type)
                if not subs:
                    continue
            if not self._allows(client.identity, event.audience, sign_in_required):
                continue
            own = message
            data = shared
            if personalize is not None:
                try:
                    result = personalize(dict(message), client.identity if sign_in_required else None)
                except Exception:  # noqa: BLE001 - fails closed: a personalizer that throws never lets the raw message reach this socket
                    logger.warning("Event personalizer of %s failed; the event is not sent to this socket", event.type, exc_info=True)
                    continue
                if result is None:
                    continue
                own = result
                data = json.dumps(result, default=str)
            if client.v2:
                rest = {k: v for k, v in own.items() if k not in ("type", "timestamp")}
                frame: dict[str, Any] = {"op": "event", "subs": subs, "event": {"id": event.id, "type": event.type, "time": event.timestamp, "source": event.source}}
                if event.correlation_id:
                    frame["event"]["correlationId"] = event.correlation_id
                if event.causation_id:
                    frame["event"]["causationId"] = event.causation_id
                frame["event"]["data"] = rest
                data = json.dumps(frame, default=str)
            self._write(client, data)  # type: ignore[arg-type]

    def _write(self, client: _Client, frame: str, control: bool = False) -> bool:
        """Queues a frame; beyond the queue limits the frame is dropped and counted instead (control frames always go)."""
        if client.closing:
            return False
        size = len(frame.encode("utf-8"))
        if not control and (client.inflight >= self._limits["queueEvents"] or client.inflight_bytes + size > self._limits["queueBytes"]):
            client.dropped += 1
            client.dropped_total += 1
            if self._stats is not None:
                self._stats.sockets_dropped += 1
            if client.lag_since is None:
                client.lag_since = time.monotonic()
            return False
        client.inflight += 1
        client.inflight_bytes += size
        if self._stats is not None and not control:
            self._stats.sockets_sent += 1
        client.outbox.put_nowait((frame, size))
        return True

    async def _send_loop(self, client: _Client) -> None:
        while True:
            frame, size = await client.outbox.get()
            try:
                await client.websocket.send_text(frame)
                client.sent += 1
            except Exception:  # noqa: BLE001
                logger.debug("Event send failed")
                client.closing = True
                return
            finally:
                client.inflight -= 1
                client.inflight_bytes -= size
            if client.inflight == 0 and client.dropped > 0:
                # Drained: a v2 socket is told how many events it missed
                dropped, client.dropped, client.lag_since = client.dropped, 0, None
                if client.v2:
                    self._write(client, json.dumps({"op": "lagged", "dropped": dropped}), True)

    def _deliver_kicked(self, event: CliEvent) -> None:
        """``session-kicked``: only the sockets of the affected user learn of it; the one of the ended session is closed."""
        payload = event.data.get("data") if isinstance(event.data.get("data"), dict) else {}
        user_id = event.audience.user_id or (payload.get("userId") if isinstance(payload.get("userId"), str) else None)
        self._notify_user(user_id, {**event.data, "type": event.type}, payload, event)

    def _notify_user(self, user_id: Optional[str], message: dict, payload: dict, event: Optional[CliEvent] = None) -> None:
        if not user_id:
            return
        flat = json.dumps(message, default=str)
        for client in list(self._clients):
            if client.closing or client.user_id != user_id:
                continue
            # v2 carries it as an event frame under any subscription; v1 as the flat message
            if client.v2:
                frame = {"op": "event", "subs": list(client.protocol.subs.keys()), "event": {
                    "id": event.id if event else str(uuid.uuid4()), "type": message.get("type"),
                    "time": event.timestamp if event else datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                    "source": event.source if event else "core", "data": payload}}
                self._write(client, json.dumps(frame, default=str), True)
            else:
                self._write(client, flat, True)

    # ------------------------------------------------------------------ connections

    def _has_room(self, identity: Any) -> bool:
        """Whether one more socket fits.  The sockets that passed this check and are not added yet count too (``_reserved``): upgrades that arrive together
        cannot all pass."""
        if len(self._clients) + len(self._reserved) >= self._limits["total"]:
            return False
        user_id = self._user_id_of(identity)
        if user_id is None:
            return True
        return sum(1 for c in self._clients if c.user_id == user_id) + sum(1 for u in self._reserved if u == user_id) < self._limits["perUser"]

    @staticmethod
    def _user_id_of(identity: Any) -> Optional[str]:
        user = getattr(identity, "user", None) if identity is not None else None
        return getattr(user, "id", None) if user is not None else None

    async def handle_connection(self, websocket: WebSocket, identity: Any = None, v2: bool = False) -> None:
        """Accept a WebSocket connection and keep it alive until the client disconnects.

        ``identity`` is the authenticated caller (an auth context exposing ``user.id`` and optionally ``session.id``) when the socket came with
        a ticket.  A server with an auth provider refuses a socket without one (401); beyond the limits the answer is 429.
        """
        if websocket.client_state.name == "CONNECTING":
            if self._requires_login() and identity is None:
                await refuse_upgrade(websocket, 401, CLOSE_LOGIN_REQUIRED)
                return
            if not self._has_room(identity):
                await refuse_upgrade(websocket, 429)
                return
            slot = object()
            self._reserved[slot] = self._user_id_of(identity)
            try:
                await websocket.accept()
            finally:
                self._reserved.pop(slot, None)
        self._start_timers()
        client_id = f"evt-{self._next_client_id}"
        self._next_client_id += 1
        remote = (websocket.client.host if websocket.client else None) or "unknown"
        forwarded = ""
        if self._trust_proxy:
            raw = websocket.headers.get("x-forwarded-for", "")
            forwarded = raw.split(",")[0].strip()
        client = _Client(
            id=client_id, websocket=websocket, connected_at=datetime.now(timezone.utc).isoformat(), remote_address=remote, identity=identity,
            v2=v2, forwarded_for=forwarded,
        )
        self._clients.add(client)
        self._by_socket[websocket] = client
        self.bind(websocket, identity)
        logger.info("Event client connected (id=%s, v%d)", client_id, 2 if v2 else 1)
        client.sender = asyncio.ensure_future(self._send_loop(client))
        # v1 keeps its greeting and its implicit subscription to everything; v2 says hello and waits for a subscribe
        if v2:
            hello = {"op": "hello", "v": 2, "instanceId": self.instance_id, "limits": {"subscriptions": MAX_SUBSCRIPTIONS, "patterns": MAX_PATTERNS}}
            self._write(client, json.dumps(hello), True)
        else:
            self._write(client, json.dumps({"type": "connected"}), True)
        try:
            while True:
                try:
                    text = await websocket.receive_text()
                except Exception:
                    break
                if not await self._on_frame(client, text):
                    break
        finally:
            self.unbind(websocket)
            self._forget(client)
            logger.info("Event client disconnected (id=%s)", client_id)

    def _forget(self, client: _Client) -> None:
        client.closing = True
        if client.sender is not None:
            client.sender.cancel()
        self._clients.discard(client)
        self._by_socket.pop(client.websocket, None)

    async def _on_frame(self, client: _Client, text: str) -> bool:
        """An inbound frame: at most 8 KB (else close 1009) and 20 in 10 seconds (else close 4408); v2 frames are the protocol, v1 sends nothing meaningful."""
        if len(text.encode("utf-8")) > MAX_INBOUND_FRAME_BYTES:
            await self._close(client, CLOSE_TOO_BIG, "message too big")
            return False
        now = time.monotonic()
        client.frames = [t for t in client.frames if now - t < INBOUND_WINDOW_S]
        client.frames.append(now)
        if len(client.frames) > MAX_INBOUND_FRAMES:
            await self._close(client, CLOSE_TOO_MANY_MESSAGES, "too many messages")
            return False
        if not client.v2:
            return True
        for reply in client.protocol.handle(text):
            self._write(client, json.dumps(reply), True)
        return True

    async def _close(self, client: _Client, code: int, reason: str) -> None:
        self._forget(client)
        self.unbind(client.websocket)
        try:
            await client.websocket.close(code=code, reason=reason)
        except Exception:  # noqa: BLE001
            logger.debug("close failed", exc_info=True)

    def _on_session_ended(self, websocket: WebSocket) -> None:
        client = self._by_socket.get(websocket)
        if client is not None:
            self._forget(client)

    # ------------------------------------------------------------------ housekeeping and live permissions

    def _start_timers(self) -> None:
        if self._timers:
            return
        self._timers = [self._spawn(self._slow_loop()), self._spawn(self._refresh_loop())]

    async def _slow_loop(self) -> None:
        while True:
            await asyncio.sleep(5)
            now = time.monotonic()
            for client in list(self._clients):
                if client.lag_since is not None and now - client.lag_since > SLOW_SOCKET_S:
                    # Each close on its own task: a client that is slow to close does not hold the others
                    self._spawn(self._close(client, CLOSE_TOO_SLOW, "too slow"))

    async def _refresh_loop(self) -> None:
        while True:
            await asyncio.sleep(PRINCIPAL_REFRESH_S)
            try:
                await self.principal_changed()
            except Exception:  # noqa: BLE001
                logger.debug("principal refresh failed", exc_info=True)

    def request_recheck(self) -> None:
        """The auth provider says a user, group, token or session changed: re-check the session of every bound socket and resolve every
        principal again (thread-safe, non-blocking)."""
        super().request_recheck()
        loops = {loop for _, (_, loop) in list(self._bound.items())}
        for loop in loops:
            try:
                loop.call_soon_threadsafe(lambda: self._spawn(self.principal_changed()))
            except RuntimeError:
                pass

    async def principal_changed(self, user_id: Optional[str] = None) -> None:
        """A principal changed: the sockets of ``user_id`` (all when absent) resolve their permissions again, so what they receive follows the
        change.  Also runs every 30 seconds."""
        if self._revalidate is None:
            return
        wanted = [c for c in list(self._clients) if c.identity is not None and not c.closing and (user_id is None or c.user_id == user_id)]
        if wanted:
            await asyncio.gather(*(self._revalidate_client(c) for c in wanted), return_exceptions=True)

    async def _revalidate_client(self, client: _Client) -> None:
        """Resolves one socket's principal again.  The runs of one socket go one at a time and a run that finds a newer request queued does not write
        its answer (the newest wins, so an older read never puts back permissions from before a change).  A principal that cannot be resolved any
        more (user disabled or deleted, token revoked, session ended) closes the socket at once with 4401 (contract 21.1)."""
        client.revalidate_wanted += 1
        wanted = client.revalidate_wanted
        async with client.revalidate_lock:
            if client.closing or client.identity is None or self._revalidate is None:
                return
            try:
                fresh = self._revalidate(client.identity)
                if hasattr(fresh, "__await__"):
                    fresh = await fresh
            except Exception:  # noqa: BLE001 - an unreadable session is the session binding's to close
                return
            if client.revalidate_wanted != wanted or client.closing:
                return
            if not fresh:
                # A session socket is told ``session-kicked`` first by the session binding, which then closes it; this close is the net under it (a
                # change made on another copy, a disabled user): it waits a moment for that notice.  Token and adapter sockets have no such notice
                if getattr(client.identity, "session", None) is not None:
                    await asyncio.sleep(SESSION_NOTICE_GRACE_S)
                if not client.closing:
                    await self._close(client, CLOSE_LOGIN_REQUIRED, "session ended")
                return
            client.identity = fresh
            if self._has_server_access is not None and not self._has_server_access(fresh):
                await self._close(client, CLOSE_LOGIN_REQUIRED, "permission removed")

    # ------------------------------------------------------------------ raw paths and info

    async def broadcast_message(self, message: Any, source: Optional[str] = None) -> None:
        """Sends a raw message through the event bus (``type`` from the message, the rest as data), so the catalog decides who receives it: an
        undeclared type is internal and reaches nobody.  Kept for hosts that still pass this function to a plugin; publish on the bus instead.

        .. deprecated:: publish on the event bus."""
        if isinstance(message, (str, bytes)):
            try:
                message = json.loads(message)
            except ValueError:
                return
        if not isinstance(message, dict):
            return
        fields = dict(message)
        type_ = fields.pop("type", None)
        if not isinstance(type_, str) or not type_ or self._bus is None:
            return
        # A raw ``session-kicked`` names its user inside ``data``
        named = (fields.get("data") or {}).get("userId") if isinstance(fields.get("data"), dict) else None
        from qodalis_cli_server_abstractions.events import CliEventPublishOptions

        await self._bus.publish(type_, fields, CliEventAudience(user_id=named) if isinstance(named, str) else None,
                                options=CliEventPublishOptions(source=source or "broadcast_message"))

    async def send_to_user(self, user_id: str, message: str) -> None:
        """Send a message only to sockets authenticated as ``user_id`` (a v2 socket gets it as an event frame).  Written at once, not queued: the
        caller closes the socket of an ended session right after, and the notice must go first."""
        try:
            parsed = json.loads(message)
        except ValueError:
            return
        if not isinstance(parsed, dict):
            return
        payload = parsed.get("data") if isinstance(parsed.get("data"), dict) else {}
        for client in list(self._clients):
            if client.closing or client.user_id != user_id:
                continue
            if client.v2:
                frame = {"op": "event", "subs": list(client.protocol.subs.keys()), "event": {
                    "id": str(uuid.uuid4()), "type": parsed.get("type"),
                    "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"), "source": "core", "data": payload}}
                text = json.dumps(frame, default=str)
            else:
                text = message
            try:
                await client.websocket.send_text(text)
            except Exception:  # noqa: BLE001
                logger.debug("User-scoped send failed")

    def get_subscription_patterns(self) -> list:
        """The patterns each open events socket holds, for ``GET /events/subscribers``: ``(protocol, patterns)`` per socket, counted by pattern, never
        who.  A version-1 socket holds none of its own (it gets everything it may see)."""
        return [(2, [p for patterns in c.protocol.subs.values() for p in patterns]) if c.v2 else (1, []) for c in self._clients if not c.closing]

    def get_connections(self) -> list:
        """The open events sockets (``GET /events/connections``): protocol, who, where from (``X-Forwarded-For`` only with ``trust_proxy``),
        subscriptions, frames sent and events dropped."""
        out = []
        for c in self._clients:
            if c.closing:
                continue
            row: dict[str, Any] = {
                "id": c.id, "connectedAt": c.connected_at, "protocol": 2 if c.v2 else 1, "address": c.forwarded_for or c.remote_address,
                "subscriptions": len(c.protocol.subs) if c.v2 else 1, "sent": c.sent, "dropped": c.dropped_total,
            }
            user = getattr(c.identity, "user", None)
            if user is not None:
                row["userId"] = getattr(user, "id", None)
                row["userName"] = getattr(user, "name", None)
            out.append(row)
        return out

    def get_clients(self) -> list[dict[str, Any]]:
        """Return information about all currently connected event clients."""
        out = []
        for row in self.get_connections():
            client = next((c for c in self._clients if c.id == row["id"]), None)
            entry = {**row, "remoteAddress": client.remote_address if client else row["address"], "type": "events"}
            session = getattr(client.identity, "session", None) if client else None
            if session is not None:
                entry["sessionId"] = getattr(session, "id", None)
            out.append(entry)
        return out

    async def broadcast_disconnect(self, code: int = 1000, reason: str = "Server shutting down") -> None:
        """Send a disconnect message to all clients and close their connections (with ``code``: 1000 on shutdown, 1012 on a restart)."""
        logger.info("Broadcasting disconnect to %d event clients", len(self._clients))
        clients = list(self._clients)
        for timer in self._timers:
            timer.cancel()
        self._timers = []
        results = []
        for client in clients:
            frame = json.dumps({"op": "error", "code": "disconnect", "message": reason} if client.v2 else {"type": "disconnect"})
            results.append(self._send_and_close(client, frame, code, reason))
        if results:
            await asyncio.gather(*results, return_exceptions=True)
        self._clients.clear()
        self._by_socket.clear()
        pending = [t for t in self._tasks if not t.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def _send_and_close(self, client: _Client, message: str, code: int = 1000, reason: str = "") -> None:
        if client.sender is not None:
            client.sender.cancel()
        client.closing = True
        try:
            await client.websocket.send_text(message)
            await client.websocket.close(code, reason or None)
        except Exception:
            logger.debug("Broadcast send failed, removing client")
