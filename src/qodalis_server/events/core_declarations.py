"""The events the server itself publishes (the catalog's ``core`` source)."""

from __future__ import annotations

from qodalis_server_abstractions import QdEventDeclaration
from qodalis_server_abstractions.events import event_fields

CORE_EVENT_DECLARATIONS: tuple[QdEventDeclaration, ...] = (
    QdEventDeclaration(
        type="command:executed", description="A command ran through /execute, /execute/stream or an MCP command tool", group="Commands",
        audience={"permission": "audit:read"}, triggers=False,
        schema=event_fields({"command": "string", "success": "boolean", "durationMs": "integer", "userId": "string"}),
        sample={"command": "echo", "success": True, "durationMs": 12, "userId": "u1"},
    ),
    QdEventDeclaration(
        type="fs:changed", description="A file or folder changed through the filesystem API or MCP", group="Files",
        audience={"permission": "files:read"}, schema=event_fields({"action": "string", "path": "string", "newPath": "string"}),
        sample={"action": "upload", "path": "/docs/a.txt"},
    ),
    QdEventDeclaration(
        type="events:types-changed", description="A custom event type was created, changed or deleted: every copy reads the types again",
        group="Events", audience="internal", triggers=False, history=False,
    ),
    QdEventDeclaration(
        type="events:group-changed", description="An event group was paused or resumed (RabbitMQ): the other copies read the group states again at once",
        group="Events", audience="internal", triggers=False, history=False,
    ),
    QdEventDeclaration(
        type="secrets:changed", description="A secret was set or deleted, or a mount of an external backend was created, changed or removed (kind mount): the other copies read the vault again (the name, never the value)",
        group="Secrets", audience="internal", triggers=False, history=False,
        sample={"name": "db:password", "change": "set", "kind": "value", "origin": "instance-1"},
    ),
    QdEventDeclaration(
        type="secrets:expiring",
        description="A secret expired, is overdue for rotation or is due soon: published once for each change of its state (the name and the state, never the value)",
        group="Secrets", audience={"permission": "secrets:admin"}, triggers=False,
        schema=event_fields({"name": "string", "status": "string", "at": "string"}),
        sample={"name": "prod/db/password", "status": "due_soon", "at": "2026-12-28T12:00:00.000Z"},
    ),
    QdEventDeclaration(
        type="connections:changed",
        description="A connection was created, changed, deleted or became the default: the other copies read the connections again (the name, never a value)",
        group="Connections", audience="internal", triggers=False, history=False,
        sample={"name": "main", "change": "updated", "origin": "instance-1"},
    ),
    QdEventDeclaration(
        type="server:heartbeat",
        description="A copy of the server says what it runs, its health and its event numbers (every 15 seconds, on a shared transport): the other copies keep the last one for 2 minutes",
        group="Server", audience="internal", triggers=False, history=False,
    ),
    QdEventDeclaration(
        type="log:remote",
        description="A warning or error line of another copy of the server, forwarded so the logs page shows it with the copy's name (at most 20 per second per copy)",
        group="Server", audience="internal", triggers=False, history=False,
    ),
    QdEventDeclaration(
        type="cache:invalidated",
        description="Entries of the cache were deleted or replaced: the other copies drop them (a store that is not shared announces its explicit deletes, the Redis hybrid its memory in front)",
        group="Cache",
        # The other copies' memory is all it is for: no socket, no flow, and not in the history ring (every write of a busy server is one)
        audience="internal", triggers=False, history=False,
        sample={"origin": "instance-1", "namespace": "users", "keys": ["users:principal:abc"]},
        schema=event_fields({"origin": "string", "namespace": "string", "keys": "array", "tags": "array", "prefixes": "array", "all": "boolean", "pending": "boolean"}),
    ),
    QdEventDeclaration(
        type="config:changed", description="A setting changed (API, config command or MCP)", group="Config",
        audience={"permission": "config:read"},
        schema=event_fields({"provider": "string", "section": "string", "keys": "array", "version": "string", "requiresRestart": "boolean", "store": "string", "user": "string", "origin": "string"}),
        sample={"provider": "server", "section": "general", "keys": ["name"], "version": 3, "requiresRestart": False},
    ),
    QdEventDeclaration(
        type="notification:changed", description="A system notification was added, changed, read, dismissed or resolved", group="Server",
        # Each socket is told what it may see: the personalizer drops a notification the caller's permissions do not cover
        audience="authenticated",
        schema=event_fields({"action": "string", "id": "string", "key": "string", "item": "object", "unreadCount": "integer"}),
        sample={"action": "created", "id": "n_1", "key": "restart-required"},
    ),
    QdEventDeclaration(
        type="server:restart-required", description="A change needs a restart of the server to take effect", group="Server",
        audience={"permission": "admin:access"}, local=True, schema=event_fields({"pending": "array"}), sample={"pending": []},
    ),
    QdEventDeclaration(
        type="server:restarting", description="The server is restarting now (an administrator asked for it)", group="Server",
        audience={"permission": "admin:access"}, schema=event_fields({"by": "string", "pending": "array", "mode": "string"}),
        sample={"by": "root", "pending": [], "mode": "supervisor"},
    ),
)
