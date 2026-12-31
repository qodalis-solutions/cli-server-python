"""The pages of a site: tree, paths, create, update, move, duplicate, delete and revisions (the ``pages`` section of the
Node plugin's ``service.ts``).  A mixin of :class:`qodalis_server_site.service.SiteService`: it uses the plumbing of
:class:`SiteServiceBase` (``store``, ``iso``, ``audit``, ``require``, ``require_page``, ``require_site``)."""

from __future__ import annotations

import copy
from typing import Any, Callable, Optional

from . import inputs as v
from .documents import load_catalog, normalize_document, validate_chrome, validate_document
from .engine import template_document, templates
from .model import (
    LIMITS, PAGE_LAYOUTS, RESERVED_ROOT_SLUGS, Record, RevisionConflictError, SiteError, SitePermissions,
    StoreConflictError, join_path, new_id, snapshot_of, state_of,
)
from .names import copy_name
from .service_base import SiteCaller, actor_name, item_address
from .slug import SLUG_PATTERN, slugify, unique_slug

Json = dict[str, Any]

_MAX_SAFE_INTEGER = 2**53 - 1
_PAGE_STATES = ("draft", "published", "changed")


def _order(pages: list[Record]) -> list[Record]:
    return sorted(pages, key=lambda p: (p["position"], p["slug"]))


class SitePagesMixin:
    # -- paths and tree

    def _paths_of(self, pages: list[Record], slug_of: Optional[Callable[[Record], str]] = None) -> dict[str, str]:
        """Paths of every page of a site, from the slugs given by ``slug_of`` (the current ones by default)."""
        slug_of = slug_of or (lambda p: p["slug"])
        by_id = {p["id"]: p for p in pages}
        paths: dict[str, str] = {}

        def resolve(p: Record, depth: int = 0) -> str:
            known = paths.get(p["id"])
            if known is not None:
                return known
            parent = by_id.get(p["parentId"]) if p["parentId"] else None
            if p["parentId"] == "" or not parent or depth > LIMITS.MAX_DEPTH + 2:
                path = join_path("/", slug_of(p))
            else:
                path = join_path(resolve(parent, depth + 1), slug_of(p))
            paths[p["id"]] = path
            return path

        for p in pages:
            resolve(p)
        return paths

    def _check_path_lengths(self, pages: list[Record], field: str) -> None:
        """After a move or a rename no page of the site (the moved one and its descendants) may have a path over the limit."""
        for path in self._paths_of(pages).values():
            if len(path) > LIMITS.MAX_PATH_LENGTH:
                raise SiteError(f"the page path {path[:40]}... would be longer than {LIMITS.MAX_PATH_LENGTH} characters",
                                400, field, "path_too_long")

    async def find_page(self, site_id: str, ref: str) -> Optional[Json]:
        """A page of a site by its id, else by its path (``/about``), with its path and state; ``None`` when none."""
        pages = await self.store.list_pages(site_id)  # type: ignore[attr-defined]
        paths = self._paths_of(pages)
        page = next((p for p in pages if p["id"] == ref), None) or next((p for p in pages if paths.get(p["id"]) == ref), None)
        if page is None:
            return None
        return {"id": page["id"], "title": page["title"], "path": paths.get(page["id"]) or "/" + page["slug"], "state": state_of(page)}

    async def pages_to_publish(self, site_id: str) -> list[str]:
        """The pages "Publish the site" takes: those that are not live as they are now (drafts and changed pages), in tree order."""
        return [p["id"] for p in self._tree_order(await self.store.list_pages(site_id)) if state_of(p) != "published"]  # type: ignore[attr-defined]

    def _tree_order(self, pages: list[Record]) -> list[Record]:
        """The pages in tree order (a parent, then its children by position)."""
        children: dict[str, list[Record]] = {}
        for p in pages:
            children.setdefault(p["parentId"], []).append(p)
        for lst in children.values():
            lst.sort(key=lambda p: (p["position"], p["slug"]))
        out: list[Record] = []
        # a page is visited once, so a corrupt cycle cannot loop
        seen: set[str] = set()

        def walk(parent: str) -> None:
            for p in children.get(parent, []):
                if p["id"] in seen:
                    continue
                seen.add(p["id"])
                out.append(p)
                walk(p["id"])

        walk("")
        return out

    def _depth_of(self, pages: dict[str, Record], page: Record) -> int:
        depth = 1
        p = page
        while p["parentId"] and depth < 20:
            parent = pages.get(p["parentId"])
            if not parent:
                break
            p = parent
            depth += 1
        return depth

    def _summary(self, p: Record, path: str, child_count: int) -> Json:
        return {
            "id": p["id"], "siteId": p["siteId"], "parentId": p["parentId"] or None, "slug": p["slug"],
            "path": item_address(path) if p["kind"] == "item" else path,
            "title": p["title"], "position": p["position"], "layout": p["layout"], "kind": p["kind"],
            "itemCollection": p["itemCollection"] or None, "state": state_of(p),
            "publishedAt": p["publishedAt"], "updatedAt": p["updatedAt"], "updatedBy": p["updatedBy"],
            "childCount": child_count,
        }

    def _page_json(self, p: Record, path: str, child_count: int) -> Json:
        return {
            **self._summary(p, path, child_count),
            "document": normalize_document(p["document"], load_catalog()),
            "header": p["header"], "footer": p["footer"],
            "seo": {"title": p["seoTitle"], "description": p["seoDescription"], "ogImageMediaId": p["seoOgImageMediaId"],
                    "canonicalUrl": p["seoCanonicalUrl"], "noindex": p["seoNoindex"]},
            "inSitemap": p["inSitemap"], "revision": p["revision"], "publishedRevision": p["publishedRevision"],
            "createdAt": p["createdAt"], "createdBy": p["createdBy"],
        }

    async def _page_view(self, page: Record) -> Json:
        pages = await self.store.list_pages(page["siteId"])  # type: ignore[attr-defined]
        paths = self._paths_of(pages)
        fresh = next((p for p in pages if p["id"] == page["id"]), page)
        return self._page_json(fresh, paths.get(page["id"], join_path("/", page["slug"])),
                               sum(1 for p in pages if p["parentId"] == page["id"]))

    # -- reading

    async def list_pages(self, site_id: str, query: Any) -> Json:
        await self.require_site(site_id)  # type: ignore[attr-defined]
        parent = v.query_string(query, "parent")
        state = v.query_string(query, "state")
        if state is not None and state not in _PAGE_STATES:
            raise SiteError("state must be one of: draft, published, changed", 400, "state")
        q_raw = v.query_string(query, "q")
        q = q_raw.lower() if q_raw else None
        paging = v.page_params(query)
        pages = await self.store.list_pages(site_id)  # type: ignore[attr-defined]
        paths = self._paths_of(pages)
        counts: dict[str, int] = {}
        for p in pages:
            counts[p["parentId"]] = counts.get(p["parentId"], 0) + 1

        def keep(p: Record) -> bool:
            if parent is not None and not (p["parentId"] == "" if parent == "root" else p["parentId"] == parent):
                return False
            if state is not None and state_of(p) != state:
                return False
            return not q or q in p["title"].lower() or q in paths.get(p["id"], "").lower()

        filtered = [p for p in self._tree_order(pages) if keep(p)]
        skip, size = paging["skip"], paging["size"]
        return {"items": [self._summary(p, paths.get(p["id"], "/"), counts.get(p["id"], 0))
                          for p in filtered[skip: skip + size]], "total": len(filtered)}

    async def get_page(self, page_id: str) -> Json:
        page, _ = await self.require_page(page_id)  # type: ignore[attr-defined]
        return await self._page_view(page)

    def _read_layout(self, body: Json) -> Optional[str]:
        return v.one_of(body, "layout", PAGE_LAYOUTS)

    def _check_slug(self, slug: str, parent_id: str, parent_path: str) -> None:
        """The slug is checked against the pattern, the reserved names at the root, and the path length."""
        if not SLUG_PATTERN.fullmatch(slug):
            raise SiteError("slug must be 1 to 100 characters from a-z, 0-9 and hyphens", 400, "slug")
        if parent_id == "" and slug in RESERVED_ROOT_SLUGS:
            raise SiteError(f'"{slug}" is reserved at the root of a site', 400, "slug", "reserved_slug")
        if len(join_path(parent_path, slug)) > LIMITS.MAX_PATH_LENGTH:
            raise SiteError(f"the page path is longer than {LIMITS.MAX_PATH_LENGTH} characters", 400, "slug", "path_too_long")

    def _read_page_kind(self, body: Json, current: Optional[Json] = None) -> Json:
        """``kind`` (``page`` or ``item``) and ``itemCollection`` (``<source>/<collection>``, only for an item page) of a request;
        absent: the current values."""
        kind = v.one_of(body, "kind", ("page", "item")) or (current["kind"] if current else "page")
        item_collection = current["itemCollection"] if current else ""
        if "itemCollection" in body:
            raw = body["itemCollection"]
            if raw is not None and not isinstance(raw, str):
                raise SiteError("itemCollection must be a collection like content/articles or null", 400, "itemCollection")
            item_collection = raw or ""
            if len(item_collection) > 100:
                raise SiteError("itemCollection is at most 100 characters", 400, "itemCollection")
        return {"kind": kind, "itemCollection": item_collection if kind == "item" else ""}

    def _check_one_item_page(self, pages: list[Record], parent_id: str, except_id: str, field: str) -> None:
        """A parent has at most one item page (its children's keys are what its address ``<parent path>/<key>`` shows): 409
        ``item_page_exists``."""
        if any(p["kind"] == "item" and p["parentId"] == parent_id and p["id"] != except_id for p in pages):
            raise SiteError("this place already has an item page", 409, field, "item_page_exists")

    async def _refs_of(self, site_id: str) -> Json:
        media = list((await self.usable_media(site_id)).values())  # type: ignore[attr-defined]
        forms = await self.store.list_forms(site_id)  # type: ignore[attr-defined]
        pages = await self.store.list_pages(site_id)  # type: ignore[attr-defined]
        site = await self.store.get_site(site_id)  # type: ignore[attr-defined]
        menus = await self.store.list_menus(site_id)  # type: ignore[attr-defined]
        parts = await self._parts_map(site_id)
        collections = await self.data.bundle_collections(site) if site else {}  # type: ignore[attr-defined]
        item_pages = {p["id"]: p["itemCollection"] for p in pages if p["kind"] == "item" and p["itemCollection"]}
        palette = ((site or {}).get("theme") or {}).get("palette")
        palette_ids = [c["id"] for c in palette if isinstance(c, dict) and "id" in c] if isinstance(palette, list) else []
        return {"mediaIds": [m["id"] for m in media], "formIds": [f["id"] for f in forms],
                "pageIds": [p["id"] for p in pages], "menuIds": [m["id"] for m in menus],
                "actionIds": [a["id"] for a in (site or {}).get("actions") or []], "parts": parts,
                "paletteIds": palette_ids, "collections": collections, "itemPages": item_pages}

    async def _read_page_chrome(self, site_id: str, body: Json, current: Json) -> Json:
        """``header`` / ``footer`` of a page request (``default``, ``none``, a part id; null and '' are ``default``); absent: the
        current value."""
        out = {"header": current["header"], "footer": current["footer"]}
        given: Json = {}
        for key in ("header", "footer"):
            if key not in body:
                continue
            value = "default" if body[key] is None or body[key] == "" else body[key]
            given[key] = value
            if isinstance(value, str):
                out[key] = value
        if given:
            errors = validate_chrome(given, await self._parts_map(site_id))
            if errors:
                raise SiteError(errors[0]["message"], 400, errors[0]["path"] or "header", errors[0]["code"])
        return out

    async def _check_document(self, site_id: str, value: Any, page: Optional[Json] = None,
                              part: Optional[str] = None, catalog: Optional[Json] = None, extra_page_ids: Optional[list] = None) -> Json:
        """Normalizes a document and checks it against the catalogue (the site's own: its theme's blocks too; ``catalog`` overrides it) and the site's
        own references (400 ``invalid_document`` with ``errors``); ``extra_page_ids``: pages that are being made (links between them are valid)."""
        if not isinstance(value, dict):
            raise SiteError("document must be an object", 400, "document", "invalid_document",
                            {"errors": [{"path": "", "code": "invalid_document", "message": "document must be an object"}]})
        catalog = catalog or await self._catalog_of(site_id)  # type: ignore[attr-defined]
        doc = normalize_document(value, catalog)
        context: Json = {}
        if page:
            context.update({"kind": page["kind"], "itemCollection": page["itemCollection"] or None})
        if part:
            context["part"] = part
        refs = await self._refs_of(site_id)
        refs["pageIds"].extend(extra_page_ids or [])
        errors = validate_document(doc, catalog, refs, context or None)
        if errors:
            raise SiteError("the document is not valid", 400, "document", "invalid_document", {"errors": errors})
        return doc

    async def _read_seo(self, site_id: str, body: Json, current: Json) -> Json:
        if "seo" not in body:
            return current
        s = body["seo"]
        if not isinstance(s, dict):
            raise SiteError("seo must be an object", 400, "seo")
        seo = dict(current)
        title = v.text(s, "title", 200)
        if title is not None:
            seo["title"] = title
        description = v.text(s, "description", 500)
        if description is not None:
            seo["description"] = description
        canonical = v.text(s, "canonicalUrl", 700)
        if canonical is not None:
            if canonical and not v.is_absolute_http_url(canonical):
                raise SiteError("canonicalUrl must be an absolute http or https URL", 400, "seo.canonicalUrl")
            seo["canonicalUrl"] = canonical
        noindex = v.boolean(s, "noindex")
        if noindex is not None:
            seo["noindex"] = noindex
        if "ogImageMediaId" in s:
            og = s["ogImageMediaId"]
            if og is not None and not isinstance(og, str):
                raise SiteError("seo.ogImageMediaId must be an id or null", 400, "seo.ogImageMediaId")
            media_id = og or None
            if media_id:
                m = (await self.usable_media(site_id)).get(media_id)  # type: ignore[attr-defined]
                if not (m and m["contentType"].startswith("image/")):
                    raise SiteError("seo.ogImageMediaId must be an image of this site", 400, "seo.ogImageMediaId", "unknown_media")
            seo["ogImageMediaId"] = media_id
        return seo

    async def _write_page(self, page: Record, *, create: bool, revision: Optional[Record] = None,
                          expected_revision: Optional[int] = None) -> None:
        try:
            await self.store.save_page(page, create=create, keep_revisions=LIMITS.MAX_REVISIONS, revision=revision,  # type: ignore[attr-defined]
                                       expected_revision=expected_revision)
        except RevisionConflictError:
            raise SiteError("the page was changed by someone else; reload it", 409, "revision", "conflict") from None
        except StoreConflictError as err:
            if err.what == "page slug":
                raise SiteError("another page in this place has this slug", 409, "slug", "slug_taken") from None
            raise SiteError(f"the page could not be saved: a {err.what} exists already", 409, None, "conflict") from None

    # -- create

    # The page writes that look at the siblings (one item page per parent, slugs) run one at a time per site in this process; across processes the
    # one-item-page check stays best effort (the unique index of the slug still holds).  The permission comes first, outside the lock.
    async def create_page(self, site_id: str, body: Any, caller: SiteCaller) -> Json:
        self.require(caller, SitePermissions.EDIT)  # type: ignore[attr-defined]
        async with self.locked(f"pages:{site_id}"):  # type: ignore[attr-defined]
            return await self._create_page_unlocked(site_id, body, caller)

    async def _create_page_unlocked(self, site_id: str, body: Any, caller: SiteCaller) -> Json:
        if not isinstance(body, dict):
            raise SiteError("the body must be a JSON object")
        self.require(caller, SitePermissions.EDIT)  # type: ignore[attr-defined]
        site = await self.require_site(site_id)  # type: ignore[attr-defined]
        title = v.text(body, "title", 200, required=True)
        pages = await self.store.list_pages(site_id)  # type: ignore[attr-defined]
        if len(pages) >= LIMITS.MAX_PAGES_PER_SITE:
            raise SiteError(f"a site has at most {LIMITS.MAX_PAGES_PER_SITE} pages", 409, None, "too_many_pages")
        by_id = {p["id"]: p for p in pages}
        parent_raw = body.get("parentId")
        if parent_raw is not None and not isinstance(parent_raw, str):
            raise SiteError("parentId must be a page id or null", 400, "parentId")
        parent_id = parent_raw or ""
        parent = by_id.get(parent_id) if parent_id else None
        if parent_id and not parent:
            raise SiteError("the parent page does not exist in this site", 400, "parentId", "unknown_page")
        if parent and parent["id"] == site["homePageId"]:
            raise SiteError("the home page cannot have child pages", 400, "parentId", "home_page")
        if parent and self._depth_of(by_id, parent) + 1 > LIMITS.MAX_DEPTH:
            raise SiteError(f"pages are at most {LIMITS.MAX_DEPTH} levels deep", 400, "parentId", "too_deep")
        paths = self._paths_of(pages)
        parent_path = paths[parent["id"]] if parent else "/"
        siblings = [p for p in pages if p["parentId"] == parent_id]
        if body.get("slug") not in (None, ""):
            slug = v.text(body, "slug", 100, required=True)
            self._check_slug(slug, parent_id, parent_path)
            if any(p["slug"] == slug for p in siblings):
                raise SiteError("another page in this place has this slug", 409, "slug", "slug_taken")
        else:
            slug = await unique_slug(
                slugify(title),
                lambda s: any(p["slug"] == s for p in siblings) or (parent_id == "" and s in RESERVED_ROOT_SLUGS))
            self._check_slug(slug, parent_id, parent_path)
        layout = self._read_layout(body) or "default"
        kind_info = self._read_page_kind(body)
        kind, item_collection = kind_info["kind"], kind_info["itemCollection"]
        if kind == "item":
            self._check_one_item_page(pages, parent_id, "", "kind")
        if parent and parent["kind"] == "item":
            raise SiteError("an item page has no child pages", 400, "parentId", "invalid_parent")
        if "document" in body:
            document = await self._check_document(site_id, body["document"], kind_info)
        else:
            template_id = v.text(body, "template", 50) or "blank"
            known = [t["id"] for t in templates()]
            if template_id not in known:
                raise SiteError(f"template must be one of: {', '.join(known)}", 400, "template")
            document = await self._check_document(site_id, template_document(template_id), kind_info)
        seo = await self._read_seo(site_id, body, {"title": "", "description": "", "ogImageMediaId": None,
                                                    "canonicalUrl": "", "noindex": False})
        in_sitemap = v.boolean(body, "inSitemap")
        in_sitemap = True if in_sitemap is None else in_sitemap
        chrome = await self._read_page_chrome(site_id, body, {"header": "default", "footer": "default"})
        now = self.iso()  # type: ignore[attr-defined]
        page: Record = {
            "id": new_id(), "siteId": site_id, "parentId": parent_id, "slug": slug, "title": title,
            "position": max((p["position"] + 1 for p in siblings), default=0), "layout": layout, "document": document,
            "seoTitle": seo["title"], "seoDescription": seo["description"], "seoOgImageMediaId": seo["ogImageMediaId"],
            "seoCanonicalUrl": seo["canonicalUrl"], "seoNoindex": seo["noindex"], "inSitemap": in_sitemap,
            "header": chrome["header"], "footer": chrome["footer"], "kind": kind, "itemCollection": item_collection, "status": "draft", "publishedRevision": None, "publishedAt": None, "revision": 1, "createdAt": now,
            "updatedAt": now, "createdBy": actor_name(caller), "updatedBy": actor_name(caller),
        }
        await self._write_page(page, create=True, revision={
            "pageId": page["id"], "revision": 1, "snapshot": snapshot_of(page), "createdAt": now,
            "createdBy": actor_name(caller)})
        await self.audit("site.page.create", caller, f"page:{page['id']}", f'Page "{title}" created',  # type: ignore[attr-defined]
                         {"siteId": site_id, "pageId": page["id"]})
        self.emit_later("site:page-saved", site, {"pageId": page["id"], "title": page["title"], "slug": page["slug"], "revision": page["revision"], "action": "create"})  # type: ignore[attr-defined]
        return await self._page_view(page)

    # -- update

    async def update_page(self, page_id: str, body: Any, caller: SiteCaller, action: str = "update") -> Json:
        self.require(caller, SitePermissions.EDIT)  # type: ignore[attr-defined]
        _, first_site = await self.require_page(page_id)  # type: ignore[attr-defined]
        async with self.locked(f"pages:{first_site['id']}"):  # type: ignore[attr-defined]
            return await self._update_page_unlocked(page_id, body, caller, action)

    async def _update_page_unlocked(self, page_id: str, body: Any, caller: SiteCaller, action: str) -> Json:
        if not isinstance(body, dict):
            raise SiteError("the body must be a JSON object")
        self.require(caller, SitePermissions.EDIT)  # type: ignore[attr-defined]
        page, site = await self.require_page(page_id)  # type: ignore[attr-defined]
        expected = v.integer(body, "revision", 1, 2_000_000_000)
        if expected is None:
            raise SiteError("revision is required", 400, "revision")
        if expected != page["revision"]:
            raise SiteError("the page was changed by someone else; reload it", 409, "revision", "conflict")
        nxt = dict(page)
        title = v.text(body, "title", 200, required=body.get("title") is not None)
        if title:
            nxt["title"] = title
        if body.get("slug") is not None:
            slug = v.text(body, "slug", 100)
            if page["id"] == site["homePageId"]:
                if slug != "":
                    raise SiteError("the slug of the home page cannot be changed", 400, "slug", "home_page")
            elif slug != page["slug"]:
                pages = await self.store.list_pages(site["id"])  # type: ignore[attr-defined]
                paths = self._paths_of(pages)
                parent_path = paths.get(page["parentId"], "/") if page["parentId"] else "/"
                self._check_slug(slug, page["parentId"], parent_path)
                if any(p["id"] != page["id"] and p["parentId"] == page["parentId"] and p["slug"] == slug for p in pages):
                    raise SiteError("another page in this place has this slug", 409, "slug", "slug_taken")
                self._check_path_lengths([{**p, "slug": slug} if p["id"] == page["id"] else p for p in pages], "slug")
                nxt["slug"] = slug
        layout = self._read_layout(body)
        if layout:
            nxt["layout"] = layout
        page_kind = self._read_page_kind(body, {"kind": page["kind"], "itemCollection": page["itemCollection"]})
        kind_changed = page_kind["kind"] != page["kind"] or page_kind["itemCollection"] != page["itemCollection"]
        if kind_changed and page_kind["kind"] == "item":
            if page["id"] == site["homePageId"]:
                raise SiteError("the home page cannot be an item page", 400, "kind", "home_page")
            everything = await self.store.list_pages(site["id"])  # type: ignore[attr-defined]
            if any(p["parentId"] == page["id"] for p in everything):
                raise SiteError("a page with child pages cannot be an item page", 409, "kind", "has_children")
            if page["kind"] != "item":
                self._check_one_item_page(everything, page["parentId"], page["id"], "kind")
        nxt["kind"] = page_kind["kind"]
        nxt["itemCollection"] = page_kind["itemCollection"]
        # A changed kind or collection checks the (possibly unchanged) document again: data-text and data-image belong to item
        # pages, tokens to their collection
        if "document" in body or kind_changed:
            nxt["document"] = await self._check_document(
                site["id"], body["document"] if "document" in body else nxt["document"], page_kind)
        seo = await self._read_seo(site["id"], body, {
            "title": page["seoTitle"], "description": page["seoDescription"], "ogImageMediaId": page["seoOgImageMediaId"],
            "canonicalUrl": page["seoCanonicalUrl"], "noindex": page["seoNoindex"]})
        nxt["seoTitle"] = seo["title"]
        nxt["seoDescription"] = seo["description"]
        nxt["seoOgImageMediaId"] = seo["ogImageMediaId"]
        nxt["seoCanonicalUrl"] = seo["canonicalUrl"]
        nxt["seoNoindex"] = seo["noindex"]
        in_sitemap = v.boolean(body, "inSitemap")
        if in_sitemap is not None:
            nxt["inSitemap"] = in_sitemap
        chrome = await self._read_page_chrome(site["id"], body, {"header": page["header"], "footer": page["footer"]})
        nxt["header"] = chrome["header"]
        nxt["footer"] = chrome["footer"]
        now = self.iso()  # type: ignore[attr-defined]
        nxt["revision"] = page["revision"] + 1
        nxt["updatedAt"] = now
        nxt["updatedBy"] = actor_name(caller)
        await self._write_page(nxt, create=False, expected_revision=page["revision"], revision={
            "pageId": page_id, "revision": nxt["revision"], "snapshot": snapshot_of(nxt), "createdAt": now,
            "createdBy": actor_name(caller)})
        verb = "restored" if action == "restore" else "saved"
        await self.audit(f"site.page.{action}", caller, f"page:{page_id}",  # type: ignore[attr-defined]
                         f'Page "{nxt["title"]}" {verb} (revision {nxt["revision"]})',
                         {"siteId": site["id"], "pageId": page_id, "revision": nxt["revision"]})
        self.emit_later("site:page-saved", site, {"pageId": page_id, "title": nxt["title"], "slug": nxt["slug"], "revision": nxt["revision"],  # type: ignore[attr-defined]
                                                  "action": "restore" if action == "restore" else "update"})
        return await self._page_view(nxt)

    # -- delete and move

    async def delete_page(self, page_id: str, caller: SiteCaller) -> None:
        self.require(caller, SitePermissions.EDIT)  # type: ignore[attr-defined]
        _, first_site = await self.require_page(page_id)  # type: ignore[attr-defined]
        async with self.locked(f"pages:{first_site['id']}"):  # type: ignore[attr-defined]
            page, site = await self.require_page(page_id)  # type: ignore[attr-defined]
            if page["id"] == site["homePageId"]:
                raise SiteError("the home page cannot be deleted", 409, None, "home_page")
            pages = await self.store.list_pages(site["id"])  # type: ignore[attr-defined]
            if any(p["parentId"] == page_id for p in pages):
                raise SiteError("the page has child pages; move or delete them first", 409, None, "has_children")
            if page["status"] == "published":
                raise SiteError("the page is published; unpublish it first", 409, None, "published")
            await self.store.delete_page(page_id)  # type: ignore[attr-defined]
            await self.audit("site.page.delete", caller, f"page:{page_id}", f'Page "{page["title"]}" deleted',  # type: ignore[attr-defined]
                             {"siteId": site["id"], "pageId": page_id})

    async def move_page(self, page_id: str, body: Any, caller: SiteCaller) -> Json:
        self.require(caller, SitePermissions.EDIT)  # type: ignore[attr-defined]
        _, first_site = await self.require_page(page_id)  # type: ignore[attr-defined]
        async with self.locked(f"pages:{first_site['id']}"):  # type: ignore[attr-defined]
            return await self._move_page_unlocked(page_id, body, caller)

    async def _move_page_unlocked(self, page_id: str, body: Any, caller: SiteCaller) -> Json:
        if not isinstance(body, dict):
            raise SiteError("the body must be a JSON object")
        self.require(caller, SitePermissions.EDIT)  # type: ignore[attr-defined]
        page, site = await self.require_page(page_id)  # type: ignore[attr-defined]
        if page["id"] == site["homePageId"]:
            raise SiteError("the home page cannot be moved", 400, None, "home_page")
        raw_parent = body.get("parentId")
        if raw_parent is not None and not isinstance(raw_parent, str):
            raise SiteError("parentId must be a page id or null", 400, "parentId")
        parent_id = raw_parent or ""
        position = v.integer(body, "position", 0, 100_000)
        position = _MAX_SAFE_INTEGER if position is None else position
        pages = await self.store.list_pages(site["id"])  # type: ignore[attr-defined]
        by_id = {p["id"]: p for p in pages}
        parent = by_id.get(parent_id) if parent_id else None
        if parent_id and not parent:
            raise SiteError("the parent page does not exist in this site", 400, "parentId", "unknown_page")
        if parent and parent["id"] == site["homePageId"]:
            raise SiteError("the home page cannot have child pages", 400, "parentId", "home_page")
        if parent and parent["kind"] == "item":
            raise SiteError("an item page has no child pages", 400, "parentId", "invalid_parent")
        walker, hops = parent, 0
        while walker and hops < 100:
            if walker["id"] == page["id"]:
                raise SiteError("a page cannot be moved into itself or its own descendants", 400, "parentId", "invalid_parent")
            walker = by_id.get(walker["parentId"]) if walker["parentId"] else None
            hops += 1

        def height(p: Record, depth: int = 1) -> int:
            return max((height(c, depth + 1) for c in pages if c["parentId"] == p["id"]), default=depth)

        if (self._depth_of(by_id, parent) if parent else 0) + height(page) > LIMITS.MAX_DEPTH:
            raise SiteError(f"pages are at most {LIMITS.MAX_DEPTH} levels deep", 400, "parentId", "too_deep")
        if page["kind"] == "item":
            self._check_one_item_page(pages, parent_id, page["id"], "parentId")
        paths = self._paths_of(pages)
        parent_path = paths[parent["id"]] if parent else "/"
        self._check_slug(page["slug"], parent_id, parent_path)
        if any(p["id"] != page["id"] and p["parentId"] == parent_id and p["slug"] == page["slug"] for p in pages):
            raise SiteError("another page in the new place has this slug", 409, "slug", "slug_taken")
        self._check_path_lengths([{**p, "parentId": parent_id} if p["id"] == page["id"] else p for p in pages], "parentId")
        target = _order([p for p in pages if p["parentId"] == parent_id and p["id"] != page["id"]])
        index = min(position, len(target))
        target.insert(index, page)
        moves = [{"id": p["id"], "parentId": parent_id, "position": i,
                  "touch": p["id"] == page["id"] and page["parentId"] != parent_id} for i, p in enumerate(target)]
        if page["parentId"] != parent_id:
            old = _order([p for p in pages if p["parentId"] == page["parentId"] and p["id"] != page["id"]])
            moves.extend({"id": p["id"], "parentId": page["parentId"], "position": i, "touch": False}
                         for i, p in enumerate(old))
        try:
            await self.store.move_pages(moves, self.iso(), actor_name(caller))  # type: ignore[attr-defined]
        except StoreConflictError:
            raise SiteError("another page in the new place has this slug", 409, "slug", "slug_taken") from None
        # Node reports min(position, len(others) - 1) here, which is -1 or one less than the real index when the page is last
        await self.audit("site.page.move", caller, f"page:{page_id}", f'Page "{page["title"]}" moved',  # type: ignore[attr-defined]
                         {"siteId": site["id"], "pageId": page_id, "parentId": parent_id or None, "position": index})
        return await self._page_view(page)

    async def duplicate_page(self, page_id: str, caller: SiteCaller) -> Json:
        self.require(caller, SitePermissions.EDIT)  # type: ignore[attr-defined]
        _, first_site = await self.require_page(page_id)  # type: ignore[attr-defined]
        async with self.locked(f"pages:{first_site['id']}"):  # type: ignore[attr-defined]
            return await self._duplicate_page_unlocked(page_id, caller)

    async def _duplicate_page_unlocked(self, page_id: str, caller: SiteCaller) -> Json:
        self.require(caller, SitePermissions.EDIT)  # type: ignore[attr-defined]
        page, site = await self.require_page(page_id)  # type: ignore[attr-defined]
        if page["id"] == site["homePageId"]:
            raise SiteError("the home page cannot be duplicated", 400, None, "home_page")
        pages = await self.store.list_pages(site["id"])  # type: ignore[attr-defined]
        if len(pages) >= LIMITS.MAX_PAGES_PER_SITE:
            raise SiteError(f"a site has at most {LIMITS.MAX_PAGES_PER_SITE} pages", 409, None, "too_many_pages")
        # The copy lands under the same parent, so copying an item page is always refused (409 item_page_exists)
        if page["kind"] == "item":
            self._check_one_item_page(pages, page["parentId"], "", "kind")
        siblings = [p for p in pages if p["parentId"] == page["parentId"]]
        slug = await unique_slug(page["slug"], lambda s: any(p["slug"] == s for p in siblings))
        now = self.iso()  # type: ignore[attr-defined]
        dup: Record = {
            **copy.deepcopy(page), "id": new_id(), "slug": slug, "title": copy_name(page["title"], [], 200),
            "position": max((p["position"] + 1 for p in siblings), default=0), "status": "draft",
            "publishedRevision": None, "publishedAt": None, "revision": 1, "createdAt": now, "updatedAt": now,
            "createdBy": actor_name(caller), "updatedBy": actor_name(caller),
        }
        paths = self._paths_of(pages)
        self._check_slug(slug, page["parentId"], paths.get(page["parentId"], "/") if page["parentId"] else "/")
        await self._write_page(dup, create=True, revision={
            "pageId": dup["id"], "revision": 1, "snapshot": snapshot_of(dup), "createdAt": now,
            "createdBy": actor_name(caller)})
        await self.audit("site.page.create", caller, f"page:{dup['id']}",  # type: ignore[attr-defined]
                         f'Page "{dup["title"]}" created by duplicating "{page["title"]}"',
                         {"siteId": site["id"], "pageId": dup["id"], "from": page_id})
        self.emit_later("site:page-saved", site, {"pageId": dup["id"], "title": dup["title"], "slug": dup["slug"], "revision": dup["revision"], "action": "duplicate"})  # type: ignore[attr-defined]
        return await self._page_view(dup)

    # -- revisions

    async def list_revisions(self, page_id: str, query: Any) -> Json:
        await self.require_page(page_id)  # type: ignore[attr-defined]
        p = v.page_params(query)
        return await self.store.list_revisions(page_id, p["skip"], p["size"])  # type: ignore[attr-defined]

    async def get_revision(self, page_id: str, revision: int) -> Json:
        await self.require_page(page_id)  # type: ignore[attr-defined]
        r = await self.store.get_revision(page_id, revision)  # type: ignore[attr-defined]
        if not r:
            raise SiteError("revision not found", 404)
        # An old snapshot has no header and footer (``default``) and may hold a document of before normalization: both are answered
        # in today's shape (the stored snapshot is never rewritten)
        snap = r["snapshot"]
        return {"revision": r["revision"], "createdAt": r["createdAt"], "createdBy": r["createdBy"],
                "snapshot": {**snap, "document": normalize_document(snap["document"], load_catalog()),
                             "header": snap.get("header") or "default", "footer": snap.get("footer") or "default"}}

    async def restore_revision(self, page_id: str, revision: int, caller: SiteCaller) -> Json:
        """A restore is an update from the snapshot (a new revision)."""
        self.require(caller, SitePermissions.EDIT)  # type: ignore[attr-defined]
        page, _ = await self.require_page(page_id)  # type: ignore[attr-defined]
        r = await self.store.get_revision(page_id, revision)  # type: ignore[attr-defined]
        if not r:
            raise SiteError("revision not found", 404)
        s = r["snapshot"]
        return await self.update_page(page_id, {
            "revision": page["revision"], "title": s["title"], "slug": s["slug"], "layout": s["layout"],
            "document": s["document"], "seo": s["seo"], "inSitemap": s["inSitemap"],
            "header": s.get("header") or "default", "footer": s.get("footer") or "default"}, caller, "restore")
