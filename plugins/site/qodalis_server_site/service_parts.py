"""The parts of a site (headers, footers, shared sections, snippets, templates), the documents of a site and where things are
used (the Node plugin's ``service.ts``, sections ``parts`` and ``usage``; CHOICES.md "Phase 4 rules").  A mixin of
:class:`qodalis_server_site.service.SiteService`: it uses the plumbing of :class:`SiteServiceBase` and, from the pages
mixin, ``_paths_of`` and ``_check_document``."""

from __future__ import annotations

import copy
import unicodedata
from typing import Any, Callable, Optional

from . import inputs as v
from .bundle import collect_refs
from .model import (
    BUILTIN_PART_PREFIX, BUNDLE_PART_KINDS, LIMITS, PART_KINDS, Record, RevisionConflictError, SiteError, SitePermissions,
    StoreConflictError, new_id,
)
from .names import clean_name, code_unit_key, copy_name, name_key
from .service_base import ID_PATTERN, SiteCaller, actor_name
from .theme import palette_ids_of

Json = dict[str, Any]

_CHROME_KINDS = ("header", "footer")


def _is_chrome(kind: str) -> bool:
    return kind in _CHROME_KINDS


class SitePartsMixin:
    # ------------------------------------------------------------ the parts the engine knows

    async def _parts_map(self, site_id: str) -> Json:
        """The parts the engine knows (header, footer, shared) of a site as ``{id: {kind}}``: what ``validate_document`` and
        ``validate_chrome`` take as ``parts``."""
        return {p["id"]: {"kind": p["kind"]} for p in await self.store.list_parts(site_id)  # type: ignore[attr-defined]
                if p["kind"] in BUNDLE_PART_KINDS}

    # ------------------------------------------------------------ documents and usage

    async def _published_revisions(self, pages: list[Record]) -> dict[str, Record]:
        """The published revisions of the pages whose published revision is not the current one: one batched read (chunks of the
        store), by page id."""
        wanted = [p for p in pages if p["publishedRevision"] is not None and p["publishedRevision"] != p["revision"]]
        if not wanted:
            return {}
        found = await self.store.get_revisions(  # type: ignore[attr-defined]
            [{"pageId": p["id"], "revision": p["publishedRevision"]} for p in wanted])
        by_key = {(r["pageId"], r["revision"]): r for r in found}
        out: dict[str, Record] = {}
        for p in wanted:
            r = by_key.get((p["id"], p["publishedRevision"]))
            if r:
                out[p["id"]] = r
        return out

    async def _documents_of(self, site_id: str) -> list[Json]:
        """The documents of a site and where each is used: pages (the draft and, when it differs, the published revision) and
        parts.  Each entry: ``{page?, part?, documents, chrome: [(header|footer, value)], og}``."""
        pages = await self.store.list_pages(site_id)  # type: ignore[attr-defined]
        paths = self._paths_of(pages)  # type: ignore[attr-defined]
        olds = await self._published_revisions(pages)
        out: list[Json] = []
        for p in pages:
            documents = [p["document"]]
            og = [p["seoOgImageMediaId"]]
            chrome = [("header", p["header"]), ("footer", p["footer"])]
            r = olds.get(p["id"])
            if r:
                snap = r["snapshot"]
                documents.append(snap["document"])
                og.append((snap.get("seo") or {}).get("ogImageMediaId"))
                chrome.extend([("header", snap.get("header") or "default"), ("footer", snap.get("footer") or "default")])
            out.append({"page": {"id": p["id"], "title": p["title"], "path": paths.get(p["id"], "/")},
                        "documents": documents, "chrome": chrome, "og": og})
        for part in await self.store.list_parts(site_id):  # type: ignore[attr-defined]
            out.append({"part": part, "documents": [part["document"]], "chrome": [], "og": []})
        return out

    async def _usage_of(self, site_id: str, matches: Callable[[dict, Optional[str]], bool],
                        site_fields: Optional[list[tuple[str, Optional[str]]]] = None) -> Json:
        """``{pages, parts, siteFields}``: the pages whose current or published revision matches, the parts whose document matches,
        and (``site_fields``) where the site itself points."""
        used: list[Json] = []
        used_parts: list[Json] = []
        for d in await self._documents_of(site_id):
            if not any(matches(collect_refs(doc), d["og"][i] if i < len(d["og"]) else None)
                       for i, doc in enumerate(d["documents"])):
                continue
            if "page" in d:
                used.append(d["page"])
            else:
                used_parts.append({"id": d["part"]["id"], "name": d["part"]["name"], "kind": d["part"]["kind"]})
        return {"pages": used, "parts": used_parts,
                "siteFields": [name for name, value in (site_fields or []) if value is not None]}

    async def media_usage(self, media_id: str) -> Json:
        media = await self._require_media(media_id)  # type: ignore[attr-defined]
        site = await self.require_site(media["siteId"])  # type: ignore[attr-defined]
        custom = ((site["theme"].get("fonts") or {}).get("custom") if isinstance(site["theme"], dict)
                  and isinstance(site["theme"].get("fonts"), dict) else None) or []
        font = any(isinstance(f, dict) and f.get("media") == media_id for f in custom) if isinstance(custom, list) else False
        return await self._usage_of(
            media["siteId"], lambda refs, og: media_id in refs["media"] or og == media_id,
            [("logoMediaId", media_id if site["logoMediaId"] == media_id else None),
             ("faviconMediaId", media_id if site["faviconMediaId"] == media_id else None),
             ("theme", media_id if font else None)])

    async def _menu_is_design(self, site: Record, menu_id: str) -> bool:
        """A menu is part of the site's design when the site uses it as its header or footer menu or a ``menu`` block of a header or
        footer part shows it (any such part, active or not)."""
        if site["headerMenuId"] == menu_id or site["footerMenuId"] == menu_id:
            return True
        return any(_is_chrome(p["kind"]) and menu_id in collect_refs(p["document"])["menus"]
                   for p in await self.store.list_parts(site["id"]))  # type: ignore[attr-defined]

    async def part_usage(self, part_id: str) -> Json:
        part, site = await self._require_part(part_id)
        return await self._part_usage_of(site, part["id"])

    async def _part_usage_of(self, site: Record, part_id: str) -> Json:
        """Where a part is used: the site's header and footer, the header and footer of pages (draft and published), ``shared``
        blocks of pages and parts."""
        pages: list[Json] = []
        parts: list[Json] = []
        for d in await self._documents_of(site["id"]):
            uses = {where for where, value in d["chrome"] if value == part_id}
            if any(part_id in collect_refs(doc)["parts"] for doc in d["documents"]):
                uses.add("block")
            if not uses:
                continue
            if "page" in d:
                pages.append({**d["page"], "uses": sorted(uses)})
            elif d["part"]["id"] != part_id:
                parts.append({"id": d["part"]["id"], "name": d["part"]["name"], "kind": d["part"]["kind"]})
        return {"pages": pages, "parts": parts, "siteFields": [f for f in ("header", "footer") if site[f] == part_id]}

    async def _check_palette_removal(self, site: Record, theme: Any) -> None:
        """A theme that no longer has a palette colour some page or part still uses is refused (409 ``in_use``, the usage lists
        them): nothing is broken silently."""
        removed = palette_ids_of(site["theme"]) - palette_ids_of(theme)
        if not removed:
            return
        pages: list[Json] = []
        parts: list[Json] = []
        palette: set[str] = set()
        for d in await self._documents_of(site["id"]):
            used: set[str] = set()
            for doc in d["documents"]:
                used |= collect_refs(doc)["palettes"] & removed
            if not used:
                continue
            palette |= used
            if "page" in d:
                pages.append(d["page"])
            else:
                parts.append({"id": d["part"]["id"], "name": d["part"]["name"], "kind": d["part"]["kind"]})
        if palette:
            raise SiteError("a palette colour in use cannot be removed from the theme", 409, "theme", "in_use",
                            {"usage": {"pages": pages, "parts": parts, "siteFields": [], "palette": sorted(palette)}})

    # ------------------------------------------------------------ parts

    @staticmethod
    def _part_summary(p: Record) -> Json:
        return {"id": p["id"], "siteId": p["siteId"], "kind": p["kind"], "name": p["name"], "revision": p["revision"],
                "createdAt": p["createdAt"], "updatedAt": p["updatedAt"], "createdBy": p["createdBy"],
                "updatedBy": p["updatedBy"]}

    def _part_json(self, p: Record) -> Json:
        from .documents import load_catalog, normalize_document
        return {**self._part_summary(p), "document": normalize_document(p["document"], load_catalog())}

    async def _require_part(self, part_id: str) -> tuple[Record, Record]:
        """``(part, site)``; an id that starts with ``builtin-`` never exists."""
        part = (await self.store.get_part(part_id)  # type: ignore[attr-defined]
                if ID_PATTERN.fullmatch(part_id or "") and not part_id.startswith(BUILTIN_PART_PREFIX) else None)
        if not part:
            raise SiteError("part not found", 404)
        return part, await self.require_site(part["siteId"])  # type: ignore[attr-defined]

    async def list_parts(self, site_id: str, query: Any) -> Json:
        await self.require_site(site_id)  # type: ignore[attr-defined]
        kind = v.query_string(query, "kind")
        if kind is not None and kind not in PART_KINDS:
            raise SiteError(f"kind must be one of: {', '.join(PART_KINDS)}", 400, "kind", "invalid_kind")
        q_text = v.query_string(query, "q")
        q = None if q_text is None else name_key(q_text)
        # The order is the same on every store: the stored name in code unit order, then the id
        parts = [p for p in await self.store.list_parts(site_id)  # type: ignore[attr-defined]
                 if (kind is None or p["kind"] == kind) and (not q or q in name_key(p["name"]))]
        parts.sort(key=lambda p: (code_unit_key(p["name"]), code_unit_key(p["id"])))
        paged = self.paged(parts, query)  # type: ignore[attr-defined]
        return {"items": [self._part_summary(p) for p in paged["items"]], "total": paged["total"]}

    async def get_part(self, part_id: str) -> Json:
        return self._part_json((await self._require_part(part_id))[0])

    async def _check_part_document(self, site_id: str, kind: str, value: Any, catalog: Optional[Json] = None) -> Json:
        """A part's document, validated as the document of a part of its kind (a snippet and a template as page documents); ``catalog``: the
        catalogue to check against (a theme's own, when its parts are being added)."""
        return await self._check_document(  # type: ignore[attr-defined]
            site_id, value, None, kind if kind in BUNDLE_PART_KINDS else None, catalog)

    @staticmethod
    def _read_part_name(body: Json, create: bool) -> Optional[str]:
        """A part's name: trimmed, NFC, at most 100 code points (required on create; on update absent means unchanged, null and ''
        are 400)."""
        name = v.text(body, "name", 100, required=create or "name" in body)
        if not name:
            return None
        nfc = unicodedata.normalize("NFC", name)
        if len(nfc) > 100:
            raise SiteError("name is longer than 100 characters", 400, "name")
        return nfc

    @staticmethod
    def _check_part_name(all_parts: list[Record], kind: str, name: str, except_id: str) -> None:
        key = name_key(name)
        if any(p["id"] != except_id and p["kind"] == kind and name_key(p["name"]) == key for p in all_parts):
            raise SiteError(f'a {kind} part named "{name}" exists already', 409, "name", "name_taken")

    async def _write_part(self, part: Record, *, create: bool, expected_revision: Optional[int] = None) -> None:
        try:
            await self.store.save_part(part, create=create, expected_revision=expected_revision)  # type: ignore[attr-defined]
            if create:
                self.on_undo(lambda: self.store.delete_part(part["id"]))  # type: ignore[attr-defined]
        except RevisionConflictError:
            raise SiteError("the part was changed by someone else; reload it", 409, "revision", "conflict") from None
        except StoreConflictError as err:
            raise SiteError(f"the part could not be saved: a {err.what} exists already", 409, None, "conflict") from None

    async def create_part(self, site_id: str, body: Any, caller: SiteCaller) -> Json:
        self.require(caller, SitePermissions.EDIT)  # type: ignore[attr-defined]
        await self.require_site(site_id)  # type: ignore[attr-defined]
        async with self._lock_site(site_id):  # type: ignore[attr-defined]
            if not isinstance(body, dict):
                raise SiteError("the body must be a JSON object")
            kind = body.get("kind")
            if not isinstance(kind, str) or kind not in PART_KINDS:
                raise SiteError(f"kind is required: one of {', '.join(PART_KINDS)}", 400, "kind", "invalid_kind")
            # A header or footer is the site's design; the other kinds are content
            if _is_chrome(kind):
                self.require(caller, SitePermissions.DESIGN)  # type: ignore[attr-defined]
            name = self._read_part_name(body, True)
            assert name is not None
            all_parts = await self.store.list_parts(site_id)  # type: ignore[attr-defined]
            if len(all_parts) >= LIMITS.MAX_PARTS:
                raise SiteError(f"a site has at most {LIMITS.MAX_PARTS} parts", 409, None, "too_many_parts")
            self._check_part_name(all_parts, kind, name, "")
            if "document" not in body:
                raw_document: Any = {"version": 1, "blocks": []}
            else:
                raw_document = body["document"]
            document = await self._check_part_document(site_id, kind, raw_document)
            now = self.iso()  # type: ignore[attr-defined]
            part: Record = {"id": new_id(), "siteId": site_id, "kind": kind, "name": name, "document": document,
                            "revision": 1, "createdAt": now, "updatedAt": now, "createdBy": actor_name(caller),
                            "updatedBy": actor_name(caller)}
            await self._write_part(part, create=True)
            await self.audit("site.part.create", caller, f"part:{part['id']}",  # type: ignore[attr-defined]
                             f'Part "{name}" ({kind}) created', {"siteId": site_id, "partId": part["id"], "kind": kind})
            return self._part_json(part)

    async def update_part(self, part_id: str, body: Any, caller: SiteCaller) -> Json:
        # The permission first, before anything about the part is looked up
        self.require(caller, SitePermissions.EDIT)  # type: ignore[attr-defined]
        first, first_site = await self._require_part(part_id)
        # A header or footer is the site's design (the kind of a part never changes, so this needs no second look inside the lock)
        if _is_chrome(first["kind"]):
            self.require(caller, SitePermissions.DESIGN)  # type: ignore[attr-defined]
        async with self._lock_site(first_site["id"]):  # type: ignore[attr-defined]
            if not isinstance(body, dict):
                raise SiteError("the body must be a JSON object")
            part, site = await self._require_part(part_id)
            if body.get("revision") is None:
                raise SiteError("revision is required", 400, "revision", "revision_required")
            expected = v.integer(body, "revision", 1, 2_000_000_000)
            if "kind" in body and body["kind"] != part["kind"]:
                raise SiteError("the kind of a part cannot be changed", 400, "kind", "immutable")
            nxt = copy.deepcopy(part)
            name = self._read_part_name(body, False)
            if name:
                self._check_part_name(await self.store.list_parts(site["id"]), part["kind"], name, part["id"])  # type: ignore[attr-defined]
                nxt["name"] = name
            if "document" in body:
                nxt["document"] = await self._check_part_document(site["id"], part["kind"], body["document"])
            nxt["revision"] = part["revision"] + 1
            nxt["updatedAt"] = self.iso()  # type: ignore[attr-defined]
            nxt["updatedBy"] = actor_name(caller)
            await self._write_part(nxt, create=False, expected_revision=expected)
            await self.audit("site.part.update", caller, f"part:{part_id}",  # type: ignore[attr-defined]
                             f'Part "{nxt["name"]}" saved (revision {nxt["revision"]})',
                             {"siteId": site["id"], "partId": part_id, "kind": part["kind"], "revision": nxt["revision"]})
            return self._part_json(nxt)

    async def duplicate_part(self, part_id: str, caller: SiteCaller) -> Json:
        self.require(caller, SitePermissions.EDIT)  # type: ignore[attr-defined]
        first, first_site = await self._require_part(part_id)
        if _is_chrome(first["kind"]):
            self.require(caller, SitePermissions.DESIGN)  # type: ignore[attr-defined]
        async with self._lock_site(first_site["id"]):  # type: ignore[attr-defined]
            part, site = await self._require_part(part_id)
            all_parts = await self.store.list_parts(site["id"])  # type: ignore[attr-defined]
            if len(all_parts) >= LIMITS.MAX_PARTS:
                raise SiteError(f"a site has at most {LIMITS.MAX_PARTS} parts", 409, None, "too_many_parts")
            # ``<name> (copy)``, then ``<name> (copy 2)``, ...: the name is cut by code points, the suffix never
            name = copy_name(part["name"], [p["name"] for p in all_parts if p["kind"] == part["kind"]], 100)
            now = self.iso()  # type: ignore[attr-defined]
            dup: Record = {**copy.deepcopy(part), "id": new_id(), "name": name, "revision": 1, "createdAt": now,
                           "updatedAt": now, "createdBy": actor_name(caller), "updatedBy": actor_name(caller)}
            await self._write_part(dup, create=True)
            await self.audit("site.part.create", caller, f"part:{dup['id']}",  # type: ignore[attr-defined]
                             f'Part "{name}" created by duplicating "{part["name"]}"',
                             {"siteId": site["id"], "partId": dup["id"], "from": part_id, "kind": part["kind"]})
            return self._part_json(dup)

    async def delete_part(self, part_id: str, caller: SiteCaller) -> None:
        self.require(caller, SitePermissions.EDIT)  # type: ignore[attr-defined]
        first, first_site = await self._require_part(part_id)
        if _is_chrome(first["kind"]):
            self.require(caller, SitePermissions.DESIGN)  # type: ignore[attr-defined]
        async with self._lock_site(first_site["id"]):  # type: ignore[attr-defined]
            part, site = await self._require_part(part_id)
            usage = await self._part_usage_of(site, part_id)
            if usage["pages"] or usage["parts"] or usage["siteFields"]:
                raise SiteError("the part is in use", 409, None, "in_use", {"usage": usage})
            await self.store.delete_part(part_id)  # type: ignore[attr-defined]
            await self.audit("site.part.delete", caller, f"part:{part_id}", f'Part "{part["name"]}" deleted',  # type: ignore[attr-defined]
                             {"siteId": site["id"], "partId": part_id, "kind": part["kind"]})
