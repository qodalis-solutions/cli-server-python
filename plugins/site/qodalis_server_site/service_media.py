"""The site service's media, redirects and public form posts (the Node plugin's ``service.ts``, sections ``media``,
``redirects`` and ``public form posts``).  A mixin of :class:`qodalis_server_site.service.SiteService`.

Cross-mixin: ``media_usage`` (parts mixin).  The rest comes from :class:`SiteServiceBase`."""

from __future__ import annotations

import asyncio
import hashlib
import math
import re
from datetime import date, timedelta
from typing import Any, Optional

from . import inputs as v
from .media_type import MAX_FONT_BYTES, MEDIA_TYPES, WOFF2, safe_file_name, sniff_media_type
from .model import LIMITS, SiteError, SitePermissions, SITE_PUBLIC_PREFIX, StoreConflictError, new_id, to_iso
from .service_base import BLOCK_ID, BUILD_PATH, ID_PATTERN, SITE_IP_HASH_PREFIX, SiteCaller, actor_name

Json = dict[str, Any]

_TRUE_WORDS = ("on", "true", "1", "yes")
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


class SiteMediaMixin:
    # ---------------------------------------------------------------- media

    def _media_json(self, m: Json) -> Json:
        return {"id": m["id"], "siteId": m["siteId"], "fileName": m["fileName"], "contentType": m["contentType"],
                "size": m["size"], "width": m["width"], "height": m["height"], "alt": m["alt"],
                "url": f"{SITE_PUBLIC_PREFIX}/media/{m['id']}/{m['fileName']}", "createdAt": m["createdAt"],
                "createdBy": m["createdBy"]}

    async def list_media(self, site_id: str, query: Any) -> Json:
        await self.require_site(site_id)
        p = v.page_params(query)
        res = await self.store.list_media(site_id, v.query_string(query, "q"), p["skip"], p["size"])
        return {"items": [self._media_json(m) for m in res["items"]], "total": res["total"]}

    async def _require_media(self, media_id: str) -> Json:
        m = await self.store.get_media(media_id) if ID_PATTERN.fullmatch(media_id or "") else None
        if not m:
            raise SiteError("media not found", 404)
        return m

    async def get_media(self, media_id: str) -> Json:
        return self._media_json(await self._require_media(media_id))

    async def upload_media(self, site_id: str, file: Optional[Json], fields: Json, caller: SiteCaller) -> Json:
        """One upload: the type is the one the first bytes say (the declared type and the extension are ignored).
        ``file``: ``{'buffer': bytes, 'originalname': str}`` or None."""
        self.require(caller, SitePermissions.EDIT)
        await self.require_site(site_id)
        if not file:
            raise SiteError('send the file as multipart/form-data in the field "file"', 400, "file")
        buffer: bytes = file["buffer"]
        if len(buffer) > self.max_upload_bytes:
            raise SiteError(f"the file is larger than {self.options.max_upload_mb:g} MB", 413, "file", "too_large")
        media_type = sniff_media_type(buffer)
        if not media_type:
            raise SiteError(f"the file is not one of: {', '.join(MEDIA_TYPES)}", 415, "file", "unsupported_type")
        if media_type is WOFF2 and len(buffer) > MAX_FONT_BYTES:
            raise SiteError("a font is at most 2 MB", 413, "file", "too_large")
        raw_alt = fields.get("alt")
        alt = raw_alt.replace("\x00", "").strip() if isinstance(raw_alt, str) else ""
        if len(alt) > 500:
            raise SiteError("alt is longer than 500 characters", 400, "alt")
        if media_type.image and not alt:
            raise SiteError("alt is required for images", 400, "alt")

        def dimension(name: str) -> Optional[int]:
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

        media: Json = {
            "id": new_id(), "siteId": site_id, "fileName": safe_file_name(file.get("originalname") or "file", media_type),
            "contentType": media_type.content_type, "size": len(buffer), "width": dimension("width"),
            "height": dimension("height"), "alt": alt, "createdAt": self.iso(), "createdBy": actor_name(caller),
        }
        await self.files.put(media["id"], buffer)
        try:
            await self.store.save_media(media, create=True)
        except BaseException:
            try:
                await self.files.delete(media["id"])
            except Exception:  # noqa: BLE001
                pass
            raise
        await self.audit("site.media.upload", caller, f"media:{media['id']}", f'File "{media["fileName"]}" uploaded',
                         {"siteId": site_id})
        return self._media_json(media)

    async def update_media(self, media_id: str, body: Any, caller: SiteCaller) -> Json:
        if not v.is_object(body):
            raise SiteError("the body must be a JSON object")
        self.require(caller, SitePermissions.EDIT)
        media = await self._require_media(media_id)
        alt = v.text(body, "alt", 500)
        if alt is None:
            return self._media_json(media)
        if media["contentType"].startswith("image/") and not alt:
            raise SiteError("alt is required for images", 400, "alt")
        nxt = {**media, "alt": alt}
        await self.store.save_media(nxt, create=False)
        await self.audit("site.media.update", caller, f"media:{media_id}", f'File "{media["fileName"]}" changed',
                         {"siteId": media["siteId"]})
        return self._media_json(nxt)

    async def delete_media(self, media_id: str, caller: SiteCaller) -> None:
        self.require(caller, SitePermissions.EDIT)
        first = await self._require_media(media_id)
        async with self._lock_site(first["siteId"]):
            media = await self._require_media(media_id)
            usage = await self.media_usage(media_id)
            if usage["pages"] or usage["parts"] or usage["siteFields"]:
                raise SiteError("the file is in use", 409, None, "in_use", {"usage": usage})
            await self.store.delete_media(media_id)
            try:
                await self.files.delete(media_id)
            except Exception:  # noqa: BLE001
                pass
            await self.audit("site.media.delete", caller, f"media:{media_id}", f'File "{media["fileName"]}" deleted',
                             {"siteId": media["siteId"]})

    async def media_file(self, media_id: str) -> Optional[Json]:
        """The record and bytes of an upload for the public route: ``{'media', 'bytes'}`` or None."""
        media = await self.store.get_media(media_id) if ID_PATTERN.fullmatch(media_id or "") else None
        data = await self.files.get(media_id) if media else None
        return {"media": media, "bytes": data} if media and data else None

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

    async def submit_form(self, form_id: str, body: Json, ip: Optional[str]) -> Json:
        """A visitor's form post.  Returns ``{form, site, pagePath, blockId, spam}``; raises SiteError 400 (a field),
        404 (no such form) or 429 (too many from this address)."""
        form = await self.store.get_form(form_id) if ID_PATTERN.fullmatch(form_id or "") else None
        if not form:
            raise SiteError("form not found", 404)
        site = await self.require_site(form["siteId"])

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
        ip_hash = self._hash_ip(ip)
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
                    raw = body.get(f["name"])
                    if isinstance(raw, str):
                        data[f["name"]] = raw.replace("\x00", "")[:2000]
            else:
                for f in form["fields"]:
                    value = self._read_submitted(f, body.get(f["name"]))
                    if value is not None:
                        data[f["name"]] = value
                if form.get("consentLabel") is not None:
                    if not _checked(body.get("_consent")):
                        raise SiteError("consent is required", 400, "_consent", "required")
                    data["_consent"] = True
            submission: Json = {"id": new_id(), "formId": form["id"], "siteId": site["id"], "createdAt": to_iso(now),
                                "data": data, "pagePath": page_path, "ipHash": ip_hash,
                                "status": "spam" if spam else "new"}
            await self.store.save_submission(submission)
        if not spam:
            try:
                if self.options.publish_event:
                    result = self.options.publish_event(
                        "site:form-submitted",
                        {"siteId": site["id"], "formId": form["id"], "submissionId": submission["id"]})
                    if asyncio.iscoroutine(result):
                        await result
            except Exception as err:  # noqa: BLE001
                self._warn(f"site: publishing the event failed: {err}")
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
        for site in await self.store.list_sites():
            for form in await self.store.list_forms(site["id"]):
                if form["retentionDays"] > 0:
                    removed += await self.store.purge_submissions(form["id"], to_iso(now - timedelta(days=form["retentionDays"])))
        return removed
