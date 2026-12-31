"""The entry point of the ai plugin (``qodalis_server.plugins``, ``builder.add_plugin``): the core of the AI assistant.  It owns the contract of a model
provider, the registry the provider plugins join through the plugin service ``ai``, the conversation stores and the settings.  With a ``database``
setting it keeps conversations in that database of the databases plugin; without one, in memory.  The users plugin says who the accounts are.  It serves the
HTTP API (``/api/v1/qd/ai``: conversations, messages, the event stream, approvals, usage), the service ``ai`` other plugins call (``complete``,
``capabilities``) and the Console's assistant page."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

from qodalis_server_abstractions import QdAttentionItem, QdPluginEntryInfo, QdRoutePermission
from qodalis_server_abstractions.config import (
    QdChoiceRegistration, QdConfigChoice, QdConfigChoicesDeclaration, QdConfigConnectionDeclaration, QdConfigSettingDefinition, QdConfigValidation, add_config_hints,
)
from qodalis_server_abstractions.config.config_types import QdConfigContext
from qodalis_server_abstractions.events import QdEventAudience, QdEventSubscribeOptions

from .ai_events import AI_EVENTS
from .completion import AiCompletion
from .console_page import ai_page
from .controller import AiApiDeps, create_ai_router
from .events import AI_CLIENT_EVENTS, AI_CONVERSATION_UPDATED, AiEventHub, AiStreams
from .identity import AiIdentity
from .lease import AiLease
from .memory_store import MemoryAiStore
from .model import AI_PREFIX, AI_SERVICE, AiModelInfo
from .service import AiService
from .sql_store import SqlAiStore
from .store import AiStore
from .tools_adapter import AiToolsAdapter
from .turn import AiTurnDeps, AiTurnRunner
from .users_auth import UsersServerAuth

#: The plugin, for ``builder.add_plugin``.
plugin = QdPluginEntryInfo(id="ai", package="qodalis-server-plugin-ai", title="AI assistant", icon="✨", optional={"databases": "*", "users": "*"}, provides=["ai"])

#: After the users and databases plugins, before the provider plugins (67).
order = 66

#: The permissions of the plugin (catalog group "AI assistant").
AI_PERMISSION_ENTRIES = [
    {"name": "ai:use", "description": "Talk to the assistant and see its own conversations and usage", "group": "AI assistant"},
    {"name": "ai:admin", "description": "See which model provider the assistant uses, list its models, and change its settings", "group": "AI assistant"},
    {"name": "ai:audit", "description": "Read other people's conversations with the assistant and the usage of everyone", "group": "AI assistant"},
]

#: The context of the server's anonymous administrator: whoever reaches a server without an auth provider (all of its conversations belong to it).
ANONYMOUS_ADMINISTRATOR = {"userId": "anonymous", "userName": "Anonymous administrator", "permissions": ["*"]}

CAPABILITY_FLAGS = ("tools", "parallelTools", "streaming", "images", "files", "reasoning", "structuredOutput", "promptCaching")


def validate_models(value: Any) -> Optional[str]:
    """The reason a manual models value is not valid, or ``None``."""
    if not isinstance(value, list):
        return None
    for i, row in enumerate(value):
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"].strip():
            return f"models[{i}] needs an id"
        caps = row.get("capabilities")
        if not isinstance(caps, dict):
            return f"models[{i}] ({row['id']}) needs capabilities"
        for flag in CAPABILITY_FLAGS:
            if not isinstance(caps.get(flag), bool):
                return f"models[{i}] ({row['id']}): capability {flag} must be true or false"
        for n in ("contextWindow", "maxOutput"):
            v = caps.get(n)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not v > 0:
                return f"models[{i}] ({row['id']}): capability {n} must be a positive number"
    return None


def settings() -> list[QdConfigSettingDefinition]:
    """Its settings."""
    out = [
        QdConfigSettingDefinition(key="connection", label="Model provider", type="connection", required=True,
                                  description="The connection to the model provider (kind ai: Anthropic, OpenAI-compatible, Ollama). The conversation and the results of tools are sent to it",
                                  connection=QdConfigConnectionDeclaration(kind="ai")),
        QdConfigSettingDefinition(key="model", label="Model", type="string", required=True, description="The model of the assistant; it must support tools", validation=QdConfigValidation(max=200)),
        QdConfigSettingDefinition(key="smallModel", label="Small model", type="string", validation=QdConfigValidation(max=200),
                                  description="The model for titles, summaries and short completions; empty: the model of the assistant"),
        QdConfigSettingDefinition(key="effort", label="Effort", type="enum", default="medium", description="How much a model that reasons thinks: low, medium or high",
                                  validation=QdConfigValidation(options=["low", "medium", "high"])),
        QdConfigSettingDefinition(key="models", label="Manual models", type="json", default=[],
                                  description="Models added or corrected by hand: a list of { id, title?, capabilities }; they win over the ones the provider and the built-in table give"),
        QdConfigSettingDefinition(key="database", label="Database", type="connection", requires_restart=True,
                                  description="The database that keeps conversations and usage; empty: the default SQL connection. Without a database they are kept in memory (lost on a restart)",
                                  connection=QdConfigConnectionDeclaration(kind="sql", optional=True, none_label="None (in memory)")),
        QdConfigSettingDefinition(key="instructions", label="Instructions", type="string", default="", description="Text added to the instructions of the assistant", validation=QdConfigValidation(max=8000)),
        QdConfigSettingDefinition(key="tools", label="Tools", type="string[]", default=[], description="The tools the assistant may use (names, a trailing * allowed); empty: all"),
        QdConfigSettingDefinition(key="exclude", label="Excluded tools", type="string[]", default=[],
                                  description="Tools the assistant may not use (names, a trailing * allowed); applied after the allow-list"),
        QdConfigSettingDefinition(key="alwaysAsk", label="Always ask", type="string[]", default=["plugins_install", "plugins_update"],
                                  description="Tools that ask for approval every time, even after a conversation grant (names, a trailing * allowed); by default installing and updating plugins"),
        QdConfigSettingDefinition(key="shell", label="Shell", type="boolean", default=False, description="The assistant may run shell commands (each one asks for approval)"),
        QdConfigSettingDefinition(key="maxSteps", label="Steps per turn", type="number", default=25, description="The most model calls in one turn", validation=QdConfigValidation(min=1, max=200)),
        QdConfigSettingDefinition(key="dailyTokensPerUser", label="Daily tokens per person", type="number", default=2000000,
                                  description="Billable tokens one person may use a UTC day; 0: no limit", validation=QdConfigValidation(min=0)),
        QdConfigSettingDefinition(key="monthlyTokens", label="Monthly tokens", type="number", default=0,
                                  description="Billable tokens the whole server may use a UTC month; 0: no limit", validation=QdConfigValidation(min=0)),
        QdConfigSettingDefinition(key="retentionDays", label="Retention", type="number", default=90,
                                  description="Conversations not updated for this many days are deleted; 0: keep them", validation=QdConfigValidation(min=0, max=36500)),
    ]
    models_choice = QdConfigChoicesDeclaration(provider="ai.models", allow_custom=True)
    return add_config_hints(out, {
        "connection": {"group": "Model"},
        "model": {"group": "Model", "choices": models_choice},
        "smallModel": {"group": "Model", "choices": models_choice},
        "effort": {"group": "Model"},
        "models": {"group": "Model", "advanced": True, "validate": validate_models},
        "database": {"group": "Storage"},
        "instructions": {"group": "Behaviour", "advanced": True, "editor": "multiline"},
        "tools": {"group": "Tools", "advanced": True},
        "exclude": {"group": "Tools", "advanced": True},
        "alwaysAsk": {"group": "Tools", "advanced": True},
        "shell": {"group": "Tools"},
        "maxSteps": {"group": "Limits", "unit": "calls"},
        "dailyTokensPerUser": {"group": "Limits", "unit": "tokens"},
        "monthlyTokens": {"group": "Limits", "unit": "tokens"},
        "retentionDays": {"group": "Limits", "unit": "days"},
    })


def manual_from(raw: Any) -> list[AiModelInfo]:
    """The manual models a ``models`` setting value holds (each marked ``manual``)."""
    return [{**m, "listed": "manual"} for m in raw if isinstance(m, dict) and isinstance(m.get("id"), str)] if isinstance(raw, list) else []


class AiAttentionProvider:
    """The notice of a store kept in memory."""

    source = "ai"

    def __init__(self, store: AiStore) -> None:
        self.store = store

    async def get(self) -> list[Any]:
        if self.store.kind == "memory":
            return [QdAttentionItem(id="ai.memory", level="warning", title="AI conversations are kept in memory and are lost on restart",
                                     detail="Set the database setting of the ai plugin to keep conversations and usage.", source="ai")]
        return []


@dataclass
class QdAiPlugin:
    """The built plugin: mount it with ``result.mount_plugin(plugin)``.  The API is at ``prefix`` (``/api/v1/qd/ai``)."""

    events = [*AI_EVENTS, *AI_CLIENT_EVENTS]

    prefix: str
    router: Any
    service: AiService
    store: AiStore
    permissions: list[dict[str, str]] = field(default_factory=lambda: [dict(p) for p in AI_PERMISSION_ENTRIES])
    route_permissions: list[Any] = field(default_factory=lambda: [QdRoutePermission(AI_PREFIX, "ai:use", "ai:use")])
    attention_providers: list[Any] = field(default_factory=list)
    choices: list[Any] = field(default_factory=list)
    runner: Any = None
    lease: Any = None
    completion: Any = None
    streams: Any = None
    console_pages: list[Any] = field(default_factory=list)
    #: Run by the server's lifespan on every shutdown (a plain stop too), after the requests ended.
    drain: Any = None


async def create_plugin(context: Any) -> Any:
    connections = getattr(context, "connections", None)
    if connections is None:
        raise RuntimeError("the ai plugin needs the connections of the server (a server before them cannot run it)")
    service = AiService()
    holder: dict[str, Any] = {}

    def manual_models() -> list[AiModelInfo]:
        return manual_from(holder["provider"].value("settings", "models"))

    def configured() -> Any:
        return connections.for_setting("connection")

    definitions = settings()
    for s in definitions:
        # Any change of the settings (and the first read of them) drops the cached model lists
        s.apply = lambda _v: service.providers.invalidate()
    provider = await context.settings(title="AI assistant", description="The model provider, the model and the limits of the assistant", settings=definitions)
    holder["provider"] = provider

    async def known_model(model_id: str, changes: dict[str, Any]) -> Optional[AiModelInfo]:
        """The model with this id as the provider lists it (cached) or the manual list gives it; ``None`` when neither knows it or the provider cannot be asked."""
        manual = manual_from(changes["models"]) if "models" in changes else manual_models()
        named = changes["connection"] if "connection" in changes else provider.value("settings", "connection")
        connection = connections.resolve(named, kind="ai") if isinstance(named, str) and named and named != "none" else configured()
        if connection is None:
            return next((m for m in manual if m["id"] == model_id), None)
        try:
            models = await service.providers.models(connection, manual)
        except Exception:  # noqa: BLE001
            models = manual
        return next((m for m in models if m["id"] == model_id), None)

    # The checks that need the model list ask the provider, so they run after the plain ones, in the async validation of the provider
    plain_validate = provider.validate

    async def validate(section_id: str, changes: Any, ctx: Optional[QdConfigContext] = None) -> dict[str, str]:
        errors = dict(plain_validate(section_id, changes, ctx))
        if section_id != "settings":
            return errors
        model = changes["model"] if "model" in changes else provider.value("settings", "model")
        if isinstance(model, str) and model.strip() and "model" not in errors and any(k in changes for k in ("model", "connection", "models")):
            known = await known_model(model.strip(), dict(changes))
            if known is not None and known["capabilities"].get("tools") is False:
                errors["model"] = f"{model.strip()} cannot be the assistant model: it has no tools capability (tools is false)"
        if "effort" in changes and "effort" not in errors and isinstance(model, str) and model.strip():
            known = await known_model(model.strip(), dict(changes))
            if known is not None and known["capabilities"].get("reasoning") is False:
                errors["effort"] = f"{model.strip()} has no reasoning capability: it takes no effort level"
        return errors

    provider.validate = validate  # type: ignore[method-assign]
    if callable(getattr(context, "provide", None)):
        context.provide(AI_SERVICE, service)
    else:
        context.services.set(AI_SERVICE, service)

    async def model_choices(request: Any) -> list[QdConfigChoice]:
        # The model ids of the provider are for ai:admin (a server without authentication has no caller to refuse)
        asker = getattr(request, "caller", None)
        if asker is not None and not asker.has_permission("ai:admin"):
            return []
        connection = configured()
        if connection is None:
            return [QdConfigChoice(value=m["id"], label=m.get("title") or m["id"]) for m in manual_models()]
        try:
            models = await service.providers.models(connection, manual_models())
        except Exception:  # noqa: BLE001
            models = manual_models()
        return [QdConfigChoice(value=m["id"], label=m.get("title") or m["id"], **({} if m["capabilities"].get("tools") else {"badge": "no tools", "disabled": True})) for m in models]

    choices = [QdChoiceRegistration(id="ai.models", provider=model_choices, permission=None)]

    missing = provider.missing_required()
    if missing:
        return context.needs_configuration(missing)

    # The connection the setting names; unset: the default SQL one when the databases plugin is loaded, else memory (as in the tasks plugin)
    explicit = str(provider.value("settings", "database") or "").strip()
    named = str(getattr(connections.for_setting("database"), "name", "") or explicit)
    databases = context.services.get("databases") if named and context.services.has("databases") else None
    if named and databases is None:
        if explicit:
            raise RuntimeError("the databases plugin is not loaded: add it (builder.add_plugin) before ai, or empty the database setting")
        logger = getattr(context, "logger", None)
        if logger is not None:
            logger.warning("ai: the databases plugin is not loaded: the conversations stay in memory")
    given = context.options.get("store")
    store: AiStore
    if given is not None:
        store = given
    elif databases is not None:
        runner = databases.database(named)
        if runner is None:
            raise RuntimeError(f"unknown database: {named}")
        o = runner.options
        history = {"table_prefix": o.table_prefix, "schema": o.schema, "tables": dict(o.tables or {})}
        prefix = context.options.get("table_prefix") or context.options.get("tablePrefix")
        sql = SqlAiStore(runner.connection, table_prefix=str(prefix) if prefix else o.table_prefix, schema=o.schema, tables=dict(o.tables or {}), history=history)
        if sql.migration_source.name not in runner.source_names:
            runner.add_source(sql.migration_source)
        store = sql
    else:
        store = MemoryAiStore()
    await store.ready()

    # The conversation turns: they run as the identity the conversation stores, one copy of the server owns each, a graceful shutdown leaves them
    # `restarting` and a crash leaves them `running` with a dead lease for another copy to take over
    def text(key: str) -> str:
        return str(provider.value("settings", key) or "")

    def number(key: str) -> Any:
        """A number setting; a whole number is an ``int`` (so the events write ``2000000``, not ``2000000.0``, as Node does)."""
        value = provider.value("settings", key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return 0
        return int(value) if float(value).is_integer() else value

    def listed(key: str) -> list[str]:
        value = provider.value("settings", key)
        return [str(v) for v in value] if isinstance(value, list) else []

    def ai_settings() -> dict[str, Any]:
        out: dict[str, Any] = {
            "model": text("model").strip(), "smallModel": text("smallModel").strip(), "models": manual_models(), "instructions": text("instructions"), "tools": listed("tools"),
            "exclude": listed("exclude"), "alwaysAsk": listed("alwaysAsk"), "shell": provider.value("settings", "shell") is True, "maxSteps": int(number("maxSteps")) or 25,
            "dailyTokensPerUser": number("dailyTokensPerUser"), "monthlyTokens": number("monthlyTokens"),
        }
        if text("effort") in ("low", "medium", "high"):
            out["effort"] = text("effort")
        return out

    raw_tools = context.services.get("tools") if context.services.has("tools") else None
    tools = AiToolsAdapter(raw_tools) if raw_tools is not None else None
    users = context.services.get("users") if context.services.has("users") else None
    auth = UsersServerAuth(users) if users is not None else None
    now = context.options.get("now") or (lambda: datetime.now(timezone.utc))
    logger = getattr(context, "logger", None)
    lease = AiLease(store=store, now=now, retention_days=lambda: int(number("retentionDays")), logger=logger)
    identity = AiIdentity(auth=auth, anonymous=lambda: dict(ANONYMOUS_ADMINISTRATOR), now=now)
    completion = AiCompletion(store=store, providers=service.providers, settings=ai_settings, connection=lambda: configured(), now=now, logger=logger)
    service.bind(completion)
    background: set[asyncio.Task[Any]] = set()

    def spawn(coro: Any) -> None:
        """Work nobody waits for, kept so that it is not lost before it ends; a failure is never raised."""
        async def quiet() -> None:
            try:
                await coro
            except Exception:  # noqa: BLE001
                pass

        task = asyncio.ensure_future(quiet())
        background.add(task)
        task.add_done_callback(background.discard)

    spawn(completion.refresh())
    stream_options = context.options.get("stream") or {}
    hub = AiEventHub()
    streams = AiStreams(store, hub, stream_options.get("commentMs"), stream_options.get("pollMs"), logger)
    bus = getattr(context, "event_bus", None)

    def announce(user_id: str, conversation_id: str) -> None:
        """Tells the Console's socket (the owner's only) that a conversation of the person changed."""
        if bus is not None:
            spawn(bus.publish(AI_CONVERSATION_UPDATED, {"conversationId": conversation_id}, QdEventAudience(user_id=user_id)))

    #: What changes the list of a person's conversations: a turn starts or ends, an approval is asked, a title is made.
    list_changing = {"turn", "done", "title", "approval"}

    async def announce_conversation(conversation_id: str) -> None:
        conversation = await store.conversations.get(conversation_id)
        if conversation:
            announce(conversation["userId"], conversation["id"])

    def on_event(conversation_id: str, type_: str) -> None:
        hub.wake(conversation_id)
        if type_ in list_changing:
            spawn(announce_conversation(conversation_id))

    def audit(entry: dict[str, Any]) -> None:
        """The audit log: what the turn and the API tell (``action`` or ``event``, the person, the conversation, the tool and what the call is bound to)."""
        record: dict[str, Any] = {"event": entry.get("action") or entry.get("event"), "username": entry["userName"], "actor": entry["userName"], "actor_id": entry["userId"], "target": entry["conversationId"]}
        if "tool" in entry:
            record["properties"] = {"tool": entry["tool"], "argsHash": entry["argsHash"], "class": entry["class"]}
        spawn(context.audit(record))

    async def server_info(caller: Any) -> dict[str, Any]:
        """What the instructions say of the server: from the tool ``server_info`` (name, version and the features that are on)."""
        out = await tools.call(caller, "server_info", {})
        info = out.get("structured") or json.loads(out["text"])
        features = info.get("features")
        return {"name": info["name"] if isinstance(info.get("name"), str) and info["name"] else "Qodalis server", "version": info["version"] if isinstance(info.get("version"), str) else "",
                "plugins": [str(f) for f in features] if isinstance(features, list) else []}

    # The running tool calls get this long before the conversations are left ``restarting`` and the streams end.  A restart gives uvicorn its drain
    # timeout to end open connections, so the grace is shorter than that (Node's 10 s default would race it): the streams always get ``restarting``
    drain_seconds = getattr(getattr(getattr(context, "restart", None), "_options", None), "drain_timeout", None)
    grace_ms = context.options.get("shutdownGraceMs") or (max(1000, int((drain_seconds - 2) * 1000)) if isinstance(drain_seconds, (int, float)) else None)
    runner = None
    if tools is not None:
        shell = context.services.get("shell.runner") if context.services.has("shell.runner") else None
        runner = AiTurnRunner(AiTurnDeps(store=store, tools=tools, providers=service.providers, settings=ai_settings, connection=lambda: configured(), now=now, identity=identity,
                                         lease=lease, bus=bus, shell=shell, logger=logger, completion=completion, server_info=server_info, on_event=on_event, audit=audit, shutdown_grace_ms=grace_ms))
        lease.start()

    # An account that is deleted takes its conversations with it (its usage rows stay, with the user id)
    async def on_user_deleted(event: Any) -> None:
        user_id = (getattr(event, "data", None) or {}).get("userId")
        if isinstance(user_id, str) and user_id:
            try:
                await store.conversations.delete_for_user(user_id)
            except Exception as error:  # noqa: BLE001
                if logger is not None:
                    logger.error(f"ai: deleting the conversations of {user_id} failed: {error}")

    unsubscribe = bus.subscribe("user:deleted", on_user_deleted, QdEventSubscribeOptions(title="Deletes the conversations of a deleted account", system=True)) if bus is not None and hasattr(bus, "subscribe") else None

    stopped = {"stopping": False, "finished": False}

    async def stopping() -> None:
        """When the server is asked to stop (before it waits for open connections): the turns stop their provider calls, the tool calls get the grace and the
        conversations are left ``restarting``; then the streams read what was written once more, end and let the server finish."""
        if stopped["stopping"]:
            return
        stopped["stopping"] = True
        if callable(unsubscribe):
            unsubscribe()
        await lease.shutdown()
        if runner is not None:
            await runner.dispose()
        streams.close_all()

    async def finish() -> None:
        """Every shutdown, after the requests ended: nothing of the plugin runs afterwards."""
        await stopping()
        if stopped["finished"]:
            return
        stopped["finished"] = True
        lease.dispose()
        if background:
            await asyncio.wait(list(background), timeout=5)
        await store.close()

    restart = getattr(context, "restart", None)
    if restart is not None and hasattr(restart, "on_stopping"):
        restart.on_stopping("ai", stopping)
    if restart is not None and hasattr(restart, "on_shutdown"):
        # A restart that does not run under uvicorn has no lifespan end: its ``shutdown()`` runs this too (``finish`` runs once)
        restart.on_shutdown("ai", finish)
    router = create_ai_router(AiApiDeps(
        store=store, runner=runner, completion=completion, providers=service.providers, settings=ai_settings, connection=lambda: configured(), identity=identity, streams=streams,
        anonymous=lambda: dict(ANONYMOUS_ADMINISTRATOR), audit=audit, announce=announce, now=now, logger=logger))
    page = ai_page(context.options.get("consoleDir", context.options.get("console_dir")))
    built = QdAiPlugin(prefix=AI_PREFIX, router=router, service=service, store=store, attention_providers=[AiAttentionProvider(store)], choices=choices, runner=runner, lease=lease,
                       completion=completion, streams=streams, console_pages=[page] if page else [], drain=finish)
    exposed = context.options.get("expose")
    if isinstance(exposed, dict):
        exposed["plugin"] = built
    return built
