"""Built-in feature tools: ``server_info`` and filesystem (the data explorer tools are in ``data_explorer_tools``).

Each reuses the same service as the matching HTTP route (the file storage
provider with its path whitelist, the data-explorer executor with its
limits), so MCP never bypasses their safety checks.  Service errors become
``isError`` results."""

from __future__ import annotations

import codecs
import json
import platform
from dataclasses import asdict
from typing import Any, Callable, Optional

from .core import TIER_BUILTIN, McpCallContext, McpTool, McpToolResult, object_schema

READ_ONLY = {"readOnlyHint": True}
DESTRUCTIVE = {"destructiveHint": True}
DEFAULT_MAX_BYTES = 262144

_PATH = {"type": "string", "description": "Path of the file or directory"}


def _json(value: Any) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False, default=str)


def _overwrite_class(args: dict[str, Any], _: McpCallContext) -> str:
    """``fs_move`` / ``fs_copy``: replacing what is at the destination loses it, so ``overwrite: true`` is destructive (as ``fs_write``)."""
    return "destructive" if args.get("overwrite") is True else "change"


def _guard(fn: Callable[[dict[str, Any], McpCallContext], Any]) -> Callable[..., Any]:
    """Service exceptions become ``isError`` results with the message."""

    async def call(arguments: dict[str, Any], context: McpCallContext) -> McpToolResult:
        try:
            return await fn(arguments, context)
        except Exception as exc:  # noqa: BLE001 - reported to the client
            return McpToolResult.error(str(exc) or type(exc).__name__)

    return call


# ---------------------------------------------------------------------------
# server_info
# ---------------------------------------------------------------------------


class ServerInfoMcpToolProvider:
    """``server_info``: version, capabilities, enabled features, loaded plugins
    and the registered command names.  Visible to any caller who reached the
    endpoint."""

    mcp_tier = TIER_BUILTIN
    name = "server"

    def __init__(self, version: str, registry: Any, features: Callable[[], list[str]], shell_enabled: bool,
                 plugins: Optional[Callable[[], list[str]]] = None) -> None:
        self.version = version
        self.registry = registry
        self.features = features
        self.shell_enabled = shell_enabled
        #: Live ids of the loaded server plugins (none when absent).
        self.plugins = plugins

    def get_tools(self, context: McpCallContext) -> list[McpTool]:
        async def call(arguments: dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            system = platform.system()
            info = {
                "name": "qodalis-server",
                "version": self.version,
                "capabilities": {
                    "os": "darwin" if system == "Darwin" else "win32" if system == "Windows" else "linux",
                    "shell": self.shell_enabled,
                    "streaming": True,
                },
                "features": self.features(),
                "plugins": sorted(set(self.plugins() if self.plugins else [])),
                "commands": sorted(p.command for p in self.registry.processors),
            }
            return McpToolResult(text=_json(info), structured=info)

        return [McpTool(
            name="server_info",
            description="Server version, capabilities, enabled features, loaded plugins and registered command names",
            input_schema=object_schema(),
            call=call,
            annotations=dict(READ_ONLY),
        )]


# ---------------------------------------------------------------------------
# Filesystem
# ---------------------------------------------------------------------------


class FilesystemMcpToolProvider:
    """``fs_*`` tools over the server's file storage provider (the one
    behind ``/api/qd/fs``)."""

    mcp_tier = TIER_BUILTIN
    name = "filesystem"

    def __init__(self, provider: Any, service: Any = None) -> None:
        self.provider = provider
        #: The :class:`FileService` of the HTTP routes: the tools that write, move or search call it, so both ways apply the same rules.
        if service is None:
            from ..filesystem.file_service import FileService
            from ..filesystem.filesystem_options import FileSystemApiOptions

            service = FileService(provider, FileSystemApiOptions())
        self.service = service

    def get_tools(self, context: McpCallContext) -> list[McpTool]:
        p = self.provider
        service = self.service
        from ..filesystem.file_service import WritePrecondition
        from ..filesystem.fs_errors import describe_error

        def failure(err: BaseException) -> McpToolResult:
            _, code, message, _extra = describe_error(err)
            return McpToolResult.error(f"{message} ({code})")

        def batch(outcome: Any) -> McpToolResult:
            """A batch that failed entirely is an error; otherwise every item's result is listed."""
            data = {"results": outcome.results}
            if outcome.status >= 400:
                first = next((r for r in outcome.results if "error" in r), None)
                return McpToolResult.error(f"{first['error']} ({first.get('code', 'error')})" if first else "The operation failed")
            return McpToolResult(text=_json(data), structured=data)

        async def fs_list(args: dict[str, Any], _: McpCallContext) -> McpToolResult:
            entries = [asdict(e) for e in await p.list(args["path"])]
            lines = [
                f"{e['name']}{'/' if e['type'] == 'directory' else ''}"
                + ("" if e["type"] == "directory" else f"  {e['size']} bytes")
                for e in entries
            ]
            return McpToolResult(text="\n".join(lines), structured={"path": args["path"], "entries": entries})

        async def fs_stat(args: dict[str, Any], _: McpCallContext) -> McpToolResult:
            info = asdict(await p.stat(args["path"]))
            return McpToolResult(text="\n".join(f"{k}: {v}" for k, v in info.items()), structured=info)

        async def fs_read(args: dict[str, Any], _: McpCallContext) -> McpToolResult:
            path = args["path"]
            max_bytes = args.get("maxBytes")
            max_bytes = DEFAULT_MAX_BYTES if max_bytes is None else int(max_bytes)
            if max_bytes < 1:
                return McpToolResult.error("maxBytes must be at least 1")
            info = await p.stat(path)
            if info.type == "directory":
                return McpToolResult.error(f"Is a directory: {path}")
            data = bytearray()
            stream = await p.get_download_stream(path)
            async for chunk in stream:
                data.extend(chunk)
                if len(data) > max_bytes:
                    break
            total = max(info.size, len(data))
            truncated = total > max_bytes
            head = bytes(data[:max_bytes])
            decoder = codecs.getincrementaldecoder("utf-8")("strict")
            try:
                # final=False when truncated: a multi-byte character cut at
                # the limit is dropped instead of failing the decode.
                text = decoder.decode(head, final=not truncated)
            except UnicodeDecodeError:
                return McpToolResult.error(f"binary file, {total} bytes")
            if "\x00" in text:
                return McpToolResult.error(f"binary file, {total} bytes")
            if truncated:
                text += f"\n[truncated: {len(head)} of {total} bytes]"
            return McpToolResult(text=text)

        async def fs_write(args: dict[str, Any], _: McpCallContext) -> McpToolResult:
            content = args["content"]
            if_match = args.get("ifMatch")
            create_only = bool(args.get("createOnly"))
            if if_match is not None and create_only:
                return McpToolResult.error("ifMatch and createOnly cannot be used together")
            # No precondition: overwrite, as before
            condition = WritePrecondition(
                if_match=if_match, if_none_match="*" if create_only else None,
                unconditional=if_match is None and not create_only,
            )
            try:
                result = await service.write(args["path"], content.encode("utf-8"), condition)
            except Exception as err:  # noqa: BLE001
                return failure(err)
            return McpToolResult(text=f"Wrote {len(content.encode('utf-8'))} bytes to {args['path']}", structured=result)

        async def fs_rename(args: dict[str, Any], _: McpCallContext) -> McpToolResult:
            try:
                result = await service.rename(args["path"], args["name"])
            except Exception as err:  # noqa: BLE001
                return failure(err)
            return McpToolResult(text=f"Renamed to {result['path']}", structured=result)

        async def fs_move(args: dict[str, Any], _: McpCallContext) -> McpToolResult:
            try:
                return batch(await service.move(args.get("from"), args.get("to"), bool(args.get("overwrite"))))
            except Exception as err:  # noqa: BLE001
                return failure(err)

        async def fs_copy(args: dict[str, Any], _: McpCallContext) -> McpToolResult:
            try:
                return batch(await service.copy(args.get("from"), args.get("to"), bool(args.get("overwrite"))))
            except Exception as err:  # noqa: BLE001
                return failure(err)

        async def fs_search(args: dict[str, Any], _: McpCallContext) -> McpToolResult:
            try:
                items, truncated = await service.search(args["path"], args.get("q"))
            except Exception as err:  # noqa: BLE001
                return failure(err)
            limit = args.get("limit")
            if isinstance(limit, int) and limit > 0:
                items = items[:limit]
            data = {"items": items, "total": len(items), "truncated": truncated}
            return McpToolResult(text="\n".join(i["path"] for i in items) or "No match", structured=data)

        async def fs_usage(args: dict[str, Any], context: McpCallContext) -> McpToolResult:
            try:
                from qodalis_server_filesystem import usage_caller

                usage_caller.set(context.auth)
                data = await service.usages(args.get("paths"))
            except Exception as err:  # noqa: BLE001
                return failure(err)
            return McpToolResult(text=_json(data), structured=data)

        async def fs_mkdir(args: dict[str, Any], _: McpCallContext) -> McpToolResult:
            await p.mkdir(args["path"], recursive=True)
            return McpToolResult(text=f"Created {args['path']}")

        async def fs_delete(args: dict[str, Any], _: McpCallContext) -> McpToolResult:
            try:
                await service.remove(args["path"], recursive=bool(args.get("recursive", False)), force=bool(args.get("force")))
            except Exception as err:  # noqa: BLE001
                return failure(err)
            return McpToolResult(text=f"Deleted {args['path']}")

        path_only = object_schema({"path": _PATH}, ["path"])
        return [
            McpTool("fs_list", "List a directory", path_only, _guard(fs_list), ["files:read"], dict(READ_ONLY)),
            McpTool("fs_stat", "File or directory metadata", path_only, _guard(fs_stat), ["files:read"], dict(READ_ONLY)),
            McpTool(
                "fs_read",
                "Read a UTF-8 text file (binary files are refused)",
                object_schema({
                    "path": _PATH,
                    "maxBytes": {
                        "type": "integer", "default": DEFAULT_MAX_BYTES,
                        "description": "Maximum number of bytes to read (at least 1)",
                    },
                }, ["path"]),
                _guard(fs_read), ["files:read"], dict(READ_ONLY),
            ),
            McpTool(
                "fs_write",
                "Create or overwrite a text file; answers the new etag",
                object_schema({
                    "path": _PATH,
                    "content": {"type": "string", "description": "File content (UTF-8)"},
                    "ifMatch": {"type": "string", "description": "Write only when the file still has this etag (otherwise a conflict)"},
                    "createOnly": {"type": "boolean", "default": False, "description": "Write only when the file does not exist"},
                }, ["path", "content"]),
                _guard(fs_write), ["files:write"], dict(DESTRUCTIVE),
            ),
            McpTool("fs_mkdir", "Create a directory (with missing parents)", path_only, _guard(fs_mkdir), ["files:write"]),
            McpTool(
                "fs_delete",
                "Delete a file or directory",
                object_schema({
                    "path": _PATH,
                    "recursive": {"type": "boolean", "default": False,
                                  "description": "Delete a non-empty directory with its content"},
                    "force": {"type": "boolean", "default": False, "description": "Delete even when other parts of the server use the file"},
                }, ["path"]),
                _guard(fs_delete), ["files:write"], dict(DESTRUCTIVE),
            ),
            McpTool(
                "fs_rename", "Rename a file or directory in its folder",
                object_schema({"path": _PATH, "name": {"type": "string", "description": "The new name"}}, ["path", "name"]),
                _guard(fs_rename), ["files:write"],
            ),
            McpTool(
                "fs_move", "Move files or directories into a folder",
                object_schema({
                    "from": {"type": "array", "items": {"type": "string"}, "description": "Paths to move"},
                    "to": {"type": "string", "description": "Destination folder"},
                    "overwrite": {"type": "boolean", "default": False},
                }, ["from", "to"]),
                _guard(fs_move), ["files:write"], classify=_overwrite_class,
            ),
            McpTool(
                "fs_copy", "Copy files or directories into a folder (a name clash gets (2), (3), ...)",
                object_schema({
                    "from": {"type": "array", "items": {"type": "string"}, "description": "Paths to copy"},
                    "to": {"type": "string", "description": "Destination folder"},
                    "overwrite": {"type": "boolean", "default": False},
                }, ["from", "to"]),
                _guard(fs_copy), ["files:write"], classify=_overwrite_class,
            ),
            McpTool(
                "fs_search", "Find files and folders by part of their name below a folder",
                object_schema({
                    "path": _PATH, "q": {"type": "string", "description": "Part of the name"},
                    "limit": {"type": "integer", "description": "Most results to answer"},
                }, ["path", "q"]),
                _guard(fs_search), ["files:read"], dict(READ_ONLY),
            ),
            McpTool(
                "fs_usage", "Where files are used by other parts of the server",
                object_schema({"paths": {"type": "array", "items": {"type": "string"}}}, ["paths"]),
                _guard(fs_usage), ["files:read"], dict(READ_ONLY),
            ),
        ]


# ---------------------------------------------------------------------------
# Data explorer
# ---------------------------------------------------------------------------


def _camel(name: str) -> str:
    parts = name.split("_")
    return parts[0] + "".join(w.capitalize() for w in parts[1:])


def _camel_keys(obj: Any, depth: int = 0, max_depth: int = 2) -> Any:
    """Same key conversion as the data-explorer HTTP API (row data kept)."""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            key = _camel(k) if depth < max_depth else k
            out[key] = v if key == "rows" else _camel_keys(v, depth + 1, max_depth)
        return out
    if isinstance(obj, list):
        return [_camel_keys(item, depth, max_depth) for item in obj]
    return obj


def _plain(value: Any) -> Any:
    return getattr(value, "value", value)


def __getattr__(name: str) -> Any:
    """``DataExplorerMcpToolProvider`` lives in its own module, loaded on first use: it needs the data explorer package, which is optional."""
    if name == "DataExplorerMcpToolProvider":
        from .data_explorer_tools import DataExplorerMcpToolProvider

        return DataExplorerMcpToolProvider
    raise AttributeError(name)
