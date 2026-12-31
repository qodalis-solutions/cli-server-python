"""The bundle and publishing part of the site service (the Node plugin's ``service.ts``, "bundle and publishing").

Python never renders a site: ``publish`` always answers 409 ``render_on_client``.  The client (the Console or
``site-engine publish``) asks for the bundle (``bundle``), builds it with the engine and uploads the result with
``create_version``, which checks the stamp and the build and commits the version."""

from __future__ import annotations

import asyncio
import base64
import binascii
import re
from typing import Any, Optional

from . import inputs as v
from .built_plan import site_built_plan
from .bundle import canonical_json, collect_refs, server_stamp_of, sha256_hex, wire_bundle
from .documents import load_catalog, normalize_document, validate_chrome, validate_document
from .engine import ENGINE, engine_version
from .regions import scan_regions
from .model import (
    BUNDLE_PART_KINDS, LIMITS, SITE_PUBLIC_PREFIX, Record, SiteError, SitePermissions, StoreConflictError, new_id, snapshot_of,
)
from .script_forms import check_built_scripts
from .site_scripts import script_hosts_of, site_script_bodies
from .service_base import ASSET_TYPES, BUILD_PATH, BUILD_TYPES, ID_PATTERN, THEME_ASSET, SiteCaller, actor_name, is_binary_type, item_address
from .theme_blocks import catalog_for
from .slug import slugify
from .media_type import media_url
from .warnings import clean_warnings
from .zip_writer import make_zip

Json = dict[str, Any]

_MEDIA_PATTERN = re.compile(re.escape(SITE_PUBLIC_PREFIX) + r"/media/([0-9A-Z]{26})/([A-Za-z0-9._-]+)", re.ASCII)


#: A built file of a theme or pack that is a script: the hash of its body is in its name and the server must know the script (``script_unknown``).
_SCRIPT_FILE = re.compile(r".*\.(?:m?js|cjs)", re.I | re.A | re.S)
#: The first 20 hex characters of the SHA-256 of the bytes, in the name of a built theme or pack file.
_HASH_IN_NAME = re.compile(r".*\.([0-9a-f]{20})\.[a-z0-9]+", re.A | re.S)
#: A script file a build may hold: the files of the site's own scripts (the engine's), of a theme or of a block pack.
_BUILT_SCRIPT_FILE = re.compile(r"/assets/(?:theme|pack\.[a-z0-9-]+|site)\.[0-9a-f]+\.js", re.A)
_ALLOWED_SCRIPT_FILE = re.compile(r"/assets/(?:theme|pack\.[a-z0-9-]+)\.[0-9a-f]+\.js", re.A)
_BASE64 = re.compile(r"[A-Za-z0-9+/]*={0,2}", re.A)
#: The ``.xml`` files the engine builds (``site-engine`` ``site.ts``: ``sitemap.xml``; ``robots.txt``, ``/404``, the pages, ``/assets/site.<hash12>.css``,
#: ``/assets/site.<hash20>.js``, ``/assets/theme.<hash20>.*`` and ``/assets/pack.<id>.<hash20>.*`` are the rest of its output).  Any other ``.xml`` is a
#: document type a browser may render as XHTML or SVG: a build never has one.
ENGINE_XML_FILES = frozenset({"/sitemap.xml"})
#: Markers the engine writes into a file that is not a page (the sitemap, for a dynamic list): ``<!--qs:list {json}-->``, ``<!--qs:each-->`` and their closings
_ENGINE_FILE_MARKER = re.compile(r"<!--/?qs:(?:list(?: \{[^<>]*\})?|each)-->")
#: What may never be in such a file: a script, an HTML root, or an XHTML or SVG namespace (a browser would run the file as a page)
_RUNS_IN_BROWSER = re.compile(r"<\s*script|<\s*html|<\s*svg|xmlns\s*=\s*[\"']?\s*http://www\.w3\.org/(?:1999/xhtml|2000/svg)", re.I)


def _foreign_marker(text: str) -> bool:
    """Whether the text holds a region marker other than the list markers of the sitemap."""
    return any(not _ENGINE_FILE_MARKER.fullmatch(m.group(0)) for m in re.finditer(r"<!--/?qs:[^>]*-->", text))
#: The engine's stylesheet: ``/assets/site.<first 12 hex of the SHA-256 of the CSS>.css`` (``site-engine`` ``site.ts``).
SITE_STYLESHEET = re.compile(r"/assets/site\.([0-9a-f]{12})\.css", re.A)
#: A name under ``/assets/`` that carries a hash (``<name>.<8 or more hex>.<ext>``): checked against the bytes at upload (``THEME_ASSET``, ``SITE_STYLESHEET``,
#: the scripts), or refused.  The files whose hash was checked are the only ones sent ``immutable`` (``serve.IMMUTABLE_ASSET``).
_HASHED_ASSET_NAME = re.compile(r"/assets/.*\.[0-9a-f]{8,}\.[A-Za-z0-9]+", re.A | re.S)


def script_hash(body: str) -> str:
    """The first 20 hex characters of the SHA-256 of a script's body (UTF-8): what its built address holds."""
    return sha256_hex(body)[:20]


def expected_content_type(path: str) -> Optional[str]:
    """The content type a build file's path implies: a built theme or pack file (``/assets/theme.<hash>.<ext>``) its extension's type, a last segment with no dot
    (a page, ``/``, ``/404``) is html, ``.css``, ``.xml`` and ``.txt`` their types; anything else is not a file of a site."""
    asset = THEME_ASSET.fullmatch(path)
    if asset:
        return ASSET_TYPES[asset.group(1) or asset.group(2)]
    last = path[path.rfind("/") + 1:]
    if "." not in last:
        return "text/html"
    for ext, kind in ((".css", "text/css"), (".xml", "application/xml"), (".txt", "text/plain")):
        if last.endswith(ext):
            return kind
    return None


_VIDEO_FRAMES = ("https://www.youtube-nocookie.com/", "https://player.vimeo.com/")
# JavaScript's \s: what separates tokens in a tag
_WS = " \t\n\r\f\v\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
_WS_CLASS = "[" + _WS + "]"
_SCRIPT = re.compile(r"<script(?:" + _WS_CLASS + r"|[>/]|$)", re.I | re.A)
_BASE = re.compile(r"<base(?:" + _WS_CLASS + r"|[>/])", re.I | re.A)
_META = re.compile(r"<meta\b", re.I | re.A)
_HTTP_EQUIV = re.compile(r"\bhttp-equiv", re.I | re.A)
_IFRAME = re.compile(r"<iframe\b", re.I | re.A)
_JAVASCRIPT = re.compile(r"javascript:", re.I | re.A)
_WORD = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_")
_NAME = _WORD | {":", "-"}


def stored_content_type(path: str, claimed: str) -> str:
    """What is stored and served as a build file's Content-Type: the one its path implies with ``; charset=utf-8`` (every file of a
    site is text read as UTF-8, except the bytes of a picture or font and an SVG); the parameters of the claimed type are ignored."""
    kind = expected_content_type(path) or claimed.split(";")[0].strip().lower()
    return kind if is_binary_type(kind) or kind == "image/svg+xml" else f"{kind}; charset=utf-8"


def _attribute_value(html: str, start: int, end: int, name: str) -> str:
    """The value of the first attribute called ``name`` (case-insensitive, the whole name: ``data-src`` is not ``src``) in the tag
    text ``html[start:end]``, or '' when it has none or no value.  One pass over the tag: names run to whitespace, ``=``, ``/`` or
    ``>``; a value is ``"..."``, ``'...'`` or runs to whitespace."""
    i = start
    while i < end:
        while i < end and (html[i] in _WS or html[i] == "/"):
            i += 1
        begin = i
        while i < end and html[i] not in _WS and html[i] not in "=/>":
            i += 1
        attribute = html[begin:i].lower()
        while i < end and html[i] in _WS:
            i += 1
        value = ""
        if i < end and html[i] == "=":
            i += 1
            while i < end and html[i] in _WS:
                i += 1
            quote = html[i] if i < end else ""
            if quote in ('"', "'"):
                stop = html.find(quote, i + 1, end)
                if stop == -1:
                    stop = end
                value = html[i + 1:stop]
                i = stop + 1
            else:
                value_start = i
                while i < end and html[i] not in _WS:
                    i += 1
                value = html[value_start:i]
        if attribute == name:
            return value
        if i == begin:
            i += 1
    return ""


def _javascript_attribute(html: str) -> bool:
    """A ``javascript:`` address as the value of an attribute (``name = "javascript:`` with any spaces and an optional quote),
    found from each ``javascript:`` backwards, so the time is linear in the page."""
    for m in _JAVASCRIPT.finditer(html):
        j = m.start()
        while j > 0 and html[j - 1] in _WS:
            j -= 1
        if j > 0 and html[j - 1] in "\"'":
            j -= 1
        while j > 0 and html[j - 1] in _WS:
            j -= 1
        if j == 0 or html[j - 1] != "=":
            continue
        j -= 1
        while j > 0 and html[j - 1] in _WS:
            j -= 1
        # the name before it: a run of word characters, ``:`` and ``-`` with at least one word character (a word boundary)
        while j > 0 and html[j - 1] in _NAME:
            if html[j - 1] in _WORD:
                return True
            j -= 1
    return False


def unsafe_html(html: str, scripts_checked: bool = False) -> Optional[str]:
    """What the HTML of a build never contains (case-insensitive, ASCII): a ``<script`` tag (with theme or pack scripts in the build the pages are checked by
    ``check_built_scripts`` instead, the one script form there is, which is stricter: ``scripts_checked``), a ``<meta http-equiv``, a ``<base`` tag, a
    ``javascript:`` address as an attribute value, an ``<iframe`` whose ``src`` is not on a video host of the site's CSP.  Every check
    takes time linear in the page (a tag is read once up to its ``>``)."""
    if not scripts_checked and _SCRIPT.search(html):
        return "<script>"
    pos = 0
    while True:
        m = _META.search(html, pos)
        if not m:
            break
        end = html.find(">", m.end())
        if _HTTP_EQUIV.search(html, m.end(), len(html) if end == -1 else end):
            return "http-equiv"
        if end == -1:
            break
        pos = end
    if _BASE.search(html):
        return "<base>"
    if _javascript_attribute(html):
        return "a javascript: address"
    pos = 0
    while True:
        m = _IFRAME.search(html, pos)
        if not m:
            break
        end = html.find(">", m.end())
        if end == -1:
            break  # a tag that never closes is not a tag
        value = _attribute_value(html, m.end(), end, "src").strip().lower()
        if not value.startswith(_VIDEO_FRAMES):
            return "an <iframe> outside the video hosts"
        pos = end
    return None


class SitePublishMixin:
    """Mixed into ``SiteService``; uses ``self.store``, ``self.files``, ``self.options`` and the plumbing of
    ``SiteServiceBase`` and ``self._paths_of`` of the pages mixin."""

    # -- helpers

    def _read_id_list(self, body: Json, field: str) -> list[str]:
        value = body.get(field)
        if value is None:
            return []
        if not isinstance(value, list) or any(not isinstance(x, str) for x in value):
            raise SiteError(f"{field} must be a list of page ids", 400, field)
        if len(value) > LIMITS.MAX_PAGES_PER_SITE:
            raise SiteError(f"{field} has too many pages", 400, field)
        return list(dict.fromkeys(value))

    def _media_url(self, m: Record) -> str:
        """The address a published page uses: ``?v=`` makes it change with the file (and lets a browser keep it for good)."""
        return media_url(m, True)

    async def _make_bundle(self, site: Record, *, publish: list[str], unpublish: list[str], draft: bool) -> Json:
        """The bundle of a site (the engine's input) for a publish: the pages published after the change (the ones in
        ``publish`` at their current revision, the other published ones at their published revision), or with ``draft``
        every page at its current revision.  Returns ``{bundle, pageIds}``."""
        # The look the site builds with: its theme's styles, scripts, own blocks and pictures; the catalogue then has the theme's block styles and own blocks
        found = await self.themes.bundle_theme(site["themeId"]) if site.get("themeId") else None
        chosen_theme = found["theme"] if found else None
        packs = self._bundle_packs()
        catalog = catalog_for(chosen_theme, packs)
        pages = await self.store.list_pages(site["id"])
        known = {p["id"] for p in pages}
        for field, ids in (("publish", publish), ("unpublish", unpublish)):
            unknown = next((i for i in ids if i not in known), None)
            if unknown is not None:
                raise SiteError(f"{field}: the page {unknown} does not exist in this site", 400, field, "unknown_page")
        if any(i in unpublish for i in publish):
            raise SiteError("a page cannot be in both publish and unpublish", 400, "unpublish")
        publish_set, unpublish_set = set(publish), set(unpublish)
        chosen: dict[str, Json] = {}
        for p in pages:
            include = draft or p["id"] in publish_set or (p["status"] == "published" and p["id"] not in unpublish_set)
            if not include:
                continue
            current = (draft or p["id"] in publish_set or p["publishedRevision"] is None
                       or p["publishedRevision"] == p["revision"])
            revision = None if current else await self.store.get_revision(p["id"], p["publishedRevision"])
            if revision:
                chosen[p["id"]] = {"page": p, "snapshot": revision["snapshot"], "updatedAt": revision["createdAt"]}
            else:
                chosen[p["id"]] = {"page": p, "snapshot": snapshot_of(p), "updatedAt": p["updatedAt"]}
        if not draft and site["homePageId"] not in chosen:
            raise SiteError("the home page must be published", 409, None, "home_not_published")
        paths = self._paths_of(pages, lambda p: chosen[p["id"]]["snapshot"]["slug"] if p["id"] in chosen else p["slug"])
        seen: dict[str, str] = {}
        for page_id in chosen:
            path = paths[page_id]
            if path in seen:
                raise SiteError(f"two pages would have the path {path}", 409, None, "path_conflict")
            seen[path] = page_id
        menus, forms, media, all_parts = await asyncio.gather(
            self.store.list_menus(site["id"]), self.store.list_forms(site["id"]), self.usable_media(site["id"]),
            self.store.list_parts(site["id"]))
        media = list(media.values())
        collections = await self.data.bundle_collections(site)
        part_index = {p["id"]: p for p in all_parts}
        part_kinds = {p["id"]: {"kind": p["kind"]} for p in all_parts if p["kind"] in BUNDLE_PART_KINDS}
        item_pages = {p["id"]: p["itemCollection"] for p in pages if p["kind"] == "item" and p["itemCollection"]}
        palette = (site["theme"] or {}).get("palette") if isinstance(site["theme"], dict) else None
        refs = {"mediaIds": [m["id"] for m in media], "formIds": [f["id"] for f in forms],
                "pageIds": [p["id"] for p in pages], "menuIds": [m["id"] for m in menus],
                "actionIds": [a["id"] for a in site.get("actions") or []], "parts": part_kinds,
                "paletteIds": [c["id"] for c in palette if isinstance(c, dict) and "id" in c] if isinstance(palette, list) else [],
                "collections": collections, "itemPages": item_pages}
        errors: list[Json] = []
        used_media = {x for x in (site["logoMediaId"], site["faviconMediaId"]) if x}
        # The parts the build reaches: the site's header and footer, the header and footer pages choose and the ``shared`` blocks of
        # those pages and parts
        reached: set[str] = set()

        def reach(part_id: Optional[str]) -> None:
            if part_id and part_id not in ("default", "none") and part_id in part_index and part_id not in reached:
                reached.add(part_id)
                for shared in collect_refs(normalize_document(part_index[part_id]["document"], catalog), catalog)["parts"]:
                    reach(shared)

        reach(site["header"])
        reach(site["footer"])
        for e in validate_chrome({"header": site["header"], "footer": site["footer"]}, part_kinds, site=True):
            errors.append({**e, "path": f"site.{e['path']}"})
        documents: dict[str, Json] = {}
        for entry in chosen.values():
            snapshot = entry["snapshot"]
            page_context = {"kind": entry["page"]["kind"], "itemCollection": entry["page"]["itemCollection"] or None}
            # Stored documents are normalized when they are built (rows of before phase 4 are not migrated)
            document = normalize_document(snapshot["document"], catalog)
            documents[entry["page"]["id"]] = document
            for e in validate_document(document, catalog, refs, page_context):
                errors.append({**e, "pageId": entry["page"]["id"]})
            for e in validate_chrome({"header": snapshot.get("header") or "default", "footer": snapshot.get("footer") or "default"},
                                     part_kinds):
                errors.append({**e, "pageId": entry["page"]["id"]})
            doc_refs = collect_refs(document, catalog)
            used_media |= doc_refs["media"]
            for part_id in doc_refs["parts"]:
                reach(part_id)
            reach(snapshot.get("header"))
            reach(snapshot.get("footer"))
            if snapshot["seo"].get("ogImageMediaId"):
                used_media.add(snapshot["seo"]["ogImageMediaId"])
        bundle_parts: list[Json] = []
        for part_id in sorted(reached):
            part = part_index[part_id]
            document = normalize_document(part["document"], catalog)
            for e in validate_document(document, catalog, refs, {"part": part["kind"]}):
                errors.append({**e, "partId": part["id"]})
            used_media |= collect_refs(document, catalog)["media"]
            bundle_parts.append({"id": part["id"], "kind": part["kind"], "name": part["name"], "document": document})
        fonts = ((site["theme"].get("fonts") or {}).get("custom") if isinstance(site["theme"], dict)
                 and isinstance(site["theme"].get("fonts"), dict) else None) or []
        for font in fonts if isinstance(fonts, list) else []:
            if isinstance(font, dict) and font.get("media"):
                used_media.add(font["media"])
        if errors:
            raise SiteError("a page document is not valid", 400, None, "invalid_document", {"errors": errors})

        def keep(items: list[Json]) -> list[Json]:
            out = []
            for i in items:
                if i["link"]["type"] == "page" and i["link"]["pageId"] not in chosen:
                    continue
                out.append({**i, "children": keep(i["children"])} if i.get("children") else i)
            return out

        bundle_media = {
            m["id"]: {"url": self._media_url(m), "alt": m["alt"], "width": m["width"], "height": m["height"],
                      "contentType": m["contentType"]}
            for m in media if m["id"] in used_media}
        bundle_pages = []
        for entry in chosen.values():
            page, snapshot = entry["page"], entry["snapshot"]
            seo = snapshot["seo"]
            bundle_pages.append({
                "id": page["id"], "path": paths[page["id"]], "title": snapshot["title"], "layout": snapshot["layout"],
                "document": documents[page["id"]],
                "seo": {"title": seo["title"], "description": seo["description"], "ogImageMediaId": seo["ogImageMediaId"],
                        "canonicalUrl": seo["canonicalUrl"], "noindex": seo["noindex"]},
                "inSitemap": snapshot["inSitemap"], "updatedAt": entry["updatedAt"], "kind": page["kind"],
                "itemCollection": page["itemCollection"] if page["kind"] == "item" else None,
                "header": snapshot.get("header") or "default", "footer": snapshot.get("footer") or "default"})
        bundle_pages.sort(key=lambda p: p["path"])
        bundle = {
            "engine": ENGINE,
            "site": {
                "id": site["id"], "name": site["name"], "language": site["language"], "baseUrl": site["baseUrl"],
                "basePath": site["pathPrefix"], "title": site["title"], "description": site["description"],
                "logoMediaId": site["logoMediaId"], "faviconMediaId": site["faviconMediaId"],
                "headerMenuId": site["headerMenuId"], "footerMenuId": site["footerMenuId"],
                "footerText": site["footerText"], "indexable": site["indexable"], "theme": site["theme"],
                "homePageId": site["homePageId"],
                "header": site["header"], "footer": site["footer"],
                **({"texts": site["texts"]} if site.get("texts") else {}),
                **({"scripts": site["scripts"]} if site.get("scripts") else {}),
                **({"consent": site["consent"]} if site.get("consent") else {}),
                **({"actions": site["actions"]} if site.get("actions") else {}),
                # whether this server can start a flow (without it the engine leaves the buttons out)
                "flows": self.actions.available},  # type: ignore[attr-defined]
            "pages": bundle_pages,
            "menus": [{"id": m["id"], "name": m["name"], "items": keep(m["items"])} for m in menus],
            "parts": bundle_parts,
            "forms": [{"id": f["id"], "action": f"{SITE_PUBLIC_PREFIX}/forms/{f['id']}", "fields": [{k: x[k] for k in x if k != "setByFlow"} for x in f["fields"] if not x.get("setByFlow")],
                       "submitLabel": f["submitLabel"], "successMessage": f["successMessage"],
                       "errorMessage": f["errorMessage"], "consentLabel": f["consentLabel"]} for f in forms],
            "media": bundle_media,
            "collections": collections,
        }
        if chosen_theme:
            bundle["theme"] = chosen_theme
        if packs:
            bundle["packs"] = packs
        return {"bundle": bundle, "pageIds": set(chosen), "pages": pages}

    def _bundle_packs(self) -> list[Json]:
        """The block packs of other plugins the bundle carries (the ones that are on, by id; the engine links a pack's stylesheet and script only on the pages that use
        one of its blocks).  ``known_site_scripts`` finds their scripts in the bundle."""
        return self.blocks.bundle_packs()  # type: ignore[attr-defined]

    # -- bundle and publishing

    async def bundle(self, site_id: str, body: Any, caller: SiteCaller) -> Json:
        """``POST /sites/{id}/bundle``: the bundle a client renders (with its stamp), or with ``draft`` the whole site
        at the current revisions (no stamp)."""
        b: Json = body if v.is_object(body) else {}
        site = await self.require_site(site_id)
        if v.boolean(b, "draft"):
            self.require(caller, SitePermissions.READ)
            made = await self._make_bundle(site, publish=[], unpublish=[], draft=True)
            return {"bundle": wire_bundle(made["bundle"])}
        self.require(caller, SitePermissions.PUBLISH)
        # the counter is read before the bundle is made, and goes into the stamp: a change that feeds the pages after this, whatever it is, makes the stamp stale
        source_revision = ((await self.store.get_site(site_id)) or site).get("sourceRevision") or 0
        made = await self._make_bundle(site, publish=self._read_id_list(b, "publish"),
                                       unpublish=self._read_id_list(b, "unpublish"), draft=False)
        return {"bundle": wire_bundle(made["bundle"]), "stamp": server_stamp_of(made["bundle"], source_revision)}

    async def publish(self, site_id: str, body: Any, caller: SiteCaller) -> Json:
        """``POST /sites/{id}/publish``: this server does not render, so always 409 ``render_on_client``."""
        if not v.is_object(body):
            raise SiteError("the body must be a JSON object")
        self.require(caller, SitePermissions.PUBLISH)
        await self.require_site(site_id)
        raise SiteError("this server does not render sites; build in the Console or with site-engine publish and "
                        "upload with /versions", 409, None, "render_on_client")

    async def create_version(self, site_id: str, body: Any, caller: SiteCaller) -> Json:
        """``POST /sites/{id}/versions`` (client render): the stamp must match the bundle the server makes again now."""
        if not v.is_object(body):
            raise SiteError("the body must be a JSON object")
        self.require(caller, SitePermissions.PUBLISH)
        stamp = v.text(body, "stamp", 100, required=True)

        def produce(bundle: Json, source_revision: int) -> tuple[list[Json], list[Json], list[str], list[str]]:
            # the stamp covers the counter of the changes that feed the pages (read again before the bundle is made again): a change after the client's bundle, even one that
            # leaves its bytes equal, is stale, so the version never records a value the build did not come from
            if server_stamp_of(bundle, source_revision) != stamp:
                raise SiteError("the site changed since the bundle was made; make the bundle again", 409, "stamp", "stale")
            return (self._read_uploaded_files(body.get("files")), self._read_uploaded_routes(body.get("routes")),
                    self._read_uploaded_warnings(body.get("warnings")), self._read_uploaded_hosts(body.get("scriptHosts"), bundle))

        return await self._publish_with(site_id, body, caller, produce)

    def _read_uploaded_files(self, value: Any) -> list[Json]:
        if not isinstance(value, list):
            raise SiteError("files must be a list", 400, "files", "invalid_build")
        out = []
        for f in value:
            if (not isinstance(f, dict) or not isinstance(f.get("path"), str) or not isinstance(f.get("contentType"), str)
                    or not isinstance(f.get("content"), str)):
                raise SiteError("every file needs a path, contentType and content (text)", 400, "files", "invalid_build")
            if f.get("encoding") is not None and f.get("encoding") != "base64":
                raise SiteError("the encoding of a file is absent or base64", 400, "files", "invalid_build")
            item = {"path": f["path"], "contentType": f["contentType"], "content": f["content"]}
            if f.get("encoding") == "base64":
                item["encoding"] = "base64"
            if f.get("status") is not None:
                item["status"] = f["status"]
            out.append(item)
        return out

    def _read_uploaded_warnings(self, value: Any) -> list[str]:
        """The warnings of the client's build: kept on the version (cleaned); absent or null: none."""
        if value is None:
            return []
        if not isinstance(value, list) or any(not isinstance(w, str) for w in value):
            raise SiteError("warnings must be a list of texts", 400, "warnings", "invalid_warnings")
        return clean_warnings(value)

    def _site_script_hosts(self, bundle: Json) -> set[str]:
        """The outside hosts the owner's scripts talk to: the host of an ``external`` address and the hosts of a preset (what it always uses and the host of an
        address it is given), read from ``bundle["site"]["scripts"]``."""
        return script_hosts_of((bundle.get("site") or {}).get("scripts") or [])

    def _read_uploaded_hosts(self, value: Any, bundle: Json) -> list[str]:
        """The ``scriptHosts`` of a client's build: absent means none.  A host is accepted only when the site's own scripts name it (the host of an ``external``
        address, or one a preset talks to), so that a person with ``site:publish`` cannot widen the Content-Security-Policy of the site."""
        if value is None:
            return []
        if not isinstance(value, list) or any(not isinstance(h, str) for h in value):
            raise SiteError("scriptHosts must be a list of host names", 400, "scriptHosts", "invalid_build")
        known = self._site_script_hosts(bundle)
        unknown = next((h for h in value if h not in known), None)
        if unknown is not None:
            raise SiteError(f"the host {unknown[:100]} is not used by the site's scripts", 400, "scriptHosts", "invalid_build")
        return sorted(set(value))

    @staticmethod
    def _built_bytes(f: Json, bad: Any) -> bytes:
        """The bytes of a built file: its base64 text decoded, or its text as UTF-8 (400 ``invalid_build`` when it is neither)."""
        if f.get("encoding") == "base64":
            try:
                return base64.b64decode(f["content"], validate=True)
            except (binascii.Error, ValueError):
                raise bad(f"the file {f['path']} cannot be sent as base64") from None
        try:
            return f["content"].encode("utf-8")
        except UnicodeEncodeError:
            raise bad(f"the content of {f['path']} is not valid text") from None

    def _read_uploaded_routes(self, value: Any) -> list[Json]:
        if not isinstance(value, list):
            raise SiteError("routes must be a list", 400, "routes", "invalid_build")
        out = []
        for r in value:
            if not isinstance(r, dict) or not isinstance(r.get("pageId"), str) or not isinstance(r.get("path"), str):
                raise SiteError("every route needs a pageId and a path", 400, "routes", "invalid_build")
            out.append({"pageId": r["pageId"], "path": r["path"]})
        return out

    def _site_script_bodies(self, bundle: Json) -> dict[str, str]:
        """The files a site's own scripts may be built into, by address (without the site's prefix) with their exact body: the owner's own (one file per script with
        code, and one per preset, exactly its body) and the two files of the engine (consent banner, forms)."""
        return site_script_bodies((bundle.get("site") or {}).get("scripts"))

    def _pack_script_bodies(self, bundle: Json) -> dict[str, str]:
        """``/assets/pack.<id>.<hash20>.js`` -> body, for the scripts of the block packs the bundle carries."""
        out: dict[str, str] = {}
        for pack in bundle.get("packs") or []:
            for path in pack.get("js") or []:
                found = next((f for f in pack.get("files", []) if f.get("path") == path), None)
                if found:
                    content = found.get("content")
                    body = content if isinstance(content, str) else bytes(content).decode("utf-8", "replace") if isinstance(content, (bytes, bytearray)) else None
                    if body is not None:
                        out[f"/assets/pack.{pack['id']}.{script_hash(body)}.js"] = body
        return out

    def known_site_scripts(self, bundle: Json) -> dict[str, str]:
        """The scripts this server knows for a site, by built address (``/assets/theme.<hash20>.js``, ``/assets/pack.<id>.<hash20>.js``) with their exact body:
        those of the site's theme and of the block packs it may use, as the bundle carries them (empty under ``themeScripts: deny``, and for an uploaded theme
        under ``official``: the bundle has no scripts then), the site's own scripts and the engine's two files.  A build a client uploads may hold no other script."""
        out: dict[str, str] = {}
        for js in (bundle.get("theme") or {}).get("js") or []:
            out[f"/assets/theme.{script_hash(js['content'])}.js"] = js["content"]
        out.update(self._site_script_bodies(bundle))
        out.update(self._pack_script_bodies(bundle))
        return out

    def _check_build(self, files: list[Json], routes: list[Json], bundle: Json) -> None:
        """The checks of a build ("Publishing" in the spec): files, paths, types, statuses, routes.  Every file is a client's: every script and built asset is
        checked against what the server knows."""

        def bad(message: str, field: str = "files", extra: Optional[Json] = None) -> SiteError:
            return SiteError(message, 400, field, "invalid_build", extra)

        if len(files) > LIMITS.MAX_BUILD_FILES:
            raise bad(f"a build has at most {LIMITS.MAX_BUILD_FILES} files")
        size = 0
        paths: set[str] = set()
        known = self.known_site_scripts(bundle)
        # a site whose only scripts are external (an `https` address, no file) has script tags too: `check_built_scripts` checks every page of such a build
        # against the engine's plan
        built_scripts = any(_BUILT_SCRIPT_FILE.fullmatch(f["path"]) for f in files) or any(isinstance(x, dict) and x.get("enabled") is True for x in (bundle.get("site") or {}).get("scripts") or [])
        for f in files:
            path = f["path"]
            kind = f["contentType"].split(";")[0].strip().lower()
            if kind not in BUILD_TYPES:
                raise bad(f"the content type of {path} must be one of: {', '.join(BUILD_TYPES)}")
            expected = expected_content_type(path)
            if expected is None:
                raise bad(f"the file {path} is not a kind of file a site has (a page, /404, .css, .xml or .txt)")
            if kind != expected:
                raise bad(f"the content type of {path} must be {expected}")
            if _SCRIPT_FILE.fullmatch(path):
                # a client may upload only a script this server knows, byte for byte, under the hash of its body
                if known.get(path) != f["content"]:
                    raise SiteError(f"the script {path} is not one this server knows for the site (a script of its theme or of a block pack it uses, under the hash of "
                                    "its body)", 400, "files", "script_unknown", {"path": path})
            elif THEME_ASSET.fullmatch(path):
                # a built picture, font or stylesheet: the name holds the hash of the bytes
                named = _HASH_IN_NAME.fullmatch(path)
                if named is None or sha256_hex(self._built_bytes(f, bad))[:20] != named.group(1):
                    raise bad(f"the name of {path} is not the hash of its content")
            elif SITE_STYLESHEET.fullmatch(path):
                if sha256_hex(self._built_bytes(f, bad))[:12] != SITE_STYLESHEET.fullmatch(path).group(1):  # type: ignore[union-attr]
                    raise bad(f"the name of {path} is not the hash of its content")
            elif _HASHED_ASSET_NAME.fullmatch(path):
                raise bad(f"the name of {path} carries a hash, but not one the engine makes for this kind of file")
            # An item page's file ends in the segment `[key]` (and only that segment may hold brackets)
            shown = (path[:-len("/[key]")] or "/") if path.endswith("/[key]") else path
            if (not BUILD_PATH.fullmatch(shown) or "//" in path or len(path) > LIMITS.MAX_PATH_LENGTH
                    or ".." in path.split("/")):
                raise bad(f'the file path "{path}" is not allowed')
            if path in paths:
                raise bad(f'the file path "{path}" appears twice')
            paths.add(path)
            if f.get("encoding") == "base64":
                if not is_binary_type(expected) or _BASE64.fullmatch(f["content"]) is None or len(f["content"]) % 4 != 0:
                    raise bad(f"the file {path} cannot be sent as base64: only the pictures and fonts of a theme are binary")
            elif is_binary_type(expected):
                raise bad(f"the file {path} holds bytes: send it with encoding base64")
            if expected != "text/html":
                # only an HTML page is ever filled or sent with the page policy: a region marker in any other file is an attempt to make it one
                if f.get("encoding") != "base64" and "<!--qs:" in f["content"]:
                    # the one exception: a file the engine itself fills (the sitemap lists the addresses of a dynamic list) may hold the list markers and nothing that runs
                    if path not in ENGINE_XML_FILES or _foreign_marker(f["content"]) or _RUNS_IN_BROWSER.search(f["content"]):
                        raise bad(f"the file {path} holds a region marker, which only a page may have")
                if path.endswith(".xml") and path not in ENGINE_XML_FILES:
                    raise bad(f"the file {path} is an XML document, which a site does not have (only {', '.join(sorted(ENGINE_XML_FILES))})")
            if expected == "text/html":
                problem = unsafe_html(f["content"], built_scripts)
                if problem:
                    raise bad(f"the page {path} contains {problem}, which a site never has")
                scanned = scan_regions(f["content"])
                if scanned.error:
                    raise bad(f"the page {path}: {scanned.error}")
            if "status" in f and (isinstance(f["status"], bool) or f["status"] != 404 or path != "/404"):
                raise bad(f"status is only allowed as 404 on /404 ({path})")
            # a binary file counts by its bytes, not by the length of its base64 text (a theme may hold up to 40 MB, a build at most 20)
            if f.get("encoding") == "base64":
                size += (len(f["content"]) * 3) // 4
            else:
                try:
                    size += len(f["content"].encode("utf-8"))
                except UnicodeEncodeError:
                    raise bad(f"the content of {path} is not valid text") from None
        if size > LIMITS.MAX_BUILD_BYTES:
            raise bad("a build is at most 20 MB")
        # The one script form a page may have: `<script src="<built theme or pack script>" defer></script>`; anything else (an inline script, an event attribute,
        # javascript:, ...) fails the build (the site's own files, `site.<hash>.js`, are not listed: the engine checks their tags against the plan of the page)
        base_path = bundle["site"]["basePath"]
        allowed = [f"{base_path}{f['path']}" for f in files if _ALLOWED_SCRIPT_FILE.fullmatch(f["path"]) and f["path"] in known]
        route_page = {r["path"]: r["pageId"] for r in reversed(routes)}
        for f in files:
            if expected_content_type(f["path"]) != "text/html":
                continue
            # what the engine itself plans for this page: the tags of the site's own scripts and the paths its forms post to
            page_id = route_page.get(f["path"], bundle["site"]["homePageId"])
            checked = check_built_scripts(f["content"], allowed, site_built_plan(bundle, page_id))
            if not checked["ok"]:
                raise bad(f"the page {f['path']} is not allowed: {checked.get('message') or checked.get('code')}", "files",
                          {"finding": checked.get("code") or "script_not_allowed", "path": f["path"]})
        page_by_id = {p["id"]: p for p in bundle["pages"]}
        route_pages: set[str] = set()
        route_paths: set[str] = set()
        for r in routes:
            if r["pageId"] in route_pages or r["path"] in route_paths:
                raise bad(f"the routes name the page {r['pageId']} or the path {r['path']} twice", "routes")
            route_pages.add(r["pageId"])
            route_paths.add(r["path"])
            page = page_by_id.get(r["pageId"])
            if not page:
                raise bad(f"the route of {r['pageId']} names a page that is not in the bundle", "routes")
            # An item page's own path (its name in the tree, which the engine takes in the bundle) is in no address: its route
            # is `<parent path>/[key]`
            expected = item_address(page["path"]) if page.get("kind") == "item" else page["path"]
            if expected != r["path"] or r["path"] not in paths:
                raise bad(f"the route {r['path']} has no file or is not the page's path", "routes")

    async def _publish_with(self, site_id: str, body: Json, caller: SiteCaller, produce) -> Json:
        publish = self._read_id_list(body, "publish")
        unpublish = self._read_id_list(body, "unpublish")
        note = v.text(body, "note", 500) or ""
        try:
            site, version, published, unpublished = await self._publish_locked(site_id, caller, publish, unpublish, note, produce)
        except Exception as err:
            # a refused request (403, a bad body) is not a failed publish; a build or a commit that did not work is
            if not (isinstance(err, SiteError) and (err.status == 403 or err.code == "invalid_body")):
                try:
                    site = await self.store.get_site(site_id)
                except Exception:  # noqa: BLE001
                    site = None
                if site:
                    await self.emit("site:publish-failed", site, {"error": str(err), "code": (err.code or "error") if isinstance(err, SiteError) else "error"})
            raise
        await self.audit("site.publish", caller, f"site:{site_id}",
                         f'Site "{site["name"]}" published as version {version["number"]}',
                         {"siteId": site_id, "versionId": version["id"], "number": version["number"]})
        await self.emit("site:published", site, {"versionId": version["id"], "number": version["number"], "note": version["note"], "cause": self.cause_now()})
        for page in published:
            await self.emit("site:page-published", site, {**page, "versionId": version["id"]})
        for page in unpublished:
            await self.emit("site:page-unpublished", site, {**page, "versionId": version["id"]})
        return self._version_json(version, version["id"])

    async def _publish_locked(self, site_id: str, caller: SiteCaller, publish: list[str], unpublish: list[str], note: str, produce) -> tuple:
        async with self.locked(f"publish:{site_id}"):
            site = await self.require_site(site_id)
            # read before anything the bundle is made of: a change made while the build runs raises the counter above this value, so it still counts
            source_revision = site.get("sourceRevision") or 0
            made = await self._make_bundle(site, publish=publish, unpublish=unpublish, draft=False)
            bundle, page_ids = made["bundle"], made["pageIds"]
            files, routes, warnings, script_hosts = produce(bundle, source_revision)
            self._check_build(files, routes, bundle)
            pages = made["pages"]  # the read the bundle was made from: what is published is what was bundled
            now = self.iso()
            previous = await self.store.get_version(site["activeVersionId"]) if site["activeVersionId"] else None
            redirects = await self.store.all_redirects(site_id)
            live_paths = {f["path"] for f in files}
            old_path = {r["pageId"]: r["path"] for r in (previous["routes"] if previous else [])}
            to_save: dict[str, Record] = {}
            to_delete = {r["id"] for r in redirects if r["fromPath"] in live_paths}
            moved: dict[str, str] = {}
            for r in routes:
                was = old_path.get(r["pageId"])
                if was and was != r["path"] and not was.endswith("/[key]") and not r["path"].endswith("/[key]"):
                    moved[was] = r["path"]
            for source, target in moved.items():
                if source in live_paths:
                    continue
                existing = next((r for r in redirects if r["fromPath"] == source), None)
                if existing and not existing["auto"]:
                    continue
                to_save[source] = {"id": existing["id"] if existing else new_id(), "siteId": site_id,
                                   "fromPath": source, "toPath": target, "auto": True,
                                   "createdAt": existing["createdAt"] if existing else now}
            # An automatic redirect that pointed at a path that moved follows it, so a visitor makes one hop
            for r in redirects:
                if not r["auto"] or r["id"] in to_delete or r["fromPath"] in to_save:
                    continue
                target = moved.get(r["toPath"])
                if target is None:
                    continue
                if target == r["fromPath"]:
                    to_delete.add(r["id"])
                else:
                    to_save[r["fromPath"]] = {**r, "toPath": target}
            number = (await self.store.last_version_number(site_id)) + 1
            version = {"id": new_id(), "siteId": site_id, "number": number, "createdAt": now,
                       "createdBy": actor_name(caller), "engineVersion": engine_version(),
                       "routes": sorted(routes, key=lambda r: r["path"]), "fileCount": len(files), "note": note,
                       "warnings": clean_warnings([*warnings, *await self._pack_origin_texts(bundle)]), "siteRevision": site["revision"],
                       # the counter the live pages were built from (the stamp matched it): ``rebuildNeeded`` compares it with the site's
                       "sourceRevision": source_revision,
                       # the theme and version the version was built with (kept when the theme is removed later)
                       **({"themeId": bundle["theme"]["id"], "themeVersion": bundle["theme"]["version"]} if bundle.get("theme") else {}),
                       **({"scriptHosts": script_hosts} if script_hosts else {}),
                       # the theme's source and script hashes and the identity of each owner script (activating the version checks them; serving trusts the theme by them)
                       **await self._version_meta(bundle)}
            by_page = {p["id"]: p for p in pages}
            to_publish = [i for i in publish if i in page_ids and by_page[i]["publishedRevision"] != by_page[i]["revision"]]
            path_of = {r["pageId"]: r["path"] for r in routes}
            published = [{"pageId": i, "title": by_page[i]["title"], "path": path_of.get(i), "revision": by_page[i]["revision"]} for i in to_publish]
            unpublished = [{"pageId": i, "title": by_page[i]["title"], "path": old_path.get(i)} for i in unpublish if by_page.get(i, {}).get("status") == "published"]
            saved_ids = {r["id"] for r in to_save.values()}
            try:
                await self.store.commit_publish({
                    "siteId": site_id,
                    "version": version,
                    "files": [{"path": f["path"], "contentType": stored_content_type(f["path"], f["contentType"]), "status": f.get("status", 200),
                               "content": f["content"], "etag": f'"{sha256_hex(f["content"])[:32]}"',
                               **({"encoding": "base64"} if f.get("encoding") == "base64" else {})} for f in files],
                    "publish": [{"pageId": i, "revision": by_page[i]["revision"], "at": now} for i in to_publish],
                    "unpublish": [i for i in unpublish if by_page.get(i, {}).get("status") == "published"],
                    "redirectsToSave": list(to_save.values()),
                    "redirectIdsToDelete": [i for i in to_delete if i not in saved_ids],
                    "keepVersions": max(1, self.options.keep_versions or 20),
                    # the source the version was published from (the theme's and packs' files left out): what a text or a pack change is checked against later
                    "source": canonical_json({k: val for k, val in bundle.items() if k not in ("theme", "packs")}),
                })
            except StoreConflictError as err:
                if err.what == "version number":
                    raise SiteError("another publish was made at the same moment; try again", 409, None, "conflict") from None
                raise SiteError(f"the version could not be saved: a {err.what} exists already", 409, None, "conflict") from None
        return site, version, published, unpublished

    def _version_json(self, version: Record, active_id: Optional[str]) -> Json:
        return {"id": version["id"], "siteId": version["siteId"], "number": version["number"],
                "createdAt": version["createdAt"], "createdBy": version["createdBy"],
                "engineVersion": version["engineVersion"], "fileCount": version["fileCount"], "note": version["note"],
                "warnings": version.get("warnings") or [], "active": version["id"] == active_id, "routes": version["routes"],
                **({"siteRevision": version["siteRevision"]} if version.get("siteRevision") is not None else {}),
                **({"themeId": version["themeId"], "themeVersion": version.get("themeVersion") or ""} if version.get("themeId") else {})}

    async def list_versions(self, site_id: str, query: Any) -> Json:
        site = await self.require_site(site_id)
        p = v.page_params(query)
        result = await self.store.list_versions(site_id, p["skip"], p["size"])
        return {"items": [self._version_json(x, site["activeVersionId"]) for x in result["items"]],
                "total": result["total"]}

    async def _require_version(self, version_id: str) -> tuple[Record, Record]:
        """``(version, site)``."""
        version = await self.store.get_version(version_id) if ID_PATTERN.fullmatch(version_id or "") else None
        if not version:
            raise SiteError("version not found", 404)
        return version, await self.require_site(version["siteId"])

    async def get_version(self, version_id: str) -> Json:
        version, site = await self._require_version(version_id)
        return self._version_json(version, site["activeVersionId"])

    async def activate_version(self, version_id: str, caller: SiteCaller) -> Json:
        self.require(caller, SitePermissions.PUBLISH)
        first = await self._require_version(version_id)
        # Serialised with publish (and other activations) of the same site: the active version is the one chosen last
        async with self.locked(f"publish:{first[1]['id']}"):
            version, site = await self._require_version(version_id)
            # A version that carries scripts the site does not have now (removed on purpose, maybe because they were compromised) comes back only with `site:scripts`
            extra = await self._scripts_only_in(version, site)
            if extra and not caller.can(SitePermissions.SCRIPTS):
                named = ", ".join("{} ({})".format(x["name"], x["change"]) for x in extra)
                raise SiteError(f"this version runs scripts the site no longer has ({named}); activating it needs {SitePermissions.SCRIPTS}", 403, None, "scripts_differ",
                                {"scripts": extra})
            await self.store.set_active_version(site["id"], version["id"], self.iso())
        await self.audit("site.version.activate", caller, f"version:{version_id}",
                         f'Version {version["number"]} of "{site["name"]}" activated',
                         {"siteId": site["id"], "versionId": version_id, "number": version["number"]})
        return self._version_json(version, version["id"])

    async def delete_version(self, version_id: str, caller: SiteCaller) -> None:
        self.require(caller, SitePermissions.ADMIN)
        version, site = await self._require_version(version_id)
        # under the lock of activation and publishing: the check and the delete cannot interleave with an activation of this version
        async with self.locked(f"publish:{site['id']}"):
            site = await self.require_site(site["id"])
            if site["activeVersionId"] == version_id:
                raise SiteError("the active version cannot be deleted; activate another one first", 409, None, "active_version")
            await self.store.delete_version(version_id)
        await self.audit("site.version.delete", caller, f"version:{version_id}",
                         f'Version {version["number"]} of "{site["name"]}" deleted',
                         {"siteId": site["id"], "versionId": version_id})

    async def export_version(self, version_id: str, caller: SiteCaller) -> Json:
        """The version as a zip (pages as ``<path>/index.html``) with the uploads its files use at
        ``api/qd/site/public/media/<id>/<fileName>``.  Returns ``{fileName, bytes}``."""
        self.require(caller, SitePermissions.ADMIN)
        version, site = await self._require_version(version_id)
        files = await self.store.list_version_files(version_id)
        entries: list[tuple[str, bytes]] = []
        names: set[str] = set()
        used: dict[str, None] = {}
        for f in files:
            kind = f["contentType"].split(";")[0].strip()
            if f["path"] == "/":
                name = "index.html"
            elif f["path"] == "/404":
                name = "404.html"
            elif kind == "text/html":
                name = f["path"][1:] + "/index.html"
            else:
                name = f["path"][1:]
            binary = f.get("encoding") == "base64"
            if name not in names:
                names.add(name)
                entries.append((name, base64.b64decode(f["content"]) if binary else f["content"].encode("utf-8")))
            if not binary:
                for m in _MEDIA_PATTERN.finditer(f["content"]):
                    used[m.group(1)] = None
        for media_id in used:
            media = await self.store.get_media(media_id)
            data = await self.media_bytes(media) if media and media["siteId"] == site["id"] else None
            if media and data is not None:
                entries.append((f"{media_url(media).split('?')[0][1:]}", bytes(data)))
        return {"fileName": f"{slugify(site['name']) or 'site'}-v{version['number']}.zip", "bytes": make_zip(entries)}
