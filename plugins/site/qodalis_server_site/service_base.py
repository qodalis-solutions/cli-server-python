"""The base of the site service: the caller, the options, the shared plumbing (permissions, locks, audit, routing table),
the info endpoints and the sites.  The rest of the service is in mixins (``service_pages``, ``service_publish``,
``service_menus_forms``, ``service_media``) that :class:`qodalis_server_site.service.SiteService` combines.

Method names are the Node plugin's (``service.ts``) in snake_case; private ones keep a leading underscore.  Results are
dicts with the API's camelCase keys."""

from __future__ import annotations

import asyncio
import copy
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional, Union

from . import inputs as v
from .bundle import canonical_json
from .documents import load_catalog
from .engine import ENGINE, default_theme, engine_version, template_document, validate_theme
from .media_files import MediaFiles
from .media_type import MEDIA_TYPES
from .model import (
    LIMITS, RESERVED_PREFIX_SEGMENTS, RevisionConflictError, SiteError, SitePermissions, Record, iso_now, join_path,
    new_id, snapshot_of,
)
from .store import SiteStore

Json = dict[str, Any]

ROUTING_TTL_SECONDS = 5.0
ADMIN_FIELDS = ("pathPrefix", "hosts", "baseUrl", "indexable")
DESIGN_FIELDS = ("name", "language", "title", "description", "logoMediaId", "faviconMediaId", "headerMenuId",
                 "footerMenuId", "footerText", "theme")
#: FROZEN (never rename): the prefix of the hash that identifies a visitor's address in stored submissions; a changed
#: byte makes every stored hash unmatched.
SITE_IP_HASH_PREFIX = "qd-site:"
PREFIX_PATTERN = re.compile(r"(/[a-z0-9][a-z0-9-]{0,62}){1,3}", re.ASCII)
HOST_PATTERN = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*", re.ASCII)
BUILD_PATH = re.compile(r"/[A-Za-z0-9._~/-]*", re.ASCII)
BUILD_TYPES = ("text/html", "text/css", "application/xml", "text/plain")
BLOCK_ID = re.compile(r"[A-Za-z0-9_-]{1,32}", re.ASCII)
ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}", re.ASCII)
FIELD_NAME = re.compile(r"[a-z][a-z0-9_]{0,39}", re.ASCII)
RESERVED_FIELD_NAMES = ("website", "_page", "_block", "_consent")
FIELD_TYPES = ("text", "email", "tel", "url", "number", "date", "textarea", "select", "checkbox")
MAX_ACTOR_LENGTH = 200


@dataclass
class SiteCaller:
    """Who makes a request: the signed-in user (protected servers), or an open server's anonymous caller who may do
    everything."""

    name: Optional[str] = None
    user_id: Optional[str] = None
    signed_in: bool = False
    #: ``can(permission) -> bool``.
    can: Callable[[str], bool] = lambda permission: True
    #: The client's address, for the form rate limit (hashed before it is stored).
    ip: Optional[str] = None


#: The caller of code (jobs, startup): may do everything.
SYSTEM_CALLER = SiteCaller()


@dataclass
class SiteServiceOptions:
    store: SiteStore
    files: MediaFiles
    version: str = "0.0.0"
    #: ``client``: this server does not render (the Console builds and uploads).  Python only supports ``client``.
    render: str = "client"
    max_upload_mb: float = 10
    cache_seconds: int = 60
    submissions_per_hour: int = 10
    keep_versions: int = 20
    #: ``async (entry: dict) -> None``; entry: ``{event, username, actor, target, details, properties}``.
    audit: Optional[Callable[[dict], Awaitable[None]]] = None
    #: ``async (event, properties) -> None``, called after every change (an audited action).
    changed: Optional[Callable[[str, dict], Union[None, Awaitable[None]]]] = None
    #: ``async (type, data) -> None``: publishes ``site:published`` and ``site:form-submitted``.
    publish_event: Optional[Callable[[str, dict], Union[None, Awaitable[None]]]] = None
    #: ``() -> notifications service or None`` (holders of site:forms are told about new submissions).
    notifications: Optional[Callable[[], Any]] = None
    now: Optional[Callable[[], datetime]] = None
    logger: Any = None


def actor_name(caller: SiteCaller) -> Optional[str]:
    return caller.name[:MAX_ACTOR_LENGTH] if caller.name else None


class SiteServiceBase:
    def __init__(self, options: SiteServiceOptions) -> None:
        self.options = options
        self.store = options.store
        self.files = options.files
        self._now = options.now or (lambda: datetime.now(timezone.utc))
        self._routing: Optional[tuple[float, list[Record]]] = None
        self._locks: dict[str, list] = {}  # key -> [lock, holders and waiters]

    # -- plumbing

    def iso(self) -> str:
        from .model import to_iso
        return to_iso(self._now())  # type: ignore[return-value]

    @property
    def render(self) -> str:
        return self.options.render

    @property
    def max_upload_bytes(self) -> int:
        return round(self.options.max_upload_mb * 1024 * 1024)

    @property
    def cache_seconds(self) -> int:
        return self.options.cache_seconds

    @asynccontextmanager
    async def locked(self, key: str):
        """One at a time per key (publishing and address changes of a site), in this process: ``async with self.locked(k):``."""
        entry = self._locks.get(key)
        if entry is None:
            entry = self._locks[key] = [asyncio.Lock(), 0]
        entry[1] += 1
        try:
            async with entry[0]:
                yield
        finally:
            entry[1] -= 1
            if entry[1] == 0 and self._locks.get(key) is entry:
                del self._locks[key]  # the last holder is done: no entry per form and address forever

    def invalidate_routing(self) -> None:
        """Forgets the routing table (every write, and the event of another copy)."""
        self._routing = None

    async def routing_table(self) -> list[Record]:
        """The sites that have an active version, at most 5 seconds old."""
        import time
        cached = self._routing
        if cached and time.monotonic() - cached[0] < ROUTING_TTL_SECONDS:
            return cached[1]
        table = await self.store.routing_table()
        self._routing = (time.monotonic(), table)
        return table

    async def audit(self, event: str, caller: SiteCaller, target: str, details: str,
                    properties: Optional[Json] = None) -> None:
        properties = properties or {}
        self.invalidate_routing()
        try:
            if self.options.changed:
                result = self.options.changed(event, properties)
                if asyncio.iscoroutine(result):
                    await result
        except Exception as err:  # noqa: BLE001
            self._warn(f"site: change hook failed: {err}")
        if not self.options.audit:
            return
        try:
            username = caller.name or "system"
            await self.options.audit({"event": event, "username": username, "actor": username, "target": target,
                                      "details": details, "properties": properties})
        except Exception as err:  # noqa: BLE001
            self._warn(f"site: audit failed: {err}")

    def _warn(self, message: str) -> None:
        logger = self.options.logger
        if logger is not None:
            logger.warning(message)

    def require(self, caller: SiteCaller, permission: str) -> None:
        if not caller.can(permission):
            raise SiteError(f"forbidden: missing permission {permission}", 403)

    def require_field(self, caller: SiteCaller, permission: str, field_name: str) -> None:
        if not caller.can(permission):
            raise SiteError(f"forbidden: changing {field_name} needs permission {permission}", 403, field_name)

    async def require_site(self, site_id: str) -> Record:
        site = await self.store.get_site(site_id) if ID_PATTERN.fullmatch(site_id or "") else None
        if not site:
            raise SiteError("site not found", 404)
        return site

    async def require_page(self, page_id: str) -> tuple[Record, Record]:
        """``(page, site)``."""
        page = await self.store.get_page(page_id) if ID_PATTERN.fullmatch(page_id or "") else None
        if not page:
            raise SiteError("page not found", 404)
        return page, await self.require_site(page["siteId"])

    def paged(self, items: list, query: Any) -> Json:
        p = v.page_params(query)
        return {"items": items[p["skip"]: p["skip"] + p["size"]], "total": len(items)}

    # -- info

    def info(self) -> Json:
        return {"engine": ENGINE, "engineVersion": engine_version(), "render": self.render,
                "maxUploadBytes": self.max_upload_bytes, "mediaTypes": MEDIA_TYPES}

    def catalog(self) -> Json:
        return load_catalog()

    async def stats(self) -> Json:
        sites, pages, new_submissions = await asyncio.gather(
            self.store.count_sites(), self.store.count_pages(), self.store.new_submission_count())
        return {"sites": sites, "pages": pages, "newSubmissions": new_submissions}

    # -- sites

    async def _site_json(self, s: Record) -> Json:
        return {
            "id": s["id"], "name": s["name"], "pathPrefix": s["pathPrefix"], "hosts": s["hosts"], "baseUrl": s["baseUrl"],
            "language": s["language"], "title": s["title"], "description": s["description"],
            "logoMediaId": s["logoMediaId"], "faviconMediaId": s["faviconMediaId"], "headerMenuId": s["headerMenuId"],
            "footerMenuId": s["footerMenuId"], "footerText": s["footerText"], "indexable": s["indexable"],
            "theme": s["theme"], "homePageId": s["homePageId"], "activeVersionId": s["activeVersionId"],
            "revision": s["revision"], "createdAt": s["createdAt"], "updatedAt": s["updatedAt"],
            "pageCount": await self.store.count_pages(s["id"]), "url": s["baseUrl"] or s["pathPrefix"] or "/",
        }

    async def list_sites(self, query: Any) -> Json:
        p = v.page_params(query)
        everything = await self.store.list_sites()
        page = everything[p["skip"]: p["skip"] + p["size"]]
        return {"items": [await self._site_json(s) for s in page], "total": len(everything)}

    async def get_site(self, site_id: str) -> Json:
        return await self._site_json(await self.require_site(site_id))

    def _read_prefix(self, body: Json) -> Optional[str]:
        value = v.text(body, "pathPrefix", 200)
        if value is None:
            return None
        if value == "":
            return ""
        if not PREFIX_PATTERN.fullmatch(value):
            raise SiteError("pathPrefix must be empty or 1 to 3 segments like /blog (lowercase letters, digits and hyphens)", 400, "pathPrefix")
        first = value.split("/")[1]
        if first in RESERVED_PREFIX_SEGMENTS:
            raise SiteError(f"pathPrefix cannot start with /{first}", 400, "pathPrefix", "reserved_prefix")
        return value

    def _read_hosts(self, body: Json) -> Optional[list[str]]:
        if "hosts" not in body:
            return None
        value = body["hosts"]
        if value is None:
            return []
        if not isinstance(value, list):
            raise SiteError("hosts must be a list of host names", 400, "hosts")
        out: list[str] = []
        for item in value:
            if not isinstance(item, str):
                raise SiteError("hosts must be a list of host names", 400, "hosts")
            host = item.strip().lower()
            if not host or len(host) > 253 or not HOST_PATTERN.fullmatch(host):
                raise SiteError(f'"{item}" is not a host name (lowercase, without port)', 400, "hosts")
            if host not in out:
                out.append(host)
        if len(out) > LIMITS.MAX_HOSTS:
            raise SiteError(f"at most {LIMITS.MAX_HOSTS} hosts", 400, "hosts")
        return out

    def _read_base_url(self, body: Json) -> Optional[str]:
        value = v.text(body, "baseUrl", 500)
        if value is None:
            return None
        if value == "":
            return ""
        if not v.is_absolute_http_url(value) or value.endswith("/"):
            raise SiteError("baseUrl must be an absolute http or https URL without a trailing slash", 400, "baseUrl")
        return value

    async def _check_address(self, site_id: Optional[str], path_prefix: str, hosts: list[str]) -> None:
        """Two sites conflict when their prefixes are equal and either has no hosts or they share a host."""
        for other in await self.store.list_sites():
            if other["id"] == site_id or other["pathPrefix"] != path_prefix:
                continue
            if not other["hosts"] or not hosts or any(h in hosts for h in other["hosts"]):
                raise SiteError("another site already has this address (path prefix and hosts)", 409, "pathPrefix", "address_taken")

    def _read_theme(self, body: Json) -> Optional[Json]:
        if body.get("theme") is None:
            return None
        errors = validate_theme(body["theme"])
        if errors:
            raise SiteError("the theme is not valid", 400, "theme", "invalid_theme", {"errors": errors})
        return body["theme"]

    async def create_site(self, body: Any, caller: SiteCaller) -> Json:
        if not isinstance(body, dict):
            raise SiteError("the body must be a JSON object")
        self.require(caller, SitePermissions.ADMIN)
        name = v.text(body, "name", 200, required=True)
        path_prefix = self._read_prefix(body) or ""
        hosts = self._read_hosts(body) or []
        base_url = self._read_base_url(body) or ""
        language = v.language(v.text(body, "language", 35)) or "en"
        title = v.text(body, "title", 200) or name
        description = v.text(body, "description", 500) or ""
        indexable = v.boolean(body, "indexable")
        indexable = True if indexable is None else indexable
        theme = self._read_theme(body) or default_theme()
        now = self.iso()
        async with self.locked("addresses"):
            await self._check_address(None, path_prefix, hosts)
            site_id, home_id = new_id(), new_id()
            home = {
                "id": home_id, "siteId": site_id, "parentId": "", "slug": "", "title": name, "position": 0,
                "layout": "default", "document": template_document("blank"), "seoTitle": "", "seoDescription": "",
                "seoOgImageMediaId": None, "seoCanonicalUrl": "", "seoNoindex": False, "inSitemap": True,
                "status": "draft", "publishedRevision": None, "publishedAt": None, "revision": 1, "createdAt": now,
                "updatedAt": now, "createdBy": actor_name(caller), "updatedBy": actor_name(caller),
            }
            site = {
                "id": site_id, "name": name, "pathPrefix": path_prefix, "hosts": hosts, "baseUrl": base_url,
                "language": language, "title": title, "description": description, "logoMediaId": None,
                "faviconMediaId": None, "headerMenuId": None, "footerMenuId": None, "footerText": "",
                "indexable": indexable, "theme": theme, "homePageId": home_id, "activeVersionId": None, "revision": 1,
                "createdAt": now, "updatedAt": now,
            }
            await self.store.save_site(site, create=True)
            await self.store.save_page(home, create=True, keep_revisions=LIMITS.MAX_REVISIONS, revision={
                "pageId": home_id, "revision": 1, "snapshot": snapshot_of(home), "createdAt": now,
                "createdBy": actor_name(caller)})
        await self.audit("site.site.create", caller, f"site:{site['id']}", f'Site "{name}" created', {"siteId": site["id"]})
        return await self._site_json(site)

    async def update_site(self, site_id: str, body: Any, caller: SiteCaller) -> Json:
        if not isinstance(body, dict):
            raise SiteError("the body must be a JSON object")
        site = await self.require_site(site_id)
        nxt = copy.deepcopy(site)
        touched: list[str] = []

        def set_(key: str, value: Any) -> None:
            if value is None:
                return
            if canonical_json(value) != canonical_json(site[key]) and key not in touched:
                touched.append(key)
            nxt[key] = value

        name = v.text(body, "name", 200, required="name" in body)
        set_("name", name)
        set_("pathPrefix", self._read_prefix(body))
        set_("hosts", self._read_hosts(body))
        set_("baseUrl", self._read_base_url(body))
        set_("language", v.language(v.text(body, "language", 35)))
        set_("title", v.text(body, "title", 200, required="title" in body))
        set_("description", v.text(body, "description", 500))
        set_("footerText", v.text(body, "footerText", 2000, keep_whitespace=True))
        set_("indexable", v.boolean(body, "indexable"))
        set_("theme", self._read_theme(body))
        for key in ("logoMediaId", "faviconMediaId", "headerMenuId", "footerMenuId"):
            if key not in body:
                continue
            if body[key] is not None and not isinstance(body[key], str):
                raise SiteError(f"{key} must be an id or null", 400, key)
            value = body[key] or None
            if canonical_json(value) != canonical_json(site[key]) and key not in touched:
                touched.append(key)
            nxt[key] = value
        # The permission is checked per changed field: the address and indexing need site:admin, everything else site:design
        for key in touched:
            if key in ADMIN_FIELDS:
                self.require_field(caller, SitePermissions.ADMIN, key)
            elif key in DESIGN_FIELDS:
                self.require_field(caller, SitePermissions.DESIGN, key)
        if "logoMediaId" in touched or "faviconMediaId" in touched:
            media = {m["id"]: m for m in await self.store.all_media(site["id"])}
            for key in ("logoMediaId", "faviconMediaId"):
                media_id = nxt[key]
                if media_id and not (media.get(media_id) or {}).get("contentType", "").startswith("image/"):
                    raise SiteError(f"{key} must be an image of this site", 400, key, "unknown_media")
        for key in ("headerMenuId", "footerMenuId"):
            if key in touched and nxt[key]:
                menu = await self.store.get_menu(nxt[key])
                if (menu or {}).get("siteId") != site["id"]:
                    raise SiteError(f"{key} must be a menu of this site", 400, key, "unknown_menu")
        expected = v.integer(body, "revision", 1, 2_000_000_000) if "revision" in body else None
        if expected is not None and expected != site["revision"]:
            raise SiteError("the site was changed by someone else", 409, "revision", "conflict")
        if not touched:
            return await self._site_json(site)
        nxt["revision"] = site["revision"] + 1
        nxt["updatedAt"] = self.iso()
        async with self.locked("addresses"):
            if "pathPrefix" in touched or "hosts" in touched:
                await self._check_address(site["id"], nxt["pathPrefix"], nxt["hosts"])
            try:
                await self.store.save_site(nxt, create=False, expected_revision=site["revision"])
            except RevisionConflictError:
                raise SiteError("the site was changed by someone else", 409, "revision", "conflict") from None
        await self.audit("site.site.update", caller, f"site:{site['id']}", f'Site "{nxt["name"]}" changed: {", ".join(touched)}',
                         {"siteId": site["id"], "fields": touched})
        return await self._site_json(nxt)

    async def delete_site(self, site_id: str, caller: SiteCaller) -> None:
        self.require(caller, SitePermissions.ADMIN)
        site = await self.require_site(site_id)
        media = await self.store.all_media(site_id)
        await self.store.delete_site(site_id)
        for m in media:
            try:
                await self.files.delete(m["id"])
            except Exception:  # noqa: BLE001
                pass
        await self.audit("site.site.delete", caller, f"site:{site_id}", f'Site "{site["name"]}" deleted', {"siteId": site_id})
