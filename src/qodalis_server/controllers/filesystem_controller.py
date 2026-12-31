"""The filesystem HTTP API (``/api/qd/fs``).  The logic is the :class:`FileService`'s (shared with the MCP tools and the flow
steps); this module is the HTTP of it: parameters, headers, streaming and the answers' shape (CONTRACT.md of the Node server)."""

from __future__ import annotations

import json
import logging
from typing import Any, AsyncIterator, Awaitable, Callable, Union

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.requests import ClientDisconnect, Request

from qodalis_server_filesystem import FileStorageNotFoundError, IFileStorageProvider, entry_dict, mime_of, open_stream, usage_caller

from ..filesystem.download_tickets import DownloadTickets
from ..filesystem.file_service import FileService, UploadFile, WritePrecondition, read_list_query
from ..filesystem.filesystem_options import FileSystemApiOptions
from ..filesystem.filesystem_path_validator import FileSystemPathValidator
from ..filesystem.fs_errors import FsApiError, describe_error
from ..filesystem.http_helpers import (
    attachment_header,
    content_type_of,
    etag_list,
    etag_matches,
    inline_headers_for,
    parse_range,
)
from ..filesystem.paths import base_name_of
from ..filesystem.temp_uploads import TempUpload, parse_upload, read_spooled, spool_body
from ..paging import parse_page, parse_page_required, slice_page

logger = logging.getLogger("qodalis_server.filesystem")

#: Bodies up to this size are held in memory (and use a storage's native condition); larger ones are spooled and streamed.
IN_MEMORY_WRITE_BYTES = 8 * 1024 * 1024
#: The longest JSON body of the routes that take one (``mkdir``, ``move``, ...).
JSON_BODY_LIMIT = 2 * 1024 * 1024

#: Writes an audit entry for a change made through the filesystem API (the caller is read from the request).
FsAudit = Callable[[Request, str, str], Awaitable[None]]


def _fail(op: str, err: BaseException) -> JSONResponse:
    """Any error of the services as ``{ error, code, ...extra }`` with its status."""
    status, code, message, extra = describe_error(err)
    if status >= 500:
        logger.error("Failed to %s: %s", op, message, exc_info=err)
    else:
        logger.warning("Failed to %s: %s", op, message)
    return JSONResponse({"error": message, "code": code, **extra}, status_code=status)


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value != "" else None


def _flag(value: Any, fallback: bool) -> bool:
    if value is None or value == "":
        return fallback
    return value in ("1", "true", True)


def _need(value: str | None, field: str, query: bool = True) -> str:
    if not value:
        where = "query parameter" if query else "field"
        raise FsApiError(400, "invalid_request", f"Missing required {where}: {field}", {"field": field})
    return value


async def _json_body(request: Request) -> dict[str, Any]:
    """The JSON object of the request body (``{}`` when there is none); 400 ``invalid_request`` when it is not valid."""
    chunks: list[bytes] = []
    size = 0
    try:
        async for chunk in request.stream():
            size += len(chunk)
            if size > JSON_BODY_LIMIT:
                raise FsApiError(413, "too_large", "The request body is too large", {"limit": JSON_BODY_LIMIT})
            chunks.append(chunk)
    except ClientDisconnect:
        raise FsApiError(400, "invalid_request", "The request was aborted") from None
    raw = b"".join(chunks)
    if not raw.strip():
        return {}
    try:
        body = json.loads(raw)
    except ValueError:
        raise FsApiError(400, "invalid_request", "The request body is not valid") from None
    if not isinstance(body, dict):
        raise FsApiError(400, "invalid_request", "The request body must be a JSON object")
    return body


def _worked(results: list[dict[str, Any]], field: str = "path") -> list[str]:
    return [str(r.get(field) or r["from"]) for r in results if "error" not in r]


def _closing(stream: Any) -> AsyncIterator[bytes]:
    """The stream as a response body that closes the source when the client goes away."""

    async def generate() -> AsyncIterator[bytes]:
        try:
            async for chunk in stream:
                yield chunk
        finally:
            close = getattr(stream, "aclose", None)
            if close is not None:
                await close()

    return generate()


def create_filesystem_router(
    provider_or_validator: Union[IFileStorageProvider, FileSystemPathValidator],
    max_upload_bytes: Any = None,
    *,
    options: FileSystemApiOptions | None = None,
    service: FileService | None = None,
    tickets: DownloadTickets | None = None,
    audit: FsAudit | None = None,
) -> APIRouter:
    """Create a FastAPI router exposing the filesystem operations of a storage.

    Accepts an :class:`IFileStorageProvider` or a :class:`FileSystemPathValidator` (legacy: its folders become an OS storage).
    ``options`` are the live limits (read per request, the ``filesystem`` config provider changes them); ``max_upload_bytes`` (a
    number, or an object with that attribute, as before) is kept for older callers.  ``service`` is the :class:`FileService` of
    the host when it made one; ``tickets`` serve ``POST /ticket``; ``audit`` writes the audit entry of each change."""
    if isinstance(provider_or_validator, FileSystemPathValidator):
        from qodalis_server_filesystem.providers.os_provider import OsFileStorageProvider, OsProviderOptions

        provider: Any = OsFileStorageProvider(OsProviderOptions(allowed_paths=provider_or_validator.allowed_paths))
    else:
        provider = provider_or_validator
    if options is None:
        options = service.options if service is not None else FileSystemApiOptions()
        if isinstance(max_upload_bytes, FileSystemApiOptions):
            options = max_upload_bytes
        elif isinstance(max_upload_bytes, int) and not isinstance(max_upload_bytes, bool):
            options.max_upload_bytes = max_upload_bytes
        elif callable(max_upload_bytes):
            options.max_upload_bytes = max_upload_bytes()
    if not isinstance(options.max_upload_bytes, (int, float)) or options.max_upload_bytes <= 0:
        raise ValueError(f"max_upload_bytes must be a positive number of bytes (got {options.max_upload_bytes})")
    files = service or FileService(provider, options)

    async def bind_usage_caller(request: Request) -> None:
        """The caller of the request, for the usage providers (what a file is used by is shown by what the caller may read)."""
        from ..security import get_auth_context

        usage_caller.set(get_auth_context(request))

    router = APIRouter(dependencies=[Depends(bind_usage_caller)])

    async def record(request: Request, event: str, details: str) -> None:
        """One audit entry per route call that changed something; never carries file content or a ticket."""
        if audit is None:
            return
        try:
            await audit(request, event, details if len(details) <= 500 else f"{details[:497]}...")
        except Exception as err:  # noqa: BLE001
            logger.warning("Audit of %s failed: %s", event, err)

    @router.get("/roots")
    async def roots() -> Response:
        try:
            return JSONResponse({"items": [r.__dict__ for r in await files.roots()]})
        except Exception as err:  # noqa: BLE001
            return _fail("roots", err)

    @router.get("/ls")
    async def ls(request: Request) -> Response:
        try:
            query = request.query_params
            path = _need(_text(query.get("path")), "path")
            paging = parse_page(query)
            list_query = read_list_query(query)
            # Without ``page`` the answer is the one of before: every entry (dot names included) unless a filter or an order is asked for
            entries = await files.list(path, list_query, hidden_default=paging is None, order=paging is not None)
            rows = [entry_dict(e) for e in entries]
            if paging is None:
                return JSONResponse({"entries": rows})
            return JSONResponse(slice_page(rows, *paging))
        except Exception as err:  # noqa: BLE001
            return _fail("ls", err)

    @router.get("/cat")
    async def cat(request: Request) -> Response:
        try:
            path = _need(_text(request.query_params.get("path")), "path")
            content, etag = await files.cat(path)
            return JSONResponse({"content": content}, headers={"ETag": f'"{etag}"'})
        except Exception as err:  # noqa: BLE001
            return _fail("cat", err)

    @router.get("/stat")
    async def stat(request: Request) -> Response:
        try:
            path = _need(_text(request.query_params.get("path")), "path")
            info = await files.stat(path)
            return JSONResponse(entry_dict(info), headers={"ETag": f'"{info.etag}"'} if info.etag else None)
        except Exception as err:  # noqa: BLE001
            return _fail("stat", err)

    @router.put("/write")
    async def write(request: Request) -> Response:
        temp = TempUpload()
        try:
            path = _need(_text(request.query_params.get("path")), "path")
            limit = files.max_upload_bytes

            def tag(name: str) -> str | None:
                found = etag_list(request.headers.get(name))
                if len(found) > 1:
                    raise FsApiError(400, "invalid_request", f"{name} takes one value", {"field": name})
                return found[0] if found else None

            precondition = WritePrecondition(if_match=tag("if-match"), if_none_match=tag("if-none-match"))
            if request.headers.get("content-type", "").lower().startswith("application/json"):
                # A JSON body is held as text twice: at most what a text file may be
                json_limit = min(limit, files.max_text_bytes)
                declared = request.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > json_limit:
                    raise FsApiError(413, "too_large", f"File too large: the upload limit is {json_limit} bytes", {"limit": json_limit})
                chunks: list[bytes] = []
                size = 0
                try:
                    async for chunk in request.stream():
                        size += len(chunk)
                        if size > json_limit:
                            raise FsApiError(413, "too_large", f"File too large: the upload limit is {json_limit} bytes", {"limit": json_limit})
                        chunks.append(chunk)
                except ClientDisconnect:
                    raise FsApiError(400, "invalid_request", "The request was aborted") from None
                try:
                    body = json.loads(b"".join(chunks) or b"null")
                except ValueError:
                    raise FsApiError(400, "invalid_request", "The request body is not valid") from None
                content = body.get("content") if isinstance(body, dict) else None
                if not isinstance(content, str):
                    raise FsApiError(400, "invalid_request", "Missing required field: content", {"field": "content"})
                result = await files.write(path, content.encode("utf-8"), precondition)
            else:
                declared = request.headers.get("content-length")
                if declared and declared.isdigit() and int(declared) > limit:
                    raise FsApiError(413, "too_large", f"File too large: the upload limit is {limit} bytes", {"limit": limit})
                # Checked before the body is read, so a refused request does not upload
                if precondition.if_match is None and precondition.if_none_match is None:
                    raise FsApiError(428, "precondition_required", "Send If-Match with the etag you read, or If-None-Match: * to create a file")
                spooled = await spool_body(request, temp, limit)
                if spooled.size <= IN_MEMORY_WRITE_BYTES:
                    with open(spooled.path, "rb") as handle:
                        data = handle.read()
                    result = await files.write(path, data, precondition)
                else:
                    result = await files.write_streamed(path, spooled.size, lambda: read_spooled(spooled.path), precondition)
            await record(request, "fs.write", f"{path} ({result['size']} bytes)")
            return JSONResponse(result, headers={"ETag": f'"{result["etag"]}"'})
        except Exception as err:  # noqa: BLE001
            return _fail("write", err)
        finally:
            # The temporary files are gone before the caller hears back
            await temp.dispose()

    @router.api_route("/download", methods=["GET", "HEAD"])
    async def download(request: Request) -> Response:
        try:
            query = request.query_params
            path = _need(_text(query.get("path")), "path")
            ticketed = bool(_text(query.get("ticket")))
            inline = query.get("inline") == "1"
            attachment = query.get("attachment") == "1"
            # A ticket says how the file is delivered: exactly one of inline=1 or attachment=1 (before any file access)
            if ticketed and inline == attachment:
                raise FsApiError(400, "invalid_request", "A download ticket needs exactly one of inline=1 or attachment=1")
            info = await files.stat_file(path)
            etag = info.etag or ""
            quoted = f'"{etag}"'
            last_modified = _http_date(info.modified)
            filename = base_name_of(path) or "download"
            mime = info.mime or mime_of(filename)
            headers = {"ETag": quoted, "Accept-Ranges": "bytes", "Content-Type": content_type_of(mime)}
            if last_modified:
                headers["Last-Modified"] = last_modified
            # ``attachment=1`` forces a download even when ``inline=1`` is also sent on a signed-in request
            if inline and not attachment:
                headers.update(inline_headers_for(mime))
            else:
                headers["Content-Disposition"] = attachment_header(filename)
            # Loaded through a ticket URL (an <img>, <video>, PDF viewer, a plain link): cacheable for the ticket's life, never leaks the URL
            if ticketed:
                headers["Cache-Control"] = "private, max-age=300"
                headers["Referrer-Policy"] = "no-referrer"
            none_match = request.headers.get("if-none-match")
            if none_match is not None and etag_matches(none_match, etag):
                return Response(status_code=304, headers=headers)
            range_header = request.headers.get("range")
            if_range = request.headers.get("if-range")
            # If-Range: the range applies only while the file is the one the caller has (a strong etag, or the exact Last-Modified)
            if range_header is not None and if_range is not None and if_range != quoted and if_range != last_modified:
                range_header = None
            parsed = parse_range(range_header, info.size)
            if parsed.kind == "unsatisfiable":
                return JSONResponse(
                    {"error": "Range not satisfiable", "code": "range_not_satisfiable"}, status_code=416,
                    headers={"Content-Range": f"bytes */{info.size}"},
                )
            if parsed.kind == "range":
                status = 206
                headers["Content-Range"] = f"bytes {parsed.start}-{parsed.end}/{info.size}"
                headers["Content-Length"] = str(parsed.end - parsed.start + 1)
            else:
                status = 200
                headers["Content-Length"] = str(info.size)
            if request.method == "HEAD":
                return Response(status_code=status, headers=headers)
            if parsed.kind == "range":
                stream = files.ops.read_range(path, parsed.start, parsed.end)
            else:
                stream = await open_stream(files.provider, path)
            return StreamingResponse(_closing(stream), status_code=status, headers=headers)
        except Exception as err:  # noqa: BLE001
            return _fail("download", err)

    @router.post("/upload")
    async def upload(request: Request) -> Response:
        # Files are spooled here while they arrive (limits enforced on the stream) and always removed, aborted or not
        temp = TempUpload()
        try:
            limit = files.max_upload_bytes
            total = files.max_upload_total_bytes
            declared = request.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > total + 1024 * 1024:
                raise FsApiError(413, "too_large", f"The upload is larger than {total} bytes", {"limit": total})
            parsed = await parse_upload(request, temp, file_limit=limit, total_limit=total, max_files=files.max_upload_files)
            target = _text(parsed.first("path")) or _text(request.query_params.get("path"))
            logger.debug("upload path=%s files=%d", target, len(parsed.files))
            if not target:
                raise FsApiError(400, "invalid_request", "Missing required field: path", {"field": "path"})
            if not parsed.files:
                raise FsApiError(400, "invalid_request", "Missing required file upload")
            conflict = _text(parsed.first("conflict")) or _text(request.query_params.get("conflict"))
            relative = parsed.fields.get("relativePath") or request.query_params.getlist("relativePath")
            parts = parsed.files
            if conflict is None and not relative and len(parts) == 1:
                # the form of before: ``path`` is the file's own path
                single = await files.upload_at(target, parts[0].size, lambda: read_spooled(parts[0].path))
                await record(request, "fs.upload", f"{target} ({parts[0].size} bytes)")
                return JSONResponse(single)
            if conflict is not None and conflict not in ("fail", "replace", "rename"):
                raise FsApiError(400, "invalid_request", "conflict must be one of fail, replace, rename", {"field": "conflict"})
            if relative and len(relative) != len(parts):
                raise FsApiError(
                    400, "invalid_request", "relativePath must be given once for every file, in the order of the files",
                    {"field": "relativePath"},
                )
            uploads = [
                UploadFile(
                    name=p.filename, relative_path=relative[i] if relative else None, size=p.size,
                    stream=(lambda path=p.path: read_spooled(path)),
                )
                for i, p in enumerate(parts)
            ]
            outcome = await files.upload(target, uploads, conflict or "fail")
            stored = _worked(outcome.results)
            if stored:
                await record(request, "fs.upload", f"{len(stored)} of {len(outcome.results)} files into {target}: {', '.join(stored)}")
            return JSONResponse({"results": outcome.results}, status_code=outcome.status)
        except Exception as err:  # noqa: BLE001
            return _fail("upload", err)
        finally:
            await temp.dispose()

    @router.post("/mkdir")
    async def mkdir(request: Request) -> Response:
        try:
            body = await _json_body(request)
            path = _need(_text(body.get("path")), "path", query=False)
            await files.mkdir(path)
            await record(request, "fs.mkdir", path)
            return JSONResponse({"path": path})
        except Exception as err:  # noqa: BLE001
            return _fail("mkdir", err)

    @router.post("/rename")
    async def rename(request: Request) -> Response:
        try:
            body = await _json_body(request)
            path = _need(_text(body.get("path")), "path", query=False)
            if not isinstance(body.get("name"), str):
                raise FsApiError(400, "invalid_request", "Missing required field: name", {"field": "name"})
            renamed = await files.rename(path, body["name"])
            await record(request, "fs.rename", f"{path} -> {renamed['path']}")
            return JSONResponse(renamed)
        except Exception as err:  # noqa: BLE001
            return _fail("rename", err)

    @router.post("/move")
    async def move(request: Request) -> Response:
        try:
            body = await _json_body(request)
            outcome = await files.move(body.get("from"), body.get("to"), _flag(body.get("overwrite"), False))
            done = _worked(outcome.results)
            if done:
                await record(request, "fs.move", f"{len(done)} of {len(outcome.results)} into {body.get('to')}: {', '.join(_worked(outcome.results, 'from'))}")
            return JSONResponse({"results": outcome.results}, status_code=outcome.status)
        except Exception as err:  # noqa: BLE001
            return _fail("move", err)

    @router.post("/copy")
    async def copy(request: Request) -> Response:
        try:
            body = await _json_body(request)
            outcome = await files.copy(body.get("from"), body.get("to"), _flag(body.get("overwrite"), False))
            done = _worked(outcome.results)
            if done:
                await record(request, "fs.copy", f"{len(done)} of {len(outcome.results)} into {body.get('to')}: {', '.join(_worked(outcome.results, 'from'))}")
            return JSONResponse({"results": outcome.results}, status_code=outcome.status)
        except Exception as err:  # noqa: BLE001
            return _fail("copy", err)

    @router.post("/zip")
    async def zip_route(request: Request) -> Response:
        try:
            body = await _json_body(request)
            plan = await files.plan_zip(body.get("paths"), body.get("name"))
            return StreamingResponse(
                _closing(files.zip(plan)), media_type="application/zip",
                headers={"Content-Disposition": attachment_header(plan.name), "Cache-Control": "no-store"},
            )
        except Exception as err:  # noqa: BLE001
            return _fail("zip", err)

    @router.get("/search")
    async def search(request: Request) -> Response:
        try:
            query = request.query_params
            root = _need(_text(query.get("path")), "path")
            page, size = parse_page_required(query)
            items, truncated = await files.search(root, query.get("q"))
            return JSONResponse({**slice_page(items, page, size), "truncated": truncated})
        except Exception as err:  # noqa: BLE001
            return _fail("search", err)

    @router.post("/ticket")
    async def ticket(request: Request) -> Response:
        try:
            if tickets is None:
                return JSONResponse({"ticket": "", "expiresIn": 0})
            from ..security import get_auth_context

            return JSONResponse(await tickets.issue(get_auth_context(request)))
        except Exception as err:  # noqa: BLE001
            return _fail("ticket", err)

    @router.post("/usage")
    async def usage(request: Request) -> Response:
        try:
            body = await _json_body(request)
            return JSONResponse(await files.usages(body.get("paths")))
        except Exception as err:  # noqa: BLE001
            return _fail("usage", err)

    @router.delete("/rm")
    async def rm(request: Request) -> Response:
        try:
            query = request.query_params
            path = _need(_text(query.get("path")), "path")
            result = await files.remove(path, recursive=_flag(query.get("recursive"), True), force=_flag(query.get("force"), False))
            await record(request, "fs.delete", path)
            return JSONResponse({"deleted": path, **({"warning": result["warning"]} if result.get("warning") else {})})
        except Exception as err:  # noqa: BLE001
            return _fail("rm", err)

    @router.post("/rm")
    async def rm_many(request: Request) -> Response:
        try:
            body = await _json_body(request)
            outcome = await files.remove_many(
                body.get("paths"), recursive=_flag(body.get("recursive"), True), force=_flag(body.get("force"), False),
            )
            removed = _worked(outcome.results, "from")
            if removed:
                await record(request, "fs.delete", f"{len(removed)} of {len(outcome.results)}: {', '.join(removed)}")
            return JSONResponse({"results": outcome.results}, status_code=outcome.status)
        except Exception as err:  # noqa: BLE001
            return _fail("rm", err)

    return router


def _http_date(modified: str) -> str | None:
    """The HTTP date (``Last-Modified``) of an ISO time, ``None`` when it cannot be read."""
    from datetime import datetime, timezone
    from email.utils import format_datetime

    try:
        parsed = datetime.fromisoformat(modified.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return format_datetime(parsed.astimezone(timezone.utc), usegmt=True)
