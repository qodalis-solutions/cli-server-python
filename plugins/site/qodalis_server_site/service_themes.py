"""Installed themes on the service: the routes' methods (``list``, ``show``, ``sites``, ``file``, ``download``, ``check``, ``upload``, ``remove``) over
:class:`qodalis_server_site.themes.SiteThemes`, the theme lock and the scripts policy.  Applying a theme to a site, adding its pages, a new site from a theme and
the export of a site are in ``service_theme_apply``; this server never renders, so a preview or a publish is the Console's (409 ``render_on_client``)."""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Optional

from .documents import load_catalog
from .model import SiteError, SitePermissions
from .themes import BASE_THEME_ID, InstallFlags

Json = dict[str, Any]

_SCRIPT_TAG = re.compile(r"<script\b([^>]*)>", re.A)
_SRC_ATTRIBUTE = re.compile(r'\b(?:data-)?src="([^"]+)"', re.A)
_THEME_SCRIPT = re.compile(r"theme\.([0-9a-f]{20})\.js", re.A)
_SITE_SCRIPT = re.compile(r"site\.[0-9a-f]{20}\.js", re.A)


def _unescape(text: str) -> str:
    return text.replace("&amp;", "&").replace("&quot;", '"').replace("&#39;", "'")


class SiteThemesMixin:
    async def list_themes(self, query: Any) -> Json:
        """``GET /themes?page&size&q``: ``{items, total}`` (reads need ``site:read``, which the route gate already checked)."""
        return await self.themes.list(query)  # type: ignore[attr-defined]

    async def show_theme(self, theme_id: str) -> Json:
        return await self.themes.get(theme_id)  # type: ignore[attr-defined]

    async def theme_sites(self, theme_id: str, query: Any) -> Json:
        return await self.themes.sites_of(theme_id, query)  # type: ignore[attr-defined]

    async def theme_file(self, theme_id: str, path: str) -> Json:
        return await self.themes.file(theme_id, path)  # type: ignore[attr-defined]

    async def download_theme(self, theme_id: str, caller: Any) -> Json:
        return await self.themes.download(theme_id, caller)  # type: ignore[attr-defined]

    async def check_theme(self, file: Optional[Json], caller: Any) -> Json:
        return await self.themes.check(file, caller)  # type: ignore[attr-defined]

    async def upload_theme(self, file: Optional[Json], caller: Any, *, replace: bool = False, downgrade: bool = False) -> tuple[Json, bool]:
        """``(theme, created)``."""
        return await self.themes.upload(file, caller, InstallFlags(replace=replace, downgrade=downgrade))  # type: ignore[attr-defined]

    async def remove_theme(self, theme_id: str, caller: Any) -> None:
        await self.themes.remove(theme_id, caller)  # type: ignore[attr-defined]

    async def preview_page(self, site_id: str, body: Any, caller: Any) -> Json:
        """``POST /sites/{id}/preview``: this server does not render (the Console does), so after the checks of the Node route (``site:read``, a JSON body, the
        site) always 409 ``render_on_client``."""
        self.require(caller, SitePermissions.READ)  # type: ignore[attr-defined]
        if not isinstance(body, dict):
            raise SiteError("the body must be a JSON object")
        await self.require_site(site_id)  # type: ignore[attr-defined]
        raise SiteError("this server does not render sites; the Console shows the preview", 409, None, "render_on_client")

    async def preview_theme_page(self, theme_id: str, body: Any, caller: Any) -> Json:
        """``POST /themes/{id}/preview``: 409 ``render_on_client`` for an installed theme (404 for any other)."""
        self.require(caller, SitePermissions.READ)  # type: ignore[attr-defined]
        if not isinstance(body, dict):
            raise SiteError("the body must be a JSON object")
        if theme_id == BASE_THEME_ID or not await self.themes.manifest_of(theme_id):  # type: ignore[attr-defined]
            raise SiteError(f'the theme "{theme_id}" is not installed', 404, None, "not_found")
        raise SiteError("this server does not render sites; the Console shows the preview", 409, None, "render_on_client")

    @asynccontextmanager
    async def theme_lock(self, theme_id: Optional[str]) -> AsyncIterator[None]:
        """Holds the lock of a theme id (nothing for the built-in look): the lock ``remove`` takes.  Lock order: the bundled install first (it takes this
        lock itself and every theme read waits for it), then the theme.  Holding the lock while waiting for the install is a deadlock, so every path
        that takes a theme lock (apply, add, a new site, an export) goes through here."""
        if not theme_id or len(theme_id) > 40 or theme_id == BASE_THEME_ID:
            yield
            return
        await self.themes.when_ready()  # type: ignore[attr-defined]
        async with self.locked(f"theme:{theme_id}"):  # type: ignore[attr-defined]
            yield

    def theme_scripts_active(self, theme: Json) -> bool:
        """Whether the scripts of an installed theme run on the sites that use it (the server's ``themeScripts`` policy)."""
        return self.themes.scripts_active(theme)  # type: ignore[attr-defined]

    async def theme_script_state(self, site: Json) -> Json:
        """Whether the scripts of the site's theme run on its pages now, and why not: ``policy`` (the server's ``themeScripts``) or ``none`` (the theme has
        none).  The seam for the owner's own scripts: ``site_scripts`` (they are on and the theme is not trusted) comes with them.  For the Console."""
        record = await self.store.get_theme(site["themeId"]) if site.get("themeId") else None  # type: ignore[attr-defined]
        if not record or not record.get("hasScripts"):
            return {"runs": False, "reason": "none"}
        if not self.themes.scripts_active(record):  # type: ignore[attr-defined]
            return {"runs": False, "reason": "policy"}
        return {"runs": True, "reason": None}

    async def _version_build(self, version_id: str) -> Json:
        """What a version was built with, recorded at publish (``themeId``, the outside ``scriptHosts``); a version never changes, so it is kept (at most 500)."""
        cache: dict[str, Json] = self.__dict__.setdefault("_version_builds", {})
        built = cache.get(version_id)
        if built is None:
            version = await self.store.get_version(version_id)  # type: ignore[attr-defined]
            built = {"themeId": (version or {}).get("themeId"), "hosts": list((version or {}).get("scriptHosts") or [])}
            if len(cache) > 500:
                cache.clear()
            cache[version_id] = built
        return built

    async def page_policy(self, site: Json, version_id: str, html: str, origin: str) -> Optional[Json]:
        """The Content-Security-Policy of an HTML page of a version, decided when it is served (so a change of ``themeScripts`` is effective at once), or None for
        the plain site policy.  The scripts the page links are sorted: the engine's own files (forms, consent banner) always run, each only from its exact address;
        a theme's only while its setting lets it run, the theme the version was built with is still installed and still has a script with that hash; anything else
        (an address that is not a file of this site, a script of the owner or of a pack: not ported yet) is left out.  A page that runs a theme's script is
        sandboxed: ``serve.script_page_csp`` (no ``allow-same-origin``, whatever the theme's source: the version does not record where its theme came from, so no
        theme is trusted); one that runs only the engine's has ``serve.trusted_page_csp``."""
        from .serve import script_page_csp, trusted_page_csp

        if "<script" not in html:
            return None
        linked = []
        for tag in _SCRIPT_TAG.finditer(html):
            m = _SRC_ATTRIBUTE.search(tag.group(1))
            if m:
                linked.append(_unescape(m.group(1)))
        if not linked:
            return None
        engine_scripts = (load_catalog().get("engineScripts") or {}).values()
        engine_addresses = {e["address"] for e in engine_scripts if isinstance(e, dict) and isinstance(e.get("address"), str)}
        base = f"{site['pathPrefix']}/assets/"
        engine: list[str] = []
        themed: list[tuple[str, str]] = []
        for address in linked:
            if not address.startswith(base):
                continue
            name = address[len(base):]
            if _SITE_SCRIPT.fullmatch(name):
                if f"/assets/{name}" in engine_addresses and address not in engine:
                    engine.append(address)
                continue
            m = _THEME_SCRIPT.fullmatch(name)
            if m and (address, m.group(1)) not in themed:
                themed.append((address, m.group(1)))
        if not engine and not themed:
            return None
        built = await self._version_build(version_id)
        run_themed: list[str] = []
        if themed and built["themeId"]:
            record = await self.store.get_theme(built["themeId"])  # type: ignore[attr-defined]
            if record and self.themes.scripts_active(record):  # type: ignore[attr-defined]
                try:
                    found = await self.themes.bundle_theme(record["id"])  # type: ignore[attr-defined]
                except SiteError:
                    found = None
                from .service_publish import script_hash

                installed = {script_hash(j["content"]) for j in ((found or {}).get("theme") or {}).get("js") or []}
                run_themed = [a for a, h in themed if h in installed]
        scripts = [*engine, *run_themed]
        if not scripts:
            return None
        if run_themed:
            return {"csp": script_page_csp(origin, site["pathPrefix"], scripts)}
        return {"csp": trusted_page_csp([origin + a for a in scripts], built["hosts"], origin)}
