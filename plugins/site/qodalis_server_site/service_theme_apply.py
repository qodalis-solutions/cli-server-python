"""Putting a theme on a site: apply (and take back with ``restore``), add pages and sections of a theme, a new site from a theme, the menus a theme's header
and footer would be bound to, and the export of a site as a theme package.  The Node plugin's ``service.ts`` (sections "the theme of a site" and "export"); the
rules are in "Themes rules" of its CHOICES.md.  A mixin of :class:`qodalis_server_site.service.SiteService`.

Apply, a new site from a theme and adding from a theme are *staged* (:meth:`SiteServiceBase.staged`): their audit entries go out only after the change
succeeded, and what they made (parts, forms, media rows and their files, pages) is taken back when it fails.  Lock order: the site lock, then the theme lock
(after the bundled install: :meth:`SiteThemesMixin.theme_lock`).  Preview and publish are the Console's (this server does not render)."""

from __future__ import annotations

import base64
import copy
import dataclasses
import re
import unicodedata
from typing import Any, Optional

from . import inputs as v
from .bundle import canonical_json, collect_refs
from .documents import normalize_document, validate_chrome
from .engine import engine_version
from .media_type import sniff_media_type
from .model import LIMITS, RevisionConflictError, SiteError, SitePermissions, new_id, snapshot_of
from .names import name_key
from .service_base import SiteCaller, actor_name
from .slug import slugify, unique_slug
from .svg_check import svg_problem
from .theme import validate_theme
from .theme_apply import (
    has_open_form, keep_site_own, map_menus, package_paths_of, remap_document, tokens_of, walk, warning,
)
from .theme_blocks import catalog_for
from .tree import for_each_block
from .theme_export import build_export, unique_ids, _js_truthy
from .themes import BASE_THEME_ID, THEME_ID_PATTERN, InstallFlags

Json = dict[str, Any]

_VERSION = re.compile(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?", re.ASCII)


def _js_string(value: Any) -> str:
    """``String(value)`` of JavaScript, for the text of a message."""
    if isinstance(value, str):
        return value
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, list):
        return ",".join("" if x is None else _js_string(x) for x in value)
    if isinstance(value, dict):
        return "[object Object]"
    return str(value)


def _without_slash(text: str) -> str:
    return text[1:] if text.startswith("/") else text


def _everyone(caller: SiteCaller) -> SiteCaller:
    """The caller for what the server does as a part of a request the person was already allowed to make (the pictures and form of a theme)."""
    return dataclasses.replace(caller, can=lambda permission: True)


def _blocks_in(document: Any) -> list[dict]:
    found: list[dict] = []
    for_each_block(document, found.append)
    return found


class SiteThemeApplyMixin:
    # ---------------------------------------------------------------- helpers

    async def _theme_catalog(self, theme_id: str) -> Json:
        """The catalogue of a theme: the engine's blocks with the block styles and own blocks of the theme (the engine's own for the built-in look)."""
        found = await self.themes.bundle_theme(theme_id)  # type: ignore[attr-defined]
        return catalog_for(found["theme"] if found else None)

    async def _used_palette(self, site: Json) -> set[str]:
        """Palette colour ids that a page, a published revision or a part of the site still uses."""
        used: set[str] = set()
        catalog = await self._catalog_of(site["id"])  # type: ignore[attr-defined]
        for d in await self._documents_of(site["id"]):  # type: ignore[attr-defined]
            for doc in d["documents"]:
                used |= collect_refs(doc, catalog)["palettes"]
        return used

    @staticmethod
    def _free_part_name(all_parts: list[Json], kind: str, base: str) -> str:
        """A free name for a part a theme adds: ``<Theme>: <Part>``, numbered when taken."""

        def clip(text: str, n: int) -> str:
            return "".join(list(unicodedata.normalize("NFC", text))[: 100 - n])

        for i in range(1, 50):
            name = clip(base, 0) if i == 1 else f"{clip(base, len(str(i)) + 3)} ({i})"
            if not any(p["kind"] == kind and name_key(p["name"]) == name_key(name) for p in all_parts):
                return name
        raise SiteError("too many parts with this name", 409, "name", "name_taken")

    async def _read_menu_choice(self, site: Json, body: Json) -> Json:
        """The menu ids of a body that names ``headerMenuId`` / ``footerMenuId``: each must be a menu of this site (400 ``unknown_menu``)."""
        out: Json = {}
        for key, field in (("header", "headerMenuId"), ("footer", "footerMenuId")):
            value = body.get(field)
            if value is None or value == "":
                continue
            if not isinstance(value, str) or ((await self.store.get_menu(value)) or {}).get("siteId") != site["id"]:  # type: ignore[attr-defined]
                raise SiteError(f"{field} must be a menu of this site", 400, field, "unknown_menu")
            out[key] = value
        return out

    async def suggest_menus(self, site: Json, asked: Optional[Json] = None) -> Json:
        """The menus a theme's header and footer menu blocks are bound to: for the header the menu asked for, else the menu the site's current header uses, else
        the site's setting, else its first menu; for the footer the one asked for, else the menu of the current footer, else the setting, else the header's.
        ``None`` only for a site with no menu at all."""
        asked = asked or {}
        menus = await self.store.list_menus(site["id"])  # type: ignore[attr-defined]
        ids = {m["id"] for m in menus}

        async def used_by(part_id: Optional[str]) -> Optional[str]:
            part = await self.store.get_part(part_id) if part_id else None  # type: ignore[attr-defined]
            found: list[str] = []
            if part:
                def visit(b: Json) -> Json:
                    settings = b.get("settings") if isinstance(b.get("settings"), dict) else {}
                    menu = settings.get("menu") if b.get("type") == "menu" else None
                    if not found and isinstance(menu, str) and menu in ids:
                        found.append(menu)
                    return b

                walk(copy.deepcopy(part["document"].get("blocks")), visit)
            return found[0] if found else None

        header = asked.get("header") or await used_by(site.get("header"))
        if not header:
            header = site["headerMenuId"] if site.get("headerMenuId") and site["headerMenuId"] in ids else (menus[0]["id"] if menus else None)
        footer = asked.get("footer") or await used_by(site.get("footer"))
        if not footer:
            footer = site["footerMenuId"] if site.get("footerMenuId") and site["footerMenuId"] in ids else header
        return {"headerMenuId": header, "footerMenuId": footer}

    async def theme_suggest(self, site_id: str, caller: SiteCaller) -> Json:
        """``GET /sites/{id}/theme/suggest``: the menus a theme's header and footer menu blocks would be bound to on this site.  Needs ``site:read``."""
        self.require(caller, SitePermissions.READ)  # type: ignore[attr-defined]
        return {"suggested": await self.suggest_menus(await self.require_site(site_id))}  # type: ignore[attr-defined]

    async def _page_links_of(self, site: Json, theme_id: str, manifest: Json) -> dict[str, str]:
        """A theme page maps to the page of the site that has the same address (the home page for ``/``)."""
        links: dict[str, str] = {}
        site_pages = await self.store.list_pages(site["id"])  # type: ignore[attr-defined]
        for page_id in manifest.get("pages") or []:
            data = await self.themes.read_json(theme_id, "pages", page_id)  # type: ignore[attr-defined]
            slug = data.get("slug") if isinstance(data, dict) else None
            found = site["homePageId"] if slug == "/" else next(
                (p["id"] for p in site_pages if p["parentId"] == "" and p["slug"] == _without_slash(_js_string(slug))), None)
            if found:
                links[page_id] = found
        return links

    async def _add_theme_chrome(self, site: Json, theme_id: str, manifest: Json, caller: SiteCaller, asked: Optional[Json] = None) -> Json:
        """The default header and footer of a theme as new parts of a site (the old parts stay in the library).  They take the site's own header and footer menus,
        never the demo ones: a menu block whose menu the site has not got is left out, with a warning.  A theme without a default header or footer (and ``base``)
        leaves the built-in one.  ``{header, footer, added, warnings}``."""
        warnings: list[Json] = []
        added: list[Json] = []
        defaults = manifest.get("defaults") or {}
        page_links: dict[str, str] = {}
        if theme_id != BASE_THEME_ID and (defaults.get("header") or defaults.get("footer")):
            page_links = await self._page_links_of(site, theme_id, manifest)
        prepared: list[Json] = []

        # Both parts are read and checked before either is written, so a footer that fails leaves no header behind
        async def make(kind: str, name: Optional[str]) -> Optional[Json]:
            if not name or theme_id == BASE_THEME_ID:
                return None
            data = await self.themes.read_json(theme_id, "parts", name)  # type: ignore[attr-defined]
            if not isinstance(data, dict) or not _js_truthy(data.get("document")) or data.get("kind") != kind:
                warnings.append(warning("part_missing", f'the theme has no {kind} "{name}"', {"kind": kind, "name": name}))
                return None
            bound = await self.suggest_menus(site, asked)
            mapped = map_menus(remap_document(data["document"], {}, page_links), {"header": bound["headerMenuId"], "footer": bound["footerMenuId"]})
            if mapped["dropped"]:
                warnings.append(warning("menu_missing", f"the {kind} of the theme has {mapped['dropped']} menu block(s) that were left out because the site has no menu",
                                        {"kind": kind, "count": mapped["dropped"]}))
            all_parts = [*(await self.store.list_parts(site["id"])), *(dict(p) for p in prepared)]  # type: ignore[attr-defined]
            if len(all_parts) >= LIMITS.MAX_PARTS:
                raise SiteError(f"a site has at most {LIMITS.MAX_PARTS} parts", 409, None, "too_many_parts")
            now = self.iso()  # type: ignore[attr-defined]
            title = data.get("name") if data.get("name") is not None else name
            part = {
                "id": new_id(), "siteId": site["id"], "kind": kind, "name": self._free_part_name(all_parts, kind, f"{manifest['name']}: {title}"),
                "document": await self._check_part_document(site["id"], kind, mapped["document"], await self._theme_catalog(theme_id)),  # type: ignore[attr-defined]
                "revision": 1, "createdAt": now, "updatedAt": now, "createdBy": actor_name(caller), "updatedBy": actor_name(caller),
            }
            prepared.append(part)
            return part

        header = await make("header", defaults.get("header"))
        footer = await make("footer", defaults.get("footer"))
        for part in prepared:
            await self._write_part(part, create=True)  # type: ignore[attr-defined]
            await self.audit("site.part.create", caller, f"part:{part['id']}", f'Part "{part["name"]}" ({part["kind"]}) created from theme {theme_id}',  # type: ignore[attr-defined]
                             {"siteId": site["id"], "partId": part["id"], "kind": part["kind"], "themeId": theme_id})
            added.append({"id": part["id"], "kind": part["kind"], "name": part["name"]})
        return {"header": header["id"] if header else None, "footer": footer["id"] if footer else None, "added": added, "warnings": warnings}

    # ---------------------------------------------------------------- apply

    async def apply_theme(self, site_id: str, body: Any, caller: SiteCaller) -> Json:
        """``POST /sites/{id}/theme``: puts a theme on a site.  ``{themeId, scheme?, tokens: 'theme'|'keep', chrome: 'theme'|'keep', revision?}`` (``tokens`` and
        ``chrome`` default to ``theme``), or ``{restore: <the undo of an earlier answer>, revision?}``.  Needs ``site:design`` (403 first).  Nothing is
        published; the site shows unpublished changes.  The answer has the site, what changed, the warnings, and ``undo``, which the same route takes back
        as ``restore``."""
        self.require(caller, SitePermissions.DESIGN)  # type: ignore[attr-defined]
        if not v.is_object(body):
            raise SiteError("the body must be a JSON object")
        await self.require_site(site_id)  # type: ignore[attr-defined]
        restore = body.get("restore")
        target = body["themeId"] if isinstance(body.get("themeId"), str) else restore["themeId"] if isinstance(restore, dict) and isinstance(restore.get("themeId"), str) else None

        async def work() -> Json:
            # All or nothing: the parts it adds, the site and their audit entries go together (a failure takes the parts back and audits nothing).
            # The theme is held while the site takes it, so that removing it cannot slip in between (lock order: the site, then the theme)
            async with self._lock_site(site_id):  # type: ignore[attr-defined]
                async with self.theme_lock(target):  # type: ignore[attr-defined]
                    return await self._apply_locked(site_id, body, caller)

        result = await self.staged(work)  # type: ignore[attr-defined]
        site, nxt, undo, warnings, added, mode = result["site"], result["next"], result["undo"], result["warnings"], result["added"], result["mode"]
        await self.audit("site.theme.apply", caller, f"site:{site_id}",  # type: ignore[attr-defined]
                         f'Theme "{nxt.get("themeId") or BASE_THEME_ID}" {"restored on" if mode == "restore" else "applied to"} "{nxt["name"]}"',
                         {"siteId": site_id, "themeId": nxt.get("themeId") or BASE_THEME_ID, "themeVersion": nxt.get("themeVersion"), "scheme": nxt.get("themeScheme")})
        await self.emit("site:theme-applied", nxt, {"themeId": nxt.get("themeId") or BASE_THEME_ID, "themeVersion": nxt.get("themeVersion"),  # type: ignore[attr-defined]
                                                    "scheme": nxt.get("themeScheme"), "change": "restore" if mode == "restore" else "apply"})
        return {
            "site": await self._site_json(nxt),  # type: ignore[attr-defined]
            "changes": {"theme": site.get("themeId") != nxt.get("themeId") or site.get("themeVersion") != nxt.get("themeVersion")
                                 or site.get("themeScheme") != nxt.get("themeScheme"),
                        "tokens": result["tokensChanged"], "chrome": result["chromeChanged"]},
            "addedParts": added, "warnings": warnings, "unpublished": True, "undo": undo,
        }

    async def _apply_locked(self, site_id: str, body: Json, caller: SiteCaller) -> Json:
        site = await self.require_site(site_id)  # type: ignore[attr-defined]
        expected = v.integer(body, "revision", 1, 2_000_000_000) if "revision" in body else None
        if expected is not None and expected != site["revision"]:
            raise SiteError("the site was changed by someone else", 409, "revision", "conflict")
        undo = {"themeId": site.get("themeId") or BASE_THEME_ID, "themeVersion": site.get("themeVersion"), "scheme": site.get("themeScheme"),
                "tokens": copy.deepcopy(site["theme"]), "header": site.get("header"), "footer": site.get("footer")}
        nxt = {**site, "hosts": list(site["hosts"])}
        warnings: list[Json] = []
        added: list[Json] = []
        tokens_changed = chrome_changed = False
        if "restore" in body:
            mode = "restore"
            r = body["restore"] if v.is_object(body["restore"]) else None
            if not r or not isinstance(r.get("themeId"), str):
                raise SiteError("restore must be the undo of an earlier answer", 400, "restore", "invalid_restore")
            record = None if r["themeId"] == BASE_THEME_ID else await self.store.get_theme(r["themeId"])  # type: ignore[attr-defined]
            if r["themeId"] != BASE_THEME_ID and not record:
                raise SiteError(f'the theme "{r["themeId"]}" is not installed any more', 409, "restore", "theme_missing")
            try:
                tokens = await self._read_theme({"theme": r.get("tokens")}, site["id"])  # type: ignore[attr-defined]
            except SiteError as err:
                # every way a restore can be wrong is invalid_restore, the tokens' too
                if err.code == "invalid_theme":
                    errs = (err.extra or {}).get("errors") or [{}]
                    raise SiteError(f"restore.tokens: {errs[0].get('message') or 'the tokens are not valid'}", 400, "restore", "invalid_restore") from err
                raise
            if not tokens:
                raise SiteError("restore needs the tokens of the earlier look", 400, "restore", "invalid_restore")
            nxt["themeId"] = None if r["themeId"] == BASE_THEME_ID else r["themeId"]
            nxt["themeVersion"] = record["version"] if record else None
            # The undo is held by the client: every value is checked as a request would be
            wanted = None if r.get("scheme") is None or r.get("scheme") == "" else r["scheme"]
            if wanted is not None:
                manifest = await self.themes.manifest_of(r["themeId"])  # type: ignore[attr-defined]
                if not isinstance(wanted, str) or len(wanted) > 40 or not any(x.get("id") == wanted for x in (manifest or {}).get("schemes") or []):
                    raise SiteError(f'the theme "{r["themeId"]}" has no colour scheme "{_js_string(wanted)[:40]}"', 400, "restore", "invalid_restore")
            nxt["themeScheme"] = wanted
            nxt["theme"] = tokens
            for key in ("header", "footer"):
                given = r.get(key)
                if given is not None and given != "" and (not isinstance(given, str) or len(given) > 40):
                    raise SiteError(f"restore.{key} must be a part id or null", 400, "restore", "invalid_restore")
                part_id = given if isinstance(given, str) and given else None
                part = await self.store.get_part(part_id) if part_id else None  # type: ignore[attr-defined]
                if part_id and not part:
                    warnings.append(warning("part_missing", f"the earlier {key} no longer exists; the built-in one is used", {"kind": key}))
                # a part of another site, or of the wrong kind, would stop the site from publishing
                if part:
                    errors = (validate_chrome({key: part["id"]}, await self._parts_map(site["id"]), site=True)  # type: ignore[attr-defined]
                              if part["siteId"] == site["id"] else [{"message": "the part belongs to another site"}])
                    if errors:
                        raise SiteError(f"restore.{key}: {errors[0]['message']}", 400, "restore", "invalid_restore")
                nxt[key] = part["id"] if part else None
            tokens_changed = canonical_json(nxt["theme"]) != canonical_json(site["theme"])
            chrome_changed = nxt["header"] != site.get("header") or nxt["footer"] != site.get("footer")
        else:
            theme_id = v.text(body, "themeId", 40, required=True)
            assert theme_id is not None
            manifest = await self.themes.manifest_of(theme_id)  # type: ignore[attr-defined]
            if not manifest:
                raise SiteError(f'the theme "{theme_id}" is not installed', 400, "themeId", "unknown_theme")
            raw = body.get("scheme")
            scheme: Any = None if raw is None or raw == "" else raw if isinstance(raw, str) else False
            if scheme is False or (scheme is not None and not any(x.get("id") == scheme for x in manifest.get("schemes") or [])):
                raise SiteError(f'the theme "{theme_id}" has no colour scheme "{_js_string(raw)}"', 400, "scheme", "unknown_scheme")
            tokens_mode = v.one_of(body, "tokens", ("theme", "keep")) or "theme"
            chrome_mode = v.one_of(body, "chrome", ("theme", "keep")) or "theme"
            mode = "apply"
            nxt["themeId"] = None if theme_id == BASE_THEME_ID else theme_id
            nxt["themeVersion"] = None if theme_id == BASE_THEME_ID else manifest["version"]
            nxt["themeScheme"] = scheme
            if tokens_mode == "theme":
                used = await self._used_palette(site)
                kept = keep_site_own(tokens_of(manifest, scheme), site["theme"], used)
                fonts = [m["id"] for m in (await self.usable_media(site["id"])).values() if m["contentType"] == "font/woff2"]  # type: ignore[attr-defined]
                errors = validate_theme(kept["tokens"], fonts)
                if errors:
                    raise SiteError(f"the tokens of the theme are not valid for this site: {errors[0]['message']}", 409, "themeId", "invalid_theme", {"errors": errors})
                if kept["keptColours"]:
                    warnings.append(warning("palette_kept", f"the palette colour(s) {', '.join(kept['keptColours'])} are still used by pages and were kept next to the theme's",
                                            {"colours": kept["keptColours"]}))
                nxt["theme"] = kept["tokens"]
                tokens_changed = canonical_json(nxt["theme"]) != canonical_json(site["theme"])
            if chrome_mode == "theme":
                chrome = await self._add_theme_chrome(site, theme_id, manifest, caller, await self._read_menu_choice(site, body))
                nxt["header"] = chrome["header"]
                nxt["footer"] = chrome["footer"]
                added = chrome["added"]
                warnings.extend(chrome["warnings"])
                chrome_changed = nxt["header"] != site.get("header") or nxt["footer"] != site.get("footer")
            # Own blocks of the old theme that this one does not have become placeholders; a block style it does not have falls back to the default look
            if site.get("themeId") and site["themeId"] != nxt["themeId"]:
                old = await self.themes.manifest_of(site["themeId"])  # type: ignore[attr-defined]
                own = [b.get("type") for b in (old or {}).get("blocks") or []]
                if own:
                    count = 0
                    for d in await self._documents_of(site["id"]):  # type: ignore[attr-defined]
                        for doc in d["documents"]:
                            for block in _blocks_in(doc):
                                if block["type"] in own:
                                    count += 1
                    if count:
                        warnings.append(warning("blocks_unavailable", f'{count} block(s) of the earlier theme "{site["themeId"]}" are not in "{theme_id}"; they show a placeholder and are left out of the built pages',
                                                {"count": count, "from": site["themeId"], "to": theme_id}))
        nxt["revision"] = site["revision"] + 1
        nxt["updatedAt"] = self.iso()  # type: ignore[attr-defined]
        try:
            await self.store.save_site(nxt, create=False, expected_revision=site["revision"])  # type: ignore[attr-defined]
        except RevisionConflictError:
            raise SiteError("the site was changed by someone else", 409, "revision", "conflict") from None
        return {"site": site, "next": nxt, "undo": undo, "warnings": warnings, "added": added, "tokensChanged": tokens_changed, "chromeChanged": chrome_changed, "mode": mode}

    # ---------------------------------------------------------------- a new site from a theme

    async def _read_new_site_theme(self, body: Json) -> Optional[Json]:
        """``themeId``, ``scheme`` and ``pages`` of a new site's request: the theme is installed and the pages are pages of it (400 otherwise); ``None`` without a
        ``themeId``."""
        if body.get("themeId") is None:
            if "pages" in body or "scheme" in body:
                raise SiteError("pages and scheme need a themeId", 400, "themeId", "required")
            return None
        theme_id = v.text(body, "themeId", 40, required=True)
        assert theme_id is not None
        manifest = await self.themes.manifest_of(theme_id)  # type: ignore[attr-defined]
        if not manifest:
            raise SiteError(f'the theme "{theme_id}" is not installed', 400, "themeId", "unknown_theme")
        raw = body.get("scheme")
        scheme = raw if isinstance(raw, str) and raw else None
        if "scheme" in body and raw is not None and raw != "" and (not isinstance(raw, str) or not any(x.get("id") == scheme for x in manifest.get("schemes") or [])):
            raise SiteError(f'the theme "{theme_id}" has no colour scheme "{_js_string(raw)}"', 400, "scheme", "unknown_scheme")
        ids = [] if body.get("pages") is None else body["pages"]
        if not isinstance(ids, list) or len(ids) > LIMITS.MAX_PAGES_PER_SITE or any(not isinstance(x, str) for x in ids) or len(set(ids)) != len(ids):
            raise SiteError("pages must be a list of page ids of the theme", 400, "pages")
        pages: list[Json] = []
        for page_id in ids:
            data = await self.themes.read_json(theme_id, "pages", page_id) if page_id in (manifest.get("pages") or []) else None  # type: ignore[attr-defined]
            if not isinstance(data, dict) or not _js_truthy(data.get("document")):
                raise SiteError(f'the theme "{theme_id}" has no page "{page_id}"', 400, "pages", "unknown_theme_page")
            pages.append({"id": page_id, "json": data})
        return {"themeId": theme_id, "manifest": manifest, "scheme": scheme, "pages": pages}

    async def _start_from_theme(self, site: Json, from_theme: Json, caller: SiteCaller) -> tuple[Json, list[Json]]:
        """The pages and the header and footer of a theme on a site that was just made.  The page ``/`` of the theme becomes the home page, the others top-level
        pages (drafts); links between them follow, and the pictures of the package are brought into the site's media folder ``theme/<id>/`` (a picture whose type
        media does not take is left empty, with the warning ``media_skipped``).  Header and footer are the theme's defaults, added as parts.
        ``(site, warnings)``."""
        warnings: list[Json] = []
        now = self.iso()  # type: ignore[attr-defined]
        nxt = {**site, "hosts": list(site["hosts"])}
        home = (await self.store.list_pages(site["id"]))[0]  # type: ignore[attr-defined]
        catalog_of_theme = await self._theme_catalog(from_theme["themeId"])
        everyone = _everyone(caller)
        theme_pages = from_theme["pages"]
        docs = [p["json"]["document"] for p in theme_pages]
        media, picture_warnings = await self._import_theme_pictures(site["id"], from_theme["themeId"], docs, everyone)
        warnings.extend(picture_warnings)
        form = await self._theme_form(site["id"], docs, everyone, False)
        warnings.extend(form["warnings"])
        # The pages: `/` is the home page; the ids are made first so that links between them resolve
        ids = {p["id"]: home["id"] if p["json"].get("slug") == "/" else new_id() for p in theme_pages}
        position = 1
        roots = await self.reserved_roots(site)
        for p in theme_pages:
            page_id = ids[p["id"]]
            is_home = page_id == home["id"]
            slug = "" if is_home else _without_slash(_js_string(p["json"]["slug"] if p["json"].get("slug") is not None else p["id"]))
            if not is_home:
                self._check_slug(slug, "", "")  # type: ignore[attr-defined]
                if slug in roots:
                    raise SiteError(f'"{slug}" is the first part of an address this server answers itself or another site uses', 400, "slug", "reserved_slug")
            document = await self._check_document(  # type: ignore[attr-defined]
                site["id"], remap_document(p["json"]["document"], media, ids, form.get("formId")), {"kind": "page", "itemCollection": ""}, None, catalog_of_theme,
                list(ids.values()))
            seo = p["json"].get("seo") if isinstance(p["json"].get("seo"), dict) else {}
            seo_title = seo.get("title") if seo.get("title") is not None else ""
            seo_description = seo.get("description") if seo.get("description") is not None else ""
            name = p["json"].get("name")
            if is_home:
                record = {**home, "title": name if name is not None else home["title"], "document": document, "seoTitle": seo_title, "seoDescription": seo_description,
                          "revision": home["revision"] + 1, "updatedAt": now}
            else:
                record = {
                    "id": page_id, "siteId": site["id"], "parentId": "", "slug": slug, "title": name if name is not None else slug, "position": position, "layout": "default",
                    "document": document, "seoTitle": seo_title, "seoDescription": seo_description, "seoOgImageMediaId": None, "seoCanonicalUrl": "", "seoNoindex": False,
                    "inSitemap": True, "header": "default", "footer": "default", "kind": "page", "itemCollection": "", "status": "draft", "publishedRevision": None,
                    "publishedAt": None, "revision": 1, "createdAt": now, "updatedAt": now, "createdBy": actor_name(caller), "updatedBy": actor_name(caller),
                }
                position += 1
            await self._write_page(record, create=not is_home, expected_revision=home["revision"] if is_home else None,  # type: ignore[attr-defined]
                                   revision={"pageId": page_id, "revision": record["revision"], "snapshot": snapshot_of(record), "createdAt": now, "createdBy": actor_name(caller)})
        chrome = await self._add_theme_chrome(nxt, from_theme["themeId"], from_theme["manifest"], caller)
        nxt["header"] = chrome["header"]
        nxt["footer"] = chrome["footer"]
        warnings.extend(chrome["warnings"])
        nxt["revision"] = site["revision"] + 1
        nxt["updatedAt"] = now
        await self.store.save_site(nxt, create=False, expected_revision=site["revision"])  # type: ignore[attr-defined]
        return nxt, warnings

    async def _import_theme_pictures(self, site_id: str, theme_id: str, docs: list[Json], everyone: SiteCaller) -> tuple[dict[str, str], list[Json]]:
        """The pictures of the package that the documents name, copied into the site's media folder ``theme/<id>/`` with the alt text of the package; a picture the
        media refuse is skipped (``media_skipped``).  ``({package path: media id}, warnings)``."""
        wanted: dict[str, Optional[str]] = {}
        for doc in docs:
            for path, alt in package_paths_of(doc).items():
                if path not in wanted:
                    wanted[path] = alt
        # `<field>Alt: ""` in the package marks the picture decorative: it stays so (a file name as alt text is worse than none for a screen reader);
        # no alt at all falls back to the file name
        media: dict[str, str] = {}
        skipped: list[str] = []
        for path, alt in wanted.items():
            data = await self.themes.file_bytes(theme_id, path)  # type: ignore[attr-defined]
            if not data or not sniff_media_type(data):
                skipped.append(path)
                continue
            name = path[path.rfind("/") + 1:]
            try:
                stored, _created = await self.upload_media(  # type: ignore[attr-defined]
                    site_id, {"buffer": data, "originalname": name}, {"alt": name} if alt is None else {"alt": alt}, everyone, f"theme/{theme_id}",
                    None if alt is None else alt == "")
                media[path] = stored["id"]
            except SiteError as err:
                # a picture the site media refuses (an SVG that does not pass the check, say) leaves its field empty; the rest is still made
                if err.status >= 500:
                    raise
                skipped.append(path)
        warnings = []
        if skipped:
            shown = skipped[:5]
            warnings.append(warning("media_skipped", f"{len(skipped)} picture(s) of the theme are not a kind of file the site media takes and were left empty: {', '.join(shown)}{', ...' if len(skipped) > 5 else ''}",
                                    {"count": len(skipped), "files": shown}))
        return media, warnings

    async def _theme_form(self, site_id: str, docs: list[Json], everyone: SiteCaller, reuse: bool) -> Json:
        """A form block of a theme page names no form: the blocks use one form, the site's first when ``reuse`` (adding to a site that has forms), else a new
        "Contact" (name, email, message).  ``{formId?, warnings}``."""
        if not any(has_open_form(d) for d in docs):
            return {"warnings": []}
        if reuse:
            forms = await self.store.list_forms(site_id)  # type: ignore[attr-defined]
            if forms:
                return {"formId": forms[0]["id"], "warnings": [warning("form_reused", f'the form blocks of the theme use the form "{forms[0]["name"]}" of the site', {"form": forms[0]["name"]})]}
        fields = [{"name": "name", "label": "Name", "type": "text", "required": True}, {"name": "email", "label": "Email", "type": "email", "required": True},
                  {"name": "message", "label": "Message", "type": "textarea", "required": True}]
        form = await self.create_form(site_id, {"name": "Contact", "fields": fields}, everyone)  # type: ignore[attr-defined]
        return {"formId": form["id"], "warnings": [warning("form_created", 'the form blocks of the theme use a new form "Contact" (name, email, message)', {"form": "Contact"})]}

    # ---------------------------------------------------------------- add pages and sections of a theme

    async def add_from_theme(self, site_id: str, body: Any, caller: SiteCaller) -> Json:
        """``POST /sites/{id}/theme/add`` ``{themeId?, pages?: [theme page id], sections?: [theme section id]}``: adds ready pages (top-level drafts, a free address
        from the page's own) and sections (shared parts named ``<Theme>: <Section>``) of an installed theme to a site, as "From the theme" does in the Console.
        Pictures come into the media folder ``theme/<id>/`` with their alt text; links between the pages added, and to pages of the site with the same address,
        are kept, any other becomes ``#``.  Needs ``site:edit``; nothing is published.  Not wrapped in the site lock (the picture and form routes take it; the
        theme lock is not held either, which would turn the order round)."""
        self.require(caller, SitePermissions.EDIT)  # type: ignore[attr-defined]
        if not v.is_object(body):
            raise SiteError("the body must be a JSON object")
        site = await self.require_site(site_id)  # type: ignore[attr-defined]
        theme_id = site.get("themeId") if body.get("themeId") is None else v.text(body, "themeId", 40, required=True)
        if not theme_id or theme_id == BASE_THEME_ID:
            raise SiteError("the site is on the built-in look: name a themeId", 400, "themeId", "required")
        manifest = await self.themes.manifest_of(theme_id)  # type: ignore[attr-defined]
        if not manifest:
            raise SiteError(f'the theme "{theme_id}" is not installed', 400, "themeId", "unknown_theme")

        def ids_of(field: str) -> list[str]:
            value = body.get(field)
            if value is None:
                return []
            if not isinstance(value, list) or any(not isinstance(x, str) for x in value) or len(set(value)) != len(value) or len(value) > LIMITS.MAX_PAGES_PER_SITE:
                raise SiteError(f"{field} must be a list of ids of the theme", 400, field)
            return value

        page_ids = ids_of("pages")
        section_ids = ids_of("sections")
        if not page_ids and not section_ids:
            raise SiteError("name at least one page or section of the theme", 400, "pages", "required")
        pages: list[Json] = []
        for page_id in page_ids:
            data = await self.themes.read_json(theme_id, "pages", page_id) if page_id in (manifest.get("pages") or []) else None  # type: ignore[attr-defined]
            if not isinstance(data, dict) or not _js_truthy(data.get("document")):
                raise SiteError(f'the theme "{theme_id}" has no page "{page_id}"', 400, "pages", "unknown_theme_page")
            pages.append({"id": page_id, "json": data})
        sections: list[Json] = []
        for section_id in section_ids:
            data = await self.themes.read_json(theme_id, "sections", section_id) if section_id in (manifest.get("sections") or []) else None  # type: ignore[attr-defined]
            if not isinstance(data, dict) or not _js_truthy(data.get("blocks")):
                raise SiteError(f'the theme "{theme_id}" has no section "{section_id}"', 400, "sections", "unknown_theme_section")
            sections.append({"id": section_id, "json": data})
        section_docs = [{"version": 1, "blocks": s["json"]["blocks"]} for s in sections]

        async def work() -> Json:
            everyone = _everyone(caller)
            existing = await self.store.list_pages(site_id)  # type: ignore[attr-defined]
            if len(existing) + len(pages) > LIMITS.MAX_PAGES_PER_SITE:
                raise SiteError(f"a site has at most {LIMITS.MAX_PAGES_PER_SITE} pages", 409, None, "too_many_pages")
            catalog_of_theme = await self._theme_catalog(theme_id)
            docs = [*(p["json"]["document"] for p in pages), *section_docs]
            media, warnings = await self._import_theme_pictures(site_id, theme_id, docs, everyone)
            form = await self._theme_form(site_id, docs, everyone, True)
            warnings.extend(form["warnings"])
            # links: the pages added, then the pages of the site that have the address of a page of the theme
            ids: dict[str, str] = {}
            for page_id in manifest.get("pages") or []:
                data = await self.themes.read_json(theme_id, "pages", page_id)  # type: ignore[attr-defined]
                raw = data.get("slug") if isinstance(data, dict) else None
                slug = "" if raw is None else _js_string(raw)
                found = site["homePageId"] if slug == "/" else next((p["id"] for p in existing if p["parentId"] == "" and p["slug"] == _without_slash(slug)), None)
                if found:
                    ids[page_id] = found
            taken = {p["slug"] for p in existing if p["parentId"] == ""}
            roots = await self.reserved_roots(site)
            made: list[Json] = []
            new_slugs: list[str] = []
            now = self.iso()  # type: ignore[attr-defined]
            for p in pages:
                raw = p["json"].get("slug")
                wanted = _without_slash(_js_string(raw if raw is not None else p["id"])) or "home"
                slug = await unique_slug(slugify(wanted) or "page", lambda s: s in taken or s in roots)
                taken.add(slug)
                new_slugs.append(slug)
                ids[p["id"]] = new_id()
            position = max([0, *(p["position"] for p in existing if p["parentId"] == "")]) + 1
            for i, p in enumerate(pages):
                page_id = ids[p["id"]]
                slug = new_slugs[i]
                document = await self._check_document(  # type: ignore[attr-defined]
                    site_id, remap_document(p["json"]["document"], media, ids, form.get("formId")), {"kind": "page", "itemCollection": ""}, None, catalog_of_theme,
                    list(ids.values()))
                seo = p["json"].get("seo") if isinstance(p["json"].get("seo"), dict) else {}
                name = p["json"].get("name")
                record = {
                    "id": page_id, "siteId": site_id, "parentId": "", "slug": slug, "title": name if name is not None else slug, "position": position, "layout": "default",
                    "document": document, "seoTitle": seo.get("title") if seo.get("title") is not None else "",
                    "seoDescription": seo.get("description") if seo.get("description") is not None else "", "seoOgImageMediaId": None, "seoCanonicalUrl": "",
                    "seoNoindex": False, "inSitemap": True, "header": "default", "footer": "default", "kind": "page", "itemCollection": "", "status": "draft",
                    "publishedRevision": None, "publishedAt": None, "revision": 1, "createdAt": now, "updatedAt": now, "createdBy": actor_name(caller), "updatedBy": actor_name(caller),
                }
                position += 1
                await self._write_page(record, create=True, revision={"pageId": page_id, "revision": 1, "snapshot": snapshot_of(record), "createdAt": now,  # type: ignore[attr-defined]
                                                                      "createdBy": actor_name(caller)})
                self.on_undo(lambda pid=page_id: self.store.delete_page(pid))  # type: ignore[attr-defined]
                await self.audit("site.page.create", caller, f"page:{page_id}", f'Page "{record["title"]}" added from the theme "{theme_id}"',  # type: ignore[attr-defined]
                                 {"siteId": site_id, "pageId": page_id, "themeId": theme_id})
                made.append(record)
            added_parts: list[Json] = []
            for i, s in enumerate(sections):
                all_parts = await self.store.list_parts(site_id)  # type: ignore[attr-defined]
                if len(all_parts) >= LIMITS.MAX_PARTS:
                    raise SiteError(f"a site has at most {LIMITS.MAX_PARTS} parts", 409, None, "too_many_parts")
                title = s["json"].get("name") if s["json"].get("name") is not None else s["id"]
                name = self._free_part_name(all_parts, "shared", f"{manifest['name']}: {title}")
                document = await self._check_part_document(site_id, "shared", remap_document(section_docs[i], media, ids, form.get("formId")), catalog_of_theme)  # type: ignore[attr-defined]
                now2 = self.iso()  # type: ignore[attr-defined]
                part = {"id": new_id(), "siteId": site_id, "kind": "shared", "name": name, "document": document, "revision": 1, "createdAt": now2, "updatedAt": now2,
                        "createdBy": actor_name(caller), "updatedBy": actor_name(caller)}
                await self._write_part(part, create=True)  # type: ignore[attr-defined]
                await self.audit("site.part.create", caller, f"part:{part['id']}", f'Part "{name}" (shared) added from the theme "{theme_id}"',  # type: ignore[attr-defined]
                                 {"siteId": site_id, "partId": part["id"], "kind": "shared", "themeId": theme_id})
                added_parts.append({"id": part["id"], "name": name})
            return {"pages": [{"id": p["id"], "title": p["title"], "slug": p["slug"]} for p in made], "parts": added_parts, "warnings": warnings}

        return await self.staged(work)  # type: ignore[attr-defined]

    # ---------------------------------------------------------------- export

    async def export_theme(self, site_id: str, body: Any, caller: SiteCaller) -> tuple[Json, bool]:
        """``POST /sites/{id}/theme/export`` ``{id, name, version, author, description?, pages?: [pageId], sections?: [partId], replace?, licence?}``: the site as a
        theme package, installed with source ``export`` (download it like any theme).  Needs ``site:design`` and ``site:themes`` (403 first).  ``(theme, created)``:
        the installed theme with the ``warnings`` of the export."""
        self.require(caller, SitePermissions.DESIGN)  # type: ignore[attr-defined]
        self.require(caller, SitePermissions.THEMES)  # type: ignore[attr-defined]
        if not v.is_object(body):
            raise SiteError("the body must be a JSON object")
        site = await self.require_site(site_id)  # type: ignore[attr-defined]
        theme_id = v.text(body, "id", 40, required=True)
        assert theme_id is not None
        if not THEME_ID_PATTERN.fullmatch(theme_id) or theme_id == BASE_THEME_ID:
            raise SiteError('id must be 2 to 40 characters from a-z, 0-9 and hyphens, starting with a letter, and not "base"', 400, "id", "invalid_id")
        name = v.text(body, "name", 100, required=True)
        version = v.text(body, "version", 40, required=True)
        assert name is not None and version is not None
        if not _VERSION.fullmatch(version):
            raise SiteError("version must be a semantic version like 1.0.0", 400, "version", "invalid_version")
        author = v.text(body, "author", 100, required=True)
        assert author is not None
        description = v.text(body, "description", 500) or f'{name}, made from the site "{site["name"]}".'
        page_ids = self._read_id_list(body, "pages")  # type: ignore[attr-defined]
        section_ids = self._read_id_list(body, "sections")  # type: ignore[attr-defined]
        replace = v.boolean(body, "replace") or False
        pages = await self.store.list_pages(site_id)  # type: ignore[attr-defined]
        parts = await self.store.list_parts(site_id)  # type: ignore[attr-defined]
        for page_id in page_ids:
            if not any(p["id"] == page_id for p in pages):
                raise SiteError(f"the page {page_id} does not exist in this site", 400, "pages", "unknown_page")
        for part_id in section_ids:
            if not any(p["id"] == part_id and p["kind"] == "shared" for p in parts):
                raise SiteError(f"the shared part {part_id} does not exist in this site", 400, "sections", "unknown_part")
        catalog = await self._catalog_of(site_id)  # type: ignore[attr-defined]
        paths = self._paths_of(pages)  # type: ignore[attr-defined]
        chosen_pages = [next(p for p in pages if p["id"] == page_id) for page_id in page_ids]
        ids = unique_ids(["home" if p["id"] == site["homePageId"] else (p["slug"] or p["title"]) for p in chosen_pages], "page", 40)
        sections = [next(p for p in parts if p["id"] == part_id) for part_id in section_ids]
        section_names = unique_ids([p["name"] for p in sections], "section", 40)
        header = next((p for p in parts if p["id"] == site["header"]), None) if site.get("header") else None
        footer = next((p for p in parts if p["id"] == site["footer"]), None) if site.get("footer") else None
        documents = [*(p["document"] for p in chosen_pages), *(p["document"] for p in sections), *(p["document"] for p in parts if p["kind"] == "shared"),
                     *([header["document"]] if header else []), *([footer["document"]] if footer else [])]
        media: dict[str, Json] = {}
        for doc in documents:
            for media_id in collect_refs(normalize_document(doc, catalog), catalog)["media"]:
                record = None if media_id in media else await self.store.get_media(media_id)  # type: ignore[attr-defined]
                data = await self.media_bytes(record) if record and record["siteId"] == site_id and record["contentType"].startswith("image/") else None  # type: ignore[attr-defined]
                # an SVG that no longer passes the check (the file was replaced in Files) is not put into a package
                if data and record["contentType"] == "image/svg+xml" and svg_problem(data.decode("utf-8", "replace")):
                    continue
                if record and data:
                    media[media_id] = {"bytes": data, "alt": record["alt"], "fileName": record["fileName"], "contentType": record["contentType"]}
        # The documents of every shared part (a `shared` block becomes a copy of its part) and the site's own fonts the tokens use
        shared_parts = {p["id"]: normalize_document(p["document"], catalog) for p in parts if p["kind"] == "shared"}
        custom_fonts: dict[str, bytes] = {}
        fonts = site["theme"].get("fonts") if isinstance(site["theme"].get("fonts"), dict) else {}
        for font in fonts.get("custom") or []:
            record = await self.store.get_media(font["media"])  # type: ignore[attr-defined]
            data = await self.media_bytes(record) if record and record["siteId"] == site_id and record["contentType"] == "font/woff2" else None  # type: ignore[attr-defined]
            if data:
                custom_fonts[font["id"]] = data
        licence = v.text(body, "licence", 8000) or None
        current = None
        if site.get("themeId"):
            found = await self.themes.bundle_theme(site["themeId"])  # type: ignore[attr-defined]
            if found:
                current = {"manifest": found["record"]["manifest"],
                           "files": [{"path": f["path"], "content": base64.b64decode(f["content"])} for f in await self.store.read_theme_files(found["record"]["id"])]}  # type: ignore[attr-defined]
        major_minor = engine_version().split(".")
        built = build_export({
            "meta": {"id": theme_id, "name": name, "version": version, "author": author, "description": description},
            "engineRange": f"^{major_minor[0]}.{major_minor[1]}.0",
            "tokens": site["theme"],
            "menus": {"header": site.get("headerMenuId"), "footer": site.get("footerMenuId")},
            "current": current,
            **({"header": {"name": header["name"], "document": normalize_document(header["document"], catalog)}} if header else {}),
            **({"footer": {"name": footer["name"], "document": normalize_document(footer["document"], catalog)}} if footer else {}),
            "pages": [{"id": ids[i], "sourceId": p["id"], "name": p["title"], "description": "",
                       "slug": "/" if p["id"] == site["homePageId"] else (paths.get(p["id"]) or f"/{p['slug']}")[1:].replace("/", "-"),
                       "seo": {"title": p["seoTitle"], "description": p["seoDescription"]}, "document": normalize_document(p["document"], catalog)}
                      for i, p in enumerate(chosen_pages)],
            "sections": [{"id": section_names[i], "name": p["name"], "document": normalize_document(p["document"], catalog)} for i, p in enumerate(sections)],
            "media": media, "sharedParts": shared_parts, "customFonts": custom_fonts, **({"licence": licence} if licence else {}), "catalog": catalog,
        })
        theme, created = await self.themes.install_package(built["files"], caller, InstallFlags(source="export", replace=replace))  # type: ignore[attr-defined]
        await self.audit("site.theme.export", caller, f"site:{site_id}", f'Site "{site["name"]}" exported as theme "{theme_id}" {version}',  # type: ignore[attr-defined]
                         {"siteId": site_id, "themeId": theme_id, "version": version, "pages": len(chosen_pages), "sections": len(sections)})
        return {**theme, "warnings": [*built["warnings"], *(theme.get("warnings") or [])]}, created
