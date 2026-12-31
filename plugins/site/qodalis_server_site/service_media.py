"""The site service's media, redirects and public form posts (the Node plugin's ``service.ts``, sections ``media``,
``redirects`` and ``public form posts``).  A mixin of :class:`qodalis_server_site.service.SiteService`.

Cross-mixin: ``media_usage`` (parts mixin).  The rest comes from :class:`SiteServiceBase`."""

from __future__ import annotations

import asyncio
import hashlib
import math
import re
from datetime import date, timedelta
from typing import Any, AsyncIterator, Optional

from . import inputs as v
from urllib.parse import quote

from .inputs import JS_WS
from .media_files import base_name, error_kind, file_error_info, normalize_file_path
from .media_type import MAX_FONT_BYTES, MEDIA_TYPES, SVG, UNLINKED_MEDIA_FOLDER, WOFF2, media_url, safe_file_name, sniff_media_type
from .svg_check import svg_problem
from .slug import slugify
from qodalis_server_abstractions.client_address import ip_key, ip_wide_key
from qodalis_server.filesystem.file_service import UploadFile

from .model import LIMITS, SiteError, SitePermissions, SITE_PUBLIC_PREFIX, StoreConflictError, new_id, to_iso
from .service_base import BLOCK_ID, BUILD_PATH, ID_PATTERN, SITE_IP_HASH_PREFIX, SiteCaller, actor_name

Json = dict[str, Any]

_TRUE_WORDS = ("on", "true", "1", "yes")
#: A file that starts like text (an optional byte order mark and white space, then ``<``): an SVG is decided by its root element, so it is read whole.
_TEXT_START = re.compile("(?:\xef\xbb\xbf)?[ \t\n\x0b\x0c\r\xa0]*<")
_EMAIL = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")
_TEL = re.compile(r"[0-9+()\-.\s]{3,40}")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}", re.ASCII)
#: What JavaScript's ``Number(text)`` accepts for a finite number (decimal, exponent, 0x/0o/0b).
_NUMBER = re.compile(r"[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?|0[xX][0-9a-fA-F]+|0[oO][0-7]+|0[bB][01]+", re.ASCII)


def _is_number(value: str) -> bool:
    if not _NUMBER.fullmatch(value):
        return False
    try:
        return math.isfinite(float(value)) if value[:2].lower() not in ("0x", "0o", "0b") else True
    except (ValueError, OverflowError):
        return False


def _is_date(value: str) -> bool:
    if not _DATE.fullmatch(value):
        return False
    try:
        date(int(value[0:4]), int(value[5:7]), int(value[8:10]))
        return True
    except ValueError:
        return False


def _checked(raw: Any) -> bool:
    return raw is True or (isinstance(raw, str) and raw.lower() in _TRUE_WORDS)


FILES_READ_PERMISSION = "files:read"
#: The addresses of the Console's Site page, for the usage a file shows.
SITE_CONSOLE_PREFIX = "/qd/modules/site"


#: The most posts one form takes per hour in total (like the press limiter's site limit); an option ``submissions_per_form_per_hour`` overrides it.
DEFAULT_FORM_PER_HOUR = 1000


class SiteMediaMixin:
    # ---------------------------------------------------------------- media (links to files of Files)

    def _file_service(self) -> Any:
        lookup = self.options.files  # type: ignore[attr-defined]
        return lookup() if lookup else None

    def _file_api(self) -> Any:
        files = self._file_service()
        if files is None:
            raise SiteError("the filesystem plugin is not loaded: the media of a site are files of Files", 503, None, "files_unavailable")
        return files

    def _file_error(self, err: BaseException, field: str = "path") -> BaseException:
        """A failure of the file service as a site error (a missing file is 404 ``not_found``, a path outside the roots 403 ``forbidden``);
        a rule of Files (a name, a read-only storage) is its own status and code; anything else is returned as it is."""
        kind = error_kind(err)
        if kind == "not_found":
            return SiteError("the file does not exist", 404, field, "not_found")
        if kind == "forbidden":
            return SiteError("the path is outside the folders Files serves", 403, field, "forbidden")
        if kind == "not_a_file":
            return SiteError("the path is not a file", 400, field, "not_a_file")
        info = file_error_info(err)
        if info and info[0] < 500:
            return SiteError(info[2], info[0], field, info[1])
        return err

    @staticmethod
    def _media_json(m: Json, status: str) -> Json:
        return {"id": m["id"], "siteId": m["siteId"], "path": m["path"], "name": m["fileName"], "mime": m["contentType"], "size": m["size"],
                "width": m["width"], "height": m["height"], "alt": m["alt"], "decorative": bool(m.get("decorative")), "etag": m["etag"], "status": status,
                "url": media_url(m), "createdAt": m["createdAt"], "createdBy": m["createdBy"]}

    @staticmethod
    def _check_svg(data: bytes, field: str) -> None:
        """An SVG with a script, an event handler, an external address or a ``foreignObject`` (``svg_problem``) is 400 ``unsafe_svg`` with that message."""
        problem = svg_problem(bytes(data).decode("utf-8", "replace"))
        if problem:
            raise SiteError(problem, 400, field, "unsafe_svg")

    async def _check_file(self, path: str, strict_svg: bool = True) -> Json:
        """The file at ``path`` as a site accepts it (type by its first bytes, size limits); a site error otherwise."""
        files = self._file_api()
        try:
            stat = await files.stat(path)
            if stat.type != "file":
                raise SiteError("the path is a folder", 400, "path", "not_a_file")
            if stat.size > self.max_upload_bytes:  # type: ignore[attr-defined]
                raise SiteError(f"the file is larger than {self.options.max_upload_mb:g} MB", 413, "path", "too_large")  # type: ignore[attr-defined]
            head = await files.read_bytes(path, 512)
            # An SVG is decided by its root element, which a long comment or doctype can push past the first bytes: a file that starts like text is
            # read whole (it is at most the upload limit)
            textual = _TEXT_START.match(bytes(head).decode("latin-1")) is not None
            data = await files.read_bytes(path, stat.size) if textual and stat.size > len(head) else head
            media_type = sniff_media_type(data)
            if not media_type:
                raise SiteError(f"the file is not one of: {', '.join(MEDIA_TYPES)}", 415, "path", "unsupported_type")
            if strict_svg and media_type is SVG:
                self._check_svg(data, "path")
            if media_type is WOFF2 and stat.size > MAX_FONT_BYTES:
                raise SiteError("a font is at most 2 MB", 413, "path", "too_large")
            return {"type": media_type, "size": stat.size, "etag": stat.etag or "", "name": stat.name or base_name(path)}
        except SiteError:
            raise
        except Exception as err:  # noqa: BLE001
            raise self._file_error(err) from err

    async def _refresh_link(self, m: Json) -> tuple[Json, str]:
        """``(link, status)`` of a link against the file now: ``missing`` (gone, a folder, outside the roots, no longer accepted, or the
        storage failing: nothing is changed), ``ok`` (same etag) or ``changed`` (the etag differs: the link is refreshed with the new etag,
        size and type; the dimensions stay only when size and type are the same)."""
        files = self._file_service()
        if files is None:
            return m, "missing"
        # A link of before the media lived in Files (migration step 6) has no file: Files is not asked about its placeholder path
        if m["path"].startswith(UNLINKED_MEDIA_FOLDER):
            return m, "missing"
        try:
            stat = await files.stat(m["path"])
            if stat.type != "file":
                return m, "missing"
            if (stat.etag or "") == m["etag"]:
                return m, "ok"
            # A file whose content changed is not refused when it is an SVG that no longer passes the check: it reads `changed`, and is served only sandboxed
            checked = await self._check_file(m["path"], False)
            same = checked["size"] == m["size"] and checked["type"].content_type == m["contentType"]
            patch = {"etag": checked["etag"], "size": checked["size"], "contentType": checked["type"].content_type,
                     "width": m["width"] if same else None, "height": m["height"] if same else None}
            await self.store.patch_media(m["id"], patch)  # type: ignore[attr-defined]
            return {**m, **patch}, "changed"
        except Exception as err:  # noqa: BLE001
            if not isinstance(err, SiteError) and error_kind(err) is None and file_error_info(err) is None:
                self._warn(f"site: reading the media file {m['path']} failed: {err}")  # type: ignore[attr-defined]
            return m, "missing"

    async def _refresh_links(self, media: list[Json]) -> list[tuple[Json, str]]:
        out: list[tuple[Json, str]] = []
        for i in range(0, len(media), 8):
            out.extend(await asyncio.gather(*(self._refresh_link(m) for m in media[i:i + 8])))
        return out

    async def usable_media(self, site_id: str) -> dict[str, Json]:
        """The links of a site whose file is there (``ok`` or ``changed``, refreshed), by id: what a document, the theme or the site fields may
        point at.  A missing file is an unknown id."""
        checked = await self._refresh_links(await self.store.all_media(site_id))  # type: ignore[attr-defined]
        return {m["id"]: m for m, status in checked if status != "missing"}

    async def list_media(self, site_id: str, query: Any) -> Json:
        await self.require_site(site_id)  # type: ignore[attr-defined]
        p = v.page_params(query)
        res = await self.store.list_media(site_id, v.query_string(query, "q"), p["skip"], p["size"])  # type: ignore[attr-defined]
        checked = await self._refresh_links(res["items"])
        return {"items": [self._media_json(m, status) for m, status in checked], "total": res["total"]}

    async def _require_media(self, media_id: str) -> Json:
        m = await self.store.get_media(media_id) if ID_PATTERN.fullmatch(media_id or "") else None  # type: ignore[attr-defined]
        if not m:
            raise SiteError("media not found", 404)
        return m

    async def get_media(self, media_id: str) -> Json:
        m, status = await self._refresh_link(await self._require_media(media_id))
        return self._media_json(m, status)

    @staticmethod
    def _read_alt(fields: Json) -> str:
        raw = fields.get("alt")
        alt = raw.replace("\x00", "").strip(JS_WS) if isinstance(raw, str) else ""
        if len(alt) > 500:
            raise SiteError("alt is longer than 500 characters", 400, "alt")
        return alt

    @staticmethod
    def _read_decorative(fields: Json, alt: str) -> Optional[bool]:
        """``decorative: true`` marks a picture the page needs no description for: its alt text must be empty (``decorative_with_alt`` otherwise).  Absent:
        None (an update leaves it as it is).  A multipart upload sends the text ``true`` or ``false``."""
        if "decorative" not in fields:
            return None
        raw = fields["decorative"]  # a JSON null is refused like any other value that is not a boolean
        value = True if raw == "true" else False if raw == "false" else raw
        if not isinstance(value, bool):
            raise SiteError("decorative must be true or false", 400, "decorative")
        if value and alt:
            raise SiteError("a decorative picture has no alt text: send an empty alt or leave it out", 400, "alt", "decorative_with_alt")
        return value

    @staticmethod
    def _read_dimension(fields: Json, name: str, media_type: Any) -> Optional[int]:
        raw = fields.get(name)
        if raw is None or raw == "" or not media_type.image:
            return None
        n: Optional[int] = None
        if isinstance(raw, bool):
            n = None
        elif isinstance(raw, int):
            n = raw
        elif isinstance(raw, float) and raw.is_integer():
            n = int(raw)
        elif isinstance(raw, str) and re.fullmatch(r"\d+", raw, re.ASCII):
            n = int(raw)
        if n is None or n < 1 or n > 20000:
            raise SiteError(f"{name} must be a whole number from 1 to 20000", 400, name)
        return n

    @staticmethod
    def _read_media_folder(body: Json) -> Optional[str]:
        """``mediaFolder`` of a site request: ``""`` (the default folder) or an absolute path of Files without ``..``; None when absent."""
        if "mediaFolder" not in body:
            return None
        raw = body["mediaFolder"]
        if raw is None:
            return ""
        value = v.text(body, "mediaFolder", LIMITS.MAX_PATH_LENGTH)
        if not value:
            return ""
        assert value is not None
        if not value.startswith(("/", "\\")):
            raise SiteError("mediaFolder must be an absolute path in Files, like /data/site-media", 400, "mediaFolder")
        if ".." in re.split(r"[\\/]", value):
            raise SiteError("mediaFolder must not contain ..", 400, "mediaFolder")
        return normalize_file_path(value)

    async def _media_folder_of(self, site: Json) -> str:
        """The folder uploads of the site go to: its ``mediaFolder``, else ``<first writable root>/site-media/<slug of the name>``."""
        if site.get("mediaFolder"):
            return site["mediaFolder"]
        root = next((r for r in await self._file_api().roots() if r.writable), None)
        if root is None:
            raise SiteError("Files has no writable folder: set the mediaFolder of the site or make a folder of Files writable", 409, "mediaFolder", "no_writable_root")
        return normalize_file_path(f"{root.path}/site-media/{slugify(site['name']) or site['id']}")

    async def link_media(self, site_id: str, body: Any, caller: SiteCaller) -> tuple[Json, bool]:
        """Links a file of Files to a site: ``{path, alt?, width?, height?}``.  The caller needs ``site:edit`` and ``files:read`` (403 before
        anything else); the path must be a file the site accepts.  Idempotent per ``(site, path)``.  Returns ``(item, created)``."""
        self.require(caller, SitePermissions.EDIT)  # type: ignore[attr-defined]
        self.require(caller, FILES_READ_PERMISSION)  # type: ignore[attr-defined]
        if not v.is_object(body):
            raise SiteError("the body must be a JSON object")
        site = await self.require_site(site_id)  # type: ignore[attr-defined]
        raw = v.text(body, "path", LIMITS.MAX_PATH_LENGTH, required=True)
        assert raw is not None
        if not raw.startswith(("/", "\\")):
            raise SiteError("path must be an absolute path in Files, like /data/site-media/logo.png", 400, "path")
        if ".." in re.split(r"[\\/]", raw):
            raise SiteError("path must not contain ..", 400, "path")
        path = normalize_file_path(raw)
        if path == "/":
            raise SiteError("path must name a file", 400, "path")
        if len(path) > LIMITS.MAX_PATH_LENGTH:
            raise SiteError(f"path is longer than {LIMITS.MAX_PATH_LENGTH} characters", 400, "path")
        alt_given = "alt" in body  # a null alt is given too: it clears the alt of a file that needs none, and is refused for an image
        alt = self._read_alt(body)
        decorative = self._read_decorative(body, alt)
        async with self._lock_site(site_id):  # type: ignore[attr-defined]
            checked = await self._check_file(path)
            existing = await self.store.get_media_by_path(site_id, path)  # type: ignore[attr-defined]
            if existing:
                media, _ = await self._refresh_link(existing)
                if (alt_given and alt != media["alt"]) or (decorative is not None and decorative != bool(media.get("decorative"))):
                    now_decorative = decorative if decorative is not None else (False if alt else bool(media.get("decorative")))
                    if checked["type"].image and not alt and not now_decorative:
                        raise SiteError("alt is required for images (or mark the picture decorative)", 400, "alt")
                    media = {**media, "alt": alt, "decorative": now_decorative}
                    await self.store.save_media(media, create=False)  # type: ignore[attr-defined]
                    await self.audit("site.media.update", caller, f"media:{media['id']}", f'File "{media["fileName"]}" changed', {"siteId": site_id})  # type: ignore[attr-defined]
                return self._media_json(media, "ok"), False
            if checked["type"].image and not alt and not decorative:
                raise SiteError("alt is required for images (or mark the picture decorative)", 400, "alt")
            media = {"id": new_id(), "siteId": site_id, "path": path, "fileName": base_name(path), "contentType": checked["type"].content_type,
                     "etag": checked["etag"], "size": checked["size"], "width": self._read_dimension(body, "width", checked["type"]),
                     "height": self._read_dimension(body, "height", checked["type"]), "alt": alt, "decorative": decorative is True, "createdAt": self.iso(), "createdBy": actor_name(caller)}  # type: ignore[attr-defined]
            await self.store.save_media(media, create=True)  # type: ignore[attr-defined]
            await self.audit("site.media.link", caller, f"media:{media['id']}", f'File "{path}" linked', {"siteId": site_id})  # type: ignore[attr-defined]
            self.emit_later("site:media-added", site, {"mediaId": media["id"], "path": media["path"], "name": media["fileName"], "contentType": media["contentType"], "how": "link"})  # type: ignore[attr-defined]
            return self._media_json(media, "ok"), True

    async def upload_media(self, site_id: str, file: Optional[Json], fields: Json, caller: SiteCaller, subfolder: Optional[str] = None,
                           decorative: Optional[bool] = None) -> tuple[Json, bool]:
        """The upload form of the site editor, a convenience over :meth:`link_media`: the file is stored in the site's media folder through the
        file service (a name clash is renamed, `` (2)``) and linked.  The type is the one the first bytes say.  Needs ``site:edit`` (not
        ``files:write``: the folder is the site's own, set by a site admin).  ``file``: ``{'buffer': bytes, 'originalname': str}`` or None.
        Returns ``(item, created)``: when the path the file was stored at already has a link of this site (its file was gone, so Files did not rename),
        that link is refreshed like linking an existing path (``created`` is False: 200).  ``subfolder``: a folder of the media folder to store it in
        (``theme/<id>``, a theme's pictures); ``decorative`` (set by the server's own imports): an image that needs no alt text, stored with ``alt`` empty.
        A change made inside a staged request is taken back (the row and the file) when the request fails."""
        self.require(caller, SitePermissions.EDIT)  # type: ignore[attr-defined]
        await self.require_site(site_id)  # type: ignore[attr-defined]
        if not file:
            raise SiteError('send the file as multipart/form-data in the field "file"', 400, "file")
        buffer: bytes = file["buffer"]
        if len(buffer) > self.max_upload_bytes:  # type: ignore[attr-defined]
            raise SiteError(f"the file is larger than {self.options.max_upload_mb:g} MB", 413, "file", "too_large")  # type: ignore[attr-defined]
        media_type = sniff_media_type(buffer)
        if not media_type:
            raise SiteError(f"the file is not one of: {', '.join(MEDIA_TYPES)}", 415, "file", "unsupported_type")
        if media_type is SVG:
            self._check_svg(buffer, "file")
        if media_type is WOFF2 and len(buffer) > MAX_FONT_BYTES:
            raise SiteError("a font is at most 2 MB", 413, "file", "too_large")
        alt = self._read_alt(fields)
        if decorative is not None:
            fields = {**fields, "decorative": decorative}
        decorative = self._read_decorative(fields, alt)
        if media_type.image and not alt and not decorative:
            raise SiteError("alt is required for images (or mark the picture decorative)", 400, "alt")
        width = self._read_dimension(fields, "width", media_type)
        height = self._read_dimension(fields, "height", media_type)
        name = safe_file_name(file.get("originalname") or "file", media_type)
        async with self._lock_site(site_id):  # type: ignore[attr-defined]
            files = self._file_api()
            site = await self.require_site(site_id)  # type: ignore[attr-defined]
            base = await self._media_folder_of(site)  # type: ignore[attr-defined]
            folder = f"{base}/{subfolder}" if subfolder else base
            if len(folder) + len(name) + 8 > LIMITS.MAX_PATH_LENGTH:
                raise SiteError("the media folder path is too long", 400, "mediaFolder", "path_too_long")

            async def stream() -> AsyncIterator[bytes]:
                yield buffer

            try:
                await files.mkdir(folder)
                outcome = await files.upload(folder, [UploadFile(name=name, size=len(buffer), stream=stream)], "rename")
            except Exception as err:  # noqa: BLE001
                raise self._file_error(err, "mediaFolder") from err
            stored = outcome.results[0] if outcome.results else {"error": "nothing was stored"}
            if not stored.get("path"):
                raise SiteError(stored.get("error") or "the file could not be stored", outcome.status if outcome.status >= 400 else 400, "file", stored.get("code"))
            path = normalize_file_path(stored["path"])
            etag = stored.get("etag")
            if not etag:
                etag = (await files.stat(path)).etag or ""
            existing = await self.store.get_media_by_path(site_id, path)  # type: ignore[attr-defined]
            if existing:
                media = {**existing, "contentType": media_type.content_type, "etag": etag, "size": len(buffer), "width": width, "height": height,
                         "alt": alt if isinstance(fields.get("alt"), str) or decorative is not None else existing["alt"],
                         "decorative": decorative if decorative is not None else (False if isinstance(fields.get("alt"), str) and alt else bool(existing.get("decorative")))}
                await self.store.save_media(media, create=False)  # type: ignore[attr-defined]
                await self.audit("site.media.upload", caller, f"media:{media['id']}", f'File "{media["fileName"]}" uploaded over its link', {"siteId": site_id})  # type: ignore[attr-defined]
                return self._media_json(media, "ok"), False
            media = {"id": new_id(), "siteId": site_id, "path": path, "fileName": base_name(path), "contentType": media_type.content_type, "etag": etag,
                     "size": len(buffer), "width": width, "height": height, "alt": alt, "decorative": decorative is True,
                     "createdAt": self.iso(), "createdBy": actor_name(caller)}  # type: ignore[attr-defined]
            await self.store.save_media(media, create=True)  # type: ignore[attr-defined]

            async def take_back() -> None:
                await self.store.delete_media(media["id"])  # type: ignore[attr-defined]
                await files.remove(media["path"], False, True)

            self.on_undo(take_back)  # type: ignore[attr-defined]
            await self.audit("site.media.upload", caller, f"media:{media['id']}", f'File "{media["fileName"]}" uploaded', {"siteId": site_id})  # type: ignore[attr-defined]
            self.emit_later("site:media-added", site, {"mediaId": media["id"], "path": media["path"], "name": media["fileName"], "contentType": media["contentType"], "how": "upload"})  # type: ignore[attr-defined]
            return self._media_json(media, "ok"), True

    async def update_media(self, media_id: str, body: Any, caller: SiteCaller) -> Json:
        if not v.is_object(body):
            raise SiteError("the body must be a JSON object")
        self.require(caller, SitePermissions.EDIT)  # type: ignore[attr-defined]
        media = await self._require_media(media_id)
        # a null alt is given too: it clears the alt of a file that needs none, and is refused for an image
        alt = (v.text(body, "alt", 500) or "") if "alt" in body else None
        decorative = self._read_decorative(body, alt or "")
        if alt is None and decorative is None:
            checked, status = await self._refresh_link(media)
            return self._media_json(checked, status)
        now_decorative = decorative if decorative is not None else (False if alt else bool(media.get("decorative")))
        next_alt = "" if now_decorative else (alt if alt is not None else media["alt"])
        if media["contentType"].startswith("image/") and not next_alt and not now_decorative:
            raise SiteError("alt is required for images (or mark the picture decorative)", 400, "alt")
        nxt = {**media, "alt": next_alt, "decorative": now_decorative}
        await self.store.save_media(nxt, create=False)  # type: ignore[attr-defined]
        await self.audit("site.media.update", caller, f"media:{media_id}", f'File "{media["fileName"]}" changed', {"siteId": media["siteId"]})  # type: ignore[attr-defined]
        checked, status = await self._refresh_link(nxt)
        return self._media_json(checked, status)

    async def delete_media(self, media_id: str, caller: SiteCaller) -> None:
        """Removes the link of a file to the site (never the file).  409 ``in_use`` while a page, a part or a site field uses it."""
        self.require(caller, SitePermissions.EDIT)  # type: ignore[attr-defined]
        first = await self._require_media(media_id)
        async with self._lock_site(first["siteId"]):  # type: ignore[attr-defined]
            media = await self._require_media(media_id)
            usage = await self.media_usage(media_id)  # type: ignore[attr-defined]
            if usage["pages"] or usage["parts"] or usage["siteFields"]:
                raise SiteError("the file is in use", 409, None, "in_use", {"usage": usage})
            await self.store.delete_media(media_id)  # type: ignore[attr-defined]
            await self.audit("site.media.delete", caller, f"media:{media_id}", f'File "{media["fileName"]}" unlinked', {"siteId": media["siteId"]})  # type: ignore[attr-defined]

    async def open_media(self, media_id: str) -> Optional[Json]:
        """The link of the public route, refreshed against the file now: ``{'media', 'read'}`` (``read(start, end)`` streams a byte range) or
        None when the id is unknown or the file is missing."""
        found = await self.store.get_media(media_id) if ID_PATTERN.fullmatch(media_id or "") else None  # type: ignore[attr-defined]
        if not found:
            return None
        media, status = await self._refresh_link(found)
        if status == "missing":
            return None
        files = self._file_api()
        return {"media": media, "read": lambda start, end: files.ops.read_range(media["path"], start, end)}

    async def media_bytes(self, m: Json) -> Optional[bytes]:
        """The bytes of a link for the zip export (None when the file is gone)."""
        try:
            return await self._file_api().read_bytes(m["path"], m["size"] + 1)
        except Exception:  # noqa: BLE001
            return None

    # ---------------------------------------------------------------- file usage (the filesystem plugin's registry)

    async def _describe_links(self, links: list[Json]) -> dict[str, list[Json]]:
        out: dict[str, list[Json]] = {}
        sites: dict[str, Optional[Json]] = {}
        for m in links:
            if m["siteId"] not in sites:
                sites[m["siteId"]] = await self.store.get_site(m["siteId"])  # type: ignore[attr-defined]
            site = sites[m["siteId"]]
            if not site:
                continue
            count = len((await self.media_usage(m["id"]))["pages"])  # type: ignore[attr-defined]
            out.setdefault(m["path"], []).append({
                "plugin": "site", "label": f"Site {site['name']}: {count} {'page' if count == 1 else 'pages'}",
                "link": f"{SITE_CONSOLE_PREFIX}?site={quote(site['id'], safe='')}&tab=media"})
        return out

    async def file_usages(self, paths: list[str]) -> dict[str, list[Json]]:
        """Where the files at ``paths`` are linked (every link counts, also one no page uses yet)."""
        return await self._describe_links(await self.store.media_at_paths([normalize_file_path(p) for p in paths]))  # type: ignore[attr-defined]

    async def file_usages_under(self, folder: str) -> dict[str, list[Json]]:
        """Where the files below ``folder`` are linked (a prefix query)."""
        return await self._describe_links(await self.store.media_under(normalize_file_path(folder)))  # type: ignore[attr-defined]

    async def file_moved(self, source: str, dest: str) -> None:
        """A linked file was moved or renamed: every link to it follows (``path``, ``name``; the public address of the id stays valid)."""
        target = normalize_file_path(dest)
        for m in await self.store.media_at_paths([normalize_file_path(source)]):  # type: ignore[attr-defined]
            # A link of the same site already at the new path is left alone
            other = await self.store.get_media_by_path(m["siteId"], target)  # type: ignore[attr-defined]
            if other and other["id"] != m["id"]:
                continue
            patch: Json = {"path": target, "fileName": base_name(target)}
            await self.store.patch_media(m["id"], patch)  # type: ignore[attr-defined]
            self.invalidate_routing()  # type: ignore[attr-defined]

    async def file_changed(self, path: str) -> None:
        """A linked file was overwritten: every link to it is refreshed."""
        for m in await self.store.media_at_paths([normalize_file_path(path)]):  # type: ignore[attr-defined]
            await self._refresh_link(m)

    # ---------------------------------------------------------------- redirects

    def _redirect_json(self, r: Json) -> Json:
        return {"id": r["id"], "siteId": r["siteId"], "fromPath": r["fromPath"], "toPath": r["toPath"],
                "auto": r["auto"], "createdAt": r["createdAt"]}

    async def list_redirects(self, site_id: str, query: Any) -> Json:
        await self.require_site(site_id)
        p = v.page_params(query)
        res = await self.store.list_redirects(site_id, p["skip"], p["size"])
        return {"items": [self._redirect_json(r) for r in res["items"]], "total": res["total"]}

    async def create_redirect(self, site_id: str, body: Any, caller: SiteCaller) -> Json:
        if not v.is_object(body):
            raise SiteError("the body must be a JSON object")
        self.require(caller, SitePermissions.PUBLISH)
        await self.require_site(site_id)
        from_path = v.text(body, "fromPath", LIMITS.MAX_PATH_LENGTH, required=True)
        to_path = v.text(body, "toPath", 700, required=True)
        assert from_path is not None and to_path is not None
        if (not BUILD_PATH.fullmatch(from_path) or from_path == "/" or "//" in from_path or from_path.endswith("/")
                or ".." in from_path.split("/")):
            raise SiteError("fromPath must be a path like /old-page", 400, "fromPath")
        internal = (to_path.startswith("/") and "//" not in to_path and not re.search(r"[\s\\\x00-\x1f\x7f]", to_path))
        if not internal and not (re.match(r"https?://", to_path, re.I) and v.is_absolute_http_url(to_path)):
            raise SiteError("toPath must be a path starting with / or an absolute http(s) URL", 400, "toPath")
        if to_path == from_path:
            raise SiteError("a redirect cannot point at itself", 400, "toPath")
        redirect: Json = {"id": new_id(), "siteId": site_id, "fromPath": from_path, "toPath": to_path, "auto": False,
                          "createdAt": self.iso()}
        try:
            await self.store.save_redirect(redirect)
        except StoreConflictError:
            raise SiteError("there is a redirect from this path already", 409, "fromPath", "conflict") from None
        await self.audit("site.redirect.create", caller, f"redirect:{redirect['id']}",
                         f"Redirect {from_path} to {to_path} created", {"siteId": site_id})
        return self._redirect_json(redirect)

    async def delete_redirect(self, redirect_id: str, caller: SiteCaller) -> None:
        self.require(caller, SitePermissions.PUBLISH)
        r = await self.store.get_redirect(redirect_id) if ID_PATTERN.fullmatch(redirect_id or "") else None
        if not r:
            raise SiteError("redirect not found", 404)
        await self.store.delete_redirect(redirect_id)
        await self.audit("site.redirect.delete", caller, f"redirect:{redirect_id}", f"Redirect {r['fromPath']} deleted",
                         {"siteId": r["siteId"]})

    # ---------------------------------------------------------------- public form posts

    def _hash_ip(self, ip: Optional[str]) -> str:
        if not ip:
            return ""
        return hashlib.sha256(f"{SITE_IP_HASH_PREFIX}{ip}".encode("utf-8")).hexdigest()[:32]

    def _read_submitted(self, field: Json, raw: Any) -> Any:
        """One field's value from a form post: the text, a boolean for a checkbox, or None for an optional empty field
        (400 naming the field otherwise)."""
        name, label, ftype = field["name"], field["label"], field["type"]
        if ftype == "checkbox":
            checked = _checked(raw)
            if field.get("required") and not checked:
                raise SiteError(f"{label} is required", 400, name, "required")
            return checked
        if raw is not None and not isinstance(raw, str):
            raise SiteError(f"{name} must be one value", 400, name)
        value = (raw or "").replace("\x00", "").strip()
        if value == "":
            if field.get("required"):
                raise SiteError(f"{label} is required", 400, name, "required")
            return None
        maximum = field.get("maxLength") or (5000 if ftype == "textarea" else 2000)
        if len(value) > maximum:
            raise SiteError(f"{label} is longer than {maximum} characters", 400, name)

        def bad(what: str) -> SiteError:
            return SiteError(f"{label} must be {what}", 400, name)

        if ftype == "email":
            if not _EMAIL.fullmatch(value) or len(value) > 320:
                raise bad("an email address")
        elif ftype == "tel":
            if not _TEL.fullmatch(value):
                raise bad("a phone number")
        elif ftype == "url":
            if not v.is_absolute_http_url(value):
                raise bad("an http or https address")
        elif ftype == "number":
            if not _is_number(value):
                raise bad("a number")
        elif ftype == "date":
            if not _is_date(value):
                raise bad("a date (YYYY-MM-DD)")
        elif ftype == "select":
            if value not in (field.get("options") or []):
                raise bad("one of the options")
        return value

    async def form_in_maintenance(self, form_id: str) -> Optional[Json]:
        """``{"retryAfter"}`` when the site of the form is in maintenance (a post is then refused before its body is read), else None."""
        form = await self.store.get_form(form_id) if ID_PATTERN.fullmatch(form_id or "") else None
        return await self.actions.in_maintenance(form["siteId"]) if form else None  # type: ignore[attr-defined]

    async def submit_form(self, form_id: str, body: Json, ip: Optional[str]) -> Json:
        """A visitor's form post.  Returns ``{form, site, pagePath, blockId, spam}``; raises SiteError 400 (a field),
        404 (no such form) or 429 (too many from this address)."""
        form = await self.store.get_form(form_id) if ID_PATTERN.fullmatch(form_id or "") else None
        if not form:
            raise SiteError("form not found", 404)
        site = await self.require_site(form["siteId"])
        # a site in maintenance stores nothing and starts no flow: 503 (the route adds Retry-After; it asks ``form_in_maintenance`` before it reads the body)
        if site.get("maintenance") is not None:
            raise SiteError("the site is in maintenance; try again later", 503, None, "maintenance", {"retryAfter": site["maintenance"].get("retryAfter") or 300})

        def one(name: str) -> Optional[str]:
            value = body.get(name)
            return value if isinstance(value, str) else None

        block = one("_block")
        block_id = block if block and BLOCK_ID.fullmatch(block) else None
        page = one("_page") or ""
        # `_page` is stored as given when it looks like a path
        page_path = ""
        if page.startswith("/") and not page.startswith("//") and len(page) <= LIMITS.MAX_PATH_LENGTH \
                and BUILD_PATH.fullmatch(page):
            page_path = page
        # an IPv6 address counts by its /56 and, in a wider bucket, by its /48 (the same key as the press of a button)
        ip_hash = self._hash_ip(ip_key(ip))
        wide = ip_wide_key(ip)
        wide_hash = self._hash_ip(wide) if wide else None
        website = body.get("website")
        spam = isinstance(website, str) and website.strip() != ""
        now = self._now()
        # the count of the last hour and the save are one step per form and address, so a burst cannot all pass the count
        async with self.locked(f"form:{form['id']}:{ip_hash}"):
            if ip_hash:
                since = to_iso(now - timedelta(hours=1))
                limit = self.options.submissions_per_hour
                if await self.store.count_submissions_by_ip(form["id"], ip_hash, since) >= (10 if limit is None else limit):
                    raise SiteError("too many submissions from this address; try again later", 429, None,
                                    "too_many_requests")
            data: Json = {}
            if spam:
                for f in form["fields"]:
                    if f.get("setByFlow"):
                        continue
                    raw = body.get(f["name"])
                    if isinstance(raw, str):
                        data[f["name"]] = raw.replace("\x00", "")[:2000]
            else:
                for f in form["fields"]:
                    # a field a flow sets is not the visitor's to send
                    if f.get("setByFlow"):
                        continue
                    value = self._read_submitted(f, body.get(f["name"]))
                    if value is not None:
                        data[f["name"]] = value
                if form.get("consentLabel") is not None:
                    if not _checked(body.get("_consent")):
                        raise SiteError("consent is required", 400, "_consent", "required")
                    data["_consent"] = True
            # the in-memory limits (the /48 bucket and the form's total per hour): a refusal stores nothing, emits nothing; a filled trap counts too
            limiter = self.__dict__.get("_form_limiter")
            if limiter is None:
                from .actions import PressLimiter

                limiter = self.__dict__["_form_limiter"] = PressLimiter()
            per_visitor = self.options.submissions_per_hour
            per_form = getattr(self.options, "submissions_per_form_per_hour", None)
            limits = {"perVisitor": 10 if per_visitor is None else per_visitor, "perForm": DEFAULT_FORM_PER_HOUR if per_form is None else per_form}
            if limiter.hit(form["siteId"], form["id"], ip_hash or None, wide_hash, {"perVisitor": limits["perVisitor"], "perSite": limits["perForm"]},
                           int(now.timestamp() * 1000)) != "ok":
                raise SiteError("too many submissions from this address; try again later", 429, None, "too_many_requests")
            submission: Json = {"id": new_id(), "formId": form["id"], "siteId": site["id"], "createdAt": to_iso(now),
                                "data": data, "pagePath": page_path, "ipHash": ip_hash,
                                "status": "spam" if spam else "new"}
            await self.store.save_submission(submission)
        if not spam:
            await self.emit("site:form-submitted", site, {"formId": form["id"], "formName": form["name"], "submissionId": submission["id"],
                                                          "data": submission["data"], "pagePath": submission["pagePath"]})
            if form.get("notify"):
                await self._notify_submission(site, form, submission)
        return {"form": form, "site": site, "pagePath": page_path, "blockId": block_id, "spam": spam}

    async def _notify_submission(self, site: Json, form: Json, submission: Json) -> None:
        provider = self.options.notifications
        notifications = provider() if provider else None
        if not notifications:
            return
        try:
            where = f" ({submission['pagePath']})" if submission["pagePath"] else ""
            result = notifications.notify({
                "key": f"site.form.submission:{submission['id']}",
                "kind": "site.form.submission",
                "severity": "info",
                "title": "New form submission",
                "message": f'"{form["name"]}" on {site["name"]}{where}'[:2000],
                "link": "/modules/site",
                "requiredPermission": SitePermissions.FORMS,
                "data": {"siteId": site["id"], "formId": form["id"], "submissionId": submission["id"]},
            })
            if asyncio.iscoroutine(result):
                await result
        except Exception as err:  # noqa: BLE001
            self._warn(f"site: notification failed: {err}")

    async def redirect_after_form(self, site: Json, page_path: str, block_id: Optional[str], ok: bool) -> str:
        """Where a form post sends the visitor: the site's prefix + the page (when it is a path of the active version,
        else ``/``) + the fragment of the block."""
        page = "/"
        if page_path and site.get("activeVersionId"):
            version = await self.store.get_version(site["activeVersionId"])
            if version and any(r["path"] == page_path for r in version["routes"]):
                page = page_path
        prefix = site["pathPrefix"]
        base = prefix + ("" if page == "/" and prefix else page)
        return (base or "/") + (f"#{block_id}-{'sent' if ok else 'error'}" if block_id else "")

    async def purge_submissions(self) -> int:
        """The job ``site-purge-submissions``: removes the submissions older than their form's retention."""
        removed = 0
        now = self._now()
        from .actions import PRESS_KEEP_DAYS

        await self.store.purge_presses(to_iso(now - timedelta(days=PRESS_KEEP_DAYS)))
        for site in await self.store.list_sites():
            for form in await self.store.list_forms(site["id"]):
                if form["retentionDays"] > 0:
                    removed += await self.store.purge_submissions(form["id"], to_iso(now - timedelta(days=form["retentionDays"])))
        return removed
