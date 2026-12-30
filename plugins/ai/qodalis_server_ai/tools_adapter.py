"""The tool service of the server (``QdTools``) as the turn uses it: callers are the plain dicts of ``identity.py`` (``None`` for the caller of an open
server: no person is behind it), tools and results are dicts with the Node server's keys."""

from __future__ import annotations

from typing import Any, Optional

from qodalis_server_abstractions import QdCaller, QdToolOrigin

from .identity import AiIdentity


class AiToolsAdapter:
    def __init__(self, tools: Any) -> None:
        self._tools = tools

    @staticmethod
    def caller(caller: Optional[dict[str, Any]]) -> Optional[QdCaller]:
        """The caller of a turn as the tool service takes it; ``None`` on a server that protects nothing (every check applies its anonymous rule)."""
        if caller is None or AiIdentity.is_open(caller):
            return None
        return QdCaller(user_id=caller["userId"], user_name=caller["userName"], permissions=list(caller.get("permissions") or []),
                        session_id=caller.get("sessionId"), token_id=caller.get("tokenId"))

    async def list(self, caller: Optional[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{"name": t.name, "description": t.description, "inputSchema": t.input_schema, "requiredPermissions": list(t.required_permissions),
                 **({"annotations": t.annotations} if t.annotations else {}), "provider": t.provider, "hasPreview": t.has_preview}
                for t in await self._tools.list(self.caller(caller))]

    async def classify(self, caller: Optional[dict[str, Any]], name: str, args: dict[str, Any]) -> str:
        return await self._tools.classify(self.caller(caller), name, args)

    async def validate(self, caller: Optional[dict[str, Any]], name: str, args: dict[str, Any]) -> Optional[str]:
        return await self._tools.validate(self.caller(caller), name, args)

    async def preview(self, caller: Optional[dict[str, Any]], name: str, args: dict[str, Any], signal: Any = None) -> Optional[dict[str, Any]]:
        return await self._tools.preview(self.caller(caller), name, args, signal)

    async def call(self, caller: Optional[dict[str, Any]], name: str, args: dict[str, Any], *, signal: Any = None, origin: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        result = await self._tools.call(self.caller(caller), name, args, signal=signal, origin=QdToolOrigin(origin["kind"], origin.get("id")) if origin else None)
        return {"text": result.text, "isError": result.is_error, **({"structured": result.structured} if result.structured else {}), **({"blocks": result.blocks} if result.blocks else {})}
