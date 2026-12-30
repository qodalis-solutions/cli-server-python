"""The flow steps ``filesystem.read`` and ``filesystem.write``, shared with the flows plugin as the service ``flows.steps:filesystem``: they go through the
server's file storage, so its own path rules (allowed folders, read-only storage) apply as for the API."""

from __future__ import annotations

import base64
from typing import Any

from qodalis_server_abstractions import FlowStepError, FlowStepPort, FlowStepType, has_qd_permission

from .errors import FileStorageNotFoundError, FileStoragePermissionError

__all__ = ["MAX_READ_BYTES", "MAX_WRITE_BYTES", "create_filesystem_flow_steps"]

#: The most a ``filesystem.read`` returns.
MAX_READ_BYTES = 1024 * 1024
#: The most a ``filesystem.write`` writes.
MAX_WRITE_BYTES = 10 * 1024 * 1024


def _encoding(value: Any) -> str:
    if value in (None, "", "utf8"):
        return "utf8"
    if value == "base64":
        return "base64"
    raise FlowStepError("config_error", "encoding must be utf8 or base64")


def _needs(ctx: Any, permission: str) -> None:
    if not has_qd_permission(ctx.caller.permissions, permission):
        raise FlowStepError("permission_denied", f"needs {permission}")


def _failure(err: BaseException) -> FlowStepError:
    message = str(err)
    if isinstance(err, FileStoragePermissionError) or "access denied" in message.lower() or "read-only" in message.lower() or "read only" in message.lower():
        return FlowStepError("permission_denied", message)
    if isinstance(err, (FileStorageNotFoundError, FileNotFoundError)) or "not found" in message.lower():
        return FlowStepError("step_error", message, {"code": "not_found"})
    return FlowStepError("step_error", message)


def create_filesystem_flow_steps(storage: Any, writer: Any = None) -> list[FlowStepType]:
    async def read(ctx: Any) -> Any:
        _needs(ctx, "files:read")
        path = str(ctx.config.get("path") or "")
        encoding = _encoding(ctx.config.get("encoding"))
        try:
            stat = await storage.stat(path)
            if stat.type == "directory":
                raise FlowStepError("config_error", f"{path} is a directory")
            if stat.size > MAX_READ_BYTES:
                raise FlowStepError("step_error", f"the file is {stat.size} bytes: at most {MAX_READ_BYTES} can be read")
            chunks: list[bytes] = []
            async for chunk in storage.get_download_stream(path):
                chunks.append(chunk if isinstance(chunk, bytes) else bytes(chunk))
            data = b"".join(chunks)
            content = base64.b64encode(data).decode("ascii") if encoding == "base64" else data.decode("utf-8", errors="replace")
            return FlowStepPort(port="out", output={"content": content, "size": len(data)})
        except FlowStepError:
            raise
        except Exception as err:  # noqa: BLE001
            raise _failure(err) from None

    async def write(ctx: Any) -> Any:
        _needs(ctx, "files:write")
        path = str(ctx.config.get("path") or "")
        encoding = _encoding(ctx.config.get("encoding"))
        text = str(ctx.config.get("content") if ctx.config.get("content") is not None else "")
        try:
            data = base64.b64decode(text) if encoding == "base64" else text.encode("utf-8")
        except ValueError:
            raise FlowStepError("config_error", "the content is not valid base64") from None
        if len(data) > MAX_WRITE_BYTES:
            raise FlowStepError("config_error", f"at most {MAX_WRITE_BYTES} bytes can be written")
        try:
            if ctx.config.get("overwrite") is not True and await storage.exists(path):
                raise FlowStepError("step_error", f"{path} exists (set overwrite to replace it)", {"code": "exists"})
            service = writer() if callable(writer) else None
            if service is not None:
                # Through the file service: name rules, canonical paths, usage hooks (``writer`` is the host's file service)
                from qodalis_server.filesystem.file_service import WritePrecondition

                await service.write(path, data, WritePrecondition(unconditional=True))
            else:
                await storage.write_file(path, data)
            return FlowStepPort(port="out", output={"size": len(data)})
        except FlowStepError:
            raise
        except Exception as err:  # noqa: BLE001
            raise _failure(err) from None

    return [
        FlowStepType(
            type="filesystem.read", title="Read a file", group="Files", icon="📄",
            description="Reads a file of the server's file storage (at most 1 MB). The storage's own path rules apply.", ports=["out"], required_permissions=["files:read"],
            config_schema={"type": "object", "properties": {"path": {"type": "string", "title": "Path"},
                                                            "encoding": {"type": "string", "title": "Encoding", "enum": ["utf8", "base64"], "default": "utf8", "description": "base64 for binary files"}},
                           "required": ["path"]},
            output_schema={"type": "object", "properties": {"content": {"type": "string"}, "size": {"type": "integer"}}}, execute=read),
        FlowStepType(
            type="filesystem.write", title="Write a file", group="Files", icon="💾",
            description="Writes a file of the server's file storage; an existing file is kept unless `overwrite` is on. The storage's own path rules apply.", ports=["out"], required_permissions=["files:write"],
            config_schema={"type": "object", "properties": {"path": {"type": "string", "title": "Path"}, "content": {"type": "string", "title": "Content", "format": "multiline"},
                                                            "encoding": {"type": "string", "title": "Encoding", "enum": ["utf8", "base64"], "default": "utf8",
                                                                         "description": "base64 when the content is binary data written as text"},
                                                            "overwrite": {"type": "boolean", "title": "Overwrite", "default": False}}, "required": ["path", "content"]},
            output_schema={"type": "object", "properties": {"size": {"type": "integer"}}}, execute=write),
    ]
