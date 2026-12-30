"""``config_list``, ``config_get`` and ``config_set``: the server's config providers as MCP tools."""

from __future__ import annotations

import json
from typing import Any, Awaitable, Callable

from qodalis_server_abstractions.config import QD_CONFIG_SECRET_MASK, QdConfigError, QdConfigPermissions, IQdConfigService

from ..config.config_command import config_context_of_auth
from .core import TIER_BUILTIN, McpCallContext, McpTool, McpToolResult, object_schema


def _json(value: Any) -> McpToolResult:
    return McpToolResult(text=json.dumps(value, indent=2, ensure_ascii=False), structured=value)


async def _run(fn: Callable[[], Awaitable[McpToolResult]]) -> McpToolResult:
    try:
        return await fn()
    except QdConfigError as exc:
        body = exc.to_dict()
        return McpToolResult(text=json.dumps(body, indent=2, ensure_ascii=False), structured=body, is_error=True)


class ConfigMcpToolProvider:
    """``config_list``, ``config_get`` (read-only, ``config:read``) and
    ``config_set`` (``config:write``, not read-only: hidden by the endpoint's
    ``read_only`` option and the MCP client's ``QD_READ_ONLY``).  Secrets
    are never returned."""

    mcp_tier = TIER_BUILTIN
    name = "config"

    def __init__(self, service: IQdConfigService) -> None:
        self.service = service

    def get_tools(self, context: McpCallContext) -> list[McpTool]:
        service = self.service

        async def config_list(args: dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            async def run() -> McpToolResult:
                providers = await service.list(config_context_of_auth(ctx.auth, "mcp"))
                return _json({"defaultStore": service.describe_default_store().to_dict(), "providers": [
                    {
                        "id": p["id"],
                        "title": p["title"],
                        "description": p["description"],
                        "writable": p["writable"],
                        "storage": p.get("storage"),
                        **({"store": p["store"]} if p.get("store") else {}),
                        "sections": [
                            {
                                "id": s["id"], "title": s["title"], "mutable": s["mutable"],
                                "version": s["version"], "keys": len(s["entries"]),
                            }
                            for s in p["sections"]
                        ],
                    }
                    for p in providers
                ]})
            return await _run(run)

        async def config_get(args: dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            async def run() -> McpToolResult:
                provider = await service.get(str(args.get("provider")), config_context_of_auth(ctx.auth, "mcp"))
                section_id = args.get("section")
                if section_id is None:
                    return _json({"provider": provider})
                section = next((s for s in provider["sections"] if s["id"] == section_id), None)
                if section is None:
                    return McpToolResult.error(f"unknown config section: {provider['id']}.{section_id}")
                key = args.get("key")
                if key is None:
                    return _json({"provider": provider["id"], "section": section})
                entry = next((e for e in section["entries"] if e["key"] == key), None)
                if entry is None:
                    return McpToolResult.error(f"unknown setting: {provider['id']}.{section['id']}.{key}")
                return _json({"provider": provider["id"], "section": section["id"], "version": section["version"], "entry": entry})
            return await _run(run)

        async def config_set(args: dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            async def run() -> McpToolResult:
                request: dict[str, Any] = {"changes": args.get("changes")}
                if isinstance(args.get("version"), str):
                    request["version"] = args["version"]
                result = await service.update(
                    str(args.get("provider")), str(args.get("section")), request, config_context_of_auth(ctx.auth, "mcp"),
                )
                return _json(result)
            return await _run(run)

        async def config_set_preview(args: dict[str, Any], ctx: McpCallContext) -> dict[str, Any]:
            """The dry run of ``config_set``: for each key the value now and the one it would get, a secret (or any sensitive setting) as the mask on both sides
            (never a value, not even the old one), and whether a restart is needed.  It runs the same refusals as the call (permission, anonymous callers, an
            unknown or fixed setting, a stale version) as an error callout.  Nothing is saved."""
            def danger(value: str) -> dict[str, Any]:
                return {"blocks": [{"type": "callout", "tone": "danger", "value": value}]}

            def text(value: Any) -> str:
                return "(not set)" if value is None else value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)

            try:
                context = config_context_of_auth(ctx.auth, "mcp")
                service.check_write(context)
                provider = await service.get(str(args.get("provider")), context)
                section = next((s for s in provider["sections"] if s["id"] == args.get("section")), None)
                if section is None:
                    return danger(f"unknown config section: {provider['id']}.{args.get('section')}")
                if section.get("mutable") is False:
                    return danger(f"the section {provider['id']}.{section['id']} cannot be changed")
                version = args.get("version")
                if isinstance(version, str) and section.get("version") is not None and section["version"] != version:
                    return danger(f"the section was changed since version {version}; read it again with config_get")
                changes = args.get("changes")
                if not isinstance(changes, dict):
                    changes = {}
                rows: list[list[str]] = []
                problems: list[str] = []
                restart = False
                for key, new in changes.items():
                    entry = next((e for e in section["entries"] if e["key"] == key), None)
                    if entry is None:
                        if not section.get("allowCustomKeys"):
                            problems.append(f"unknown setting: {provider['id']}.{section['id']}.{key}")
                        else:
                            rows.append([key, "(not set)", text(new)])
                        continue
                    if entry.get("mutable") is False:
                        problems.append(f"{key} cannot be changed")
                        continue
                    restart = restart or entry.get("requiresRestart") is True
                    if entry.get("type") == "secret" or entry.get("sensitive"):
                        rows.append([key, QD_CONFIG_SECRET_MASK if entry.get("isSet") else "(not set)", "(cleared)" if new is None or new == "" else QD_CONFIG_SECRET_MASK])
                    else:
                        rows.append([key, text(entry.get("value")), f"{text(entry.get('default'))} (default)" if new is None else text(new)])
                if problems:
                    return danger("\n".join(problems))
                blocks: list[dict[str, Any]] = [{"type": "table", "headers": ["Setting", "Now", "New"], "rows": rows}]
                if restart:
                    blocks.append({"type": "callout", "tone": "warning", "title": "Restart required", "value": "At least one of these settings takes effect after the server restarts."})
                return {"blocks": blocks}
            except Exception as exc:  # noqa: BLE001 - a preview never raises: whatever refused is the reason shown
                if isinstance(exc, QdConfigError):
                    return danger(exc.to_dict().get("error") or str(exc))
                return danger(str(exc))

        return [
            McpTool(
                name="config_list",
                description=(
                    "The server's config providers (where each reads its settings from, and the store a stored one "
                    "saves changes to), the default store, and their sections (ids, titles, whether writable, versions); "
                    "read a section with config_get"
                ),
                input_schema=object_schema(),
                call=config_list,
                required_permissions=[QdConfigPermissions.READ],
                annotations={"readOnlyHint": True},
            ),
            McpTool(
                name="config_get",
                description=(
                    "A config provider, one of its sections, or one setting (provider, section, key): values, "
                    "defaults, sources and validation rules; secrets show only isSet"
                ),
                input_schema=object_schema(
                    {
                        "provider": {"type": "string", "description": "Provider id (config_list)"},
                        "section": {"type": "string", "description": "Section id (optional)"},
                        "key": {"type": "string", "description": "Setting key (optional, with section)"},
                    },
                    ["provider"],
                ),
                call=config_get,
                required_permissions=[QdConfigPermissions.READ],
                annotations={"readOnlyHint": True},
            ),
            McpTool(
                name="config_set",
                description=(
                    "Changes settings of a config section: changes maps keys to new values (null resets to the "
                    "default, clears a secret); pass the version from config_get to refuse a stale change. "
                    "Answers per-key errors when invalid"
                ),
                input_schema=object_schema(
                    {
                        "provider": {"type": "string", "description": "Provider id"},
                        "section": {"type": "string", "description": "Section id"},
                        "changes": {"type": "object", "description": "Key to new value (null resets)"},
                        "version": {
                            "type": "string", "description": "The section version the change is based on (optional)",
                        },
                    },
                    ["provider", "section", "changes"],
                ),
                call=config_set,
                preview=config_set_preview,
                required_permissions=[QdConfigPermissions.WRITE],
                annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True},
            ),
        ]
