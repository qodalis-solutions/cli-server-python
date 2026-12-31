"""Installed themes on the service: the routes' methods (``list``, ``show``, ``sites``, ``file``, ``download``, ``check``, ``upload``, ``remove``) over
:class:`qodalis_server_site.themes.SiteThemes`, the theme lock and the scripts policy.  Applying a theme to a site, adding its pages, a new site from a theme and
the export of a site are in ``service_theme_apply``; this server never renders, so a preview or a publish is the Console's (409 ``render_on_client``)."""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Optional

from .model import SiteError, SitePermissions, is_trusted_theme
from .site_scripts import engine_script_addresses, https_host
from .script_forms import Refusal, read_start_tag
from .themes import BASE_THEME_ID, InstallFlags

Json = dict[str, Any]

_RAW_TEXT_ELEMENTS = frozenset(["script", "style", "textarea", "title"])
_THEME_SCRIPT = re.compile(r"theme\.([0-9a-f]{20})\.js", re.A)
_SITE_SCRIPT = re.compile(r"site\.[0-9a-f]{20}\.js", re.A)
_PACK_SCRIPT = re.compile(r"pack\.([a-z][a-z0-9-]*)\.([0-9a-f]{20})\.js", re.A)


def _unescape(text: str) -> str:
    return text.replace("&amp;", "&").replace("&quot;", '"').replace("&#39;", "'")


def _first_attribute(tag: Any, name: str) -> Optional[str]:
    return next((a.value for a in tag.attributes if a.name == name and a.value), None)


def linked_scripts(html: str) -> list[str]:
    """The addresses of the scripts a page links, read with the tokenizer of the build verifier (``script_forms.read_start_tag``): a ``src`` attribute of a
    ``<script>`` tag, or, on the engine's consent form of a tag (``type="text/plain"`` and ``data-qs-consent``, which the consent banner loads once the visitor
    agrees), its ``data-src``.  Comments, the text of ``<script>``/``<style>``/``<textarea>``/``<title>`` and attribute values are not tags.  A tag the tokenizer
    refuses ends the scan: a page that is not well formed names no more scripts."""
    found: list[str] = []
    i = html.find("<")
    while i != -1:
        c = html[i + 1] if i + 1 < len(html) else ""
        if html.startswith("<!--", i):
            close = html.find("-->", i + 4)
            if close == -1:
                break
            i = html.find("<", close + 3)
            continue
        if not (c and c.isascii() and c.isalpha()):
            i = html.find("<", i + 1)
            continue
        try:
            tag = read_start_tag(html, i)
        except Refusal:
            break
        if tag.name == "script":
            src = _first_attribute(tag, "src")
            if src is None and _first_attribute(tag, "type") == "text/plain" and any(a.name == "data-qs-consent" for a in tag.attributes):
                src = _first_attribute(tag, "data-src")
            if src is not None:
                found.append(_unescape(src))
        end = tag.end
        if tag.name in _RAW_TEXT_ELEMENTS and not tag.slash:
            close = re.compile(r"</" + tag.name + r"[\s/>]", re.I).search(html, end)
            end = close.start() if close else len(html)
        i = html.find("<", end)
    return found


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

    # -- themes from the Plugin store (``theme_store.SiteThemeStore``)

    async def list_store_themes(self, query: Any, caller: Any) -> Json:
        """``GET /themes/store?page&size&q`` (``site:themes``): the store's themes, each marked with ``installed`` and ``update``."""
        return await self.theme_store.list(query, caller)  # type: ignore[attr-defined]

    async def store_picture(self, query: Any, caller: Any) -> tuple[bytes, str]:
        """``GET /themes/store/pictures?name&version&file`` (``site:read``): ``(bytes, content type)`` of a picture of a store theme."""
        return await self.theme_store.picture(query, caller)  # type: ignore[attr-defined]

    async def install_store_theme(self, body: Any, caller: Any) -> tuple[Json, bool]:
        """``POST /themes/store/install {name, version?, replace?, downgrade?}`` (``site:themes``): ``(theme, created)``."""
        return await self.theme_store.install(body, caller)  # type: ignore[attr-defined]

    async def update_store_theme(self, theme_id: str, caller: Any) -> Json:
        """``POST /themes/{id}/update`` (``site:themes``)."""
        return await self.theme_store.update(theme_id, caller)  # type: ignore[attr-defined]

    async def set_theme_trust(self, theme_id: str, body: Any, caller: Any) -> Json:
        """``POST /themes/{id}/trust {trusted, version, integrity}`` (``site:admin``)."""
        return await self.themes.set_trust(theme_id, body, caller)  # type: ignore[attr-defined]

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
        """Whether the scripts of the site's theme run on its pages now, and why not: ``site_scripts`` (the owner's own scripts are on and the theme is not
        trusted), ``policy`` (the server's ``themeScripts``) or ``none`` (the theme has none).  For the Console."""
        record = await self.store.get_theme(site["themeId"]) if site.get("themeId") else None  # type: ignore[attr-defined]
        if not record or not record.get("hasScripts"):
            return {"runs": False, "reason": "none"}
        if not self.themes.scripts_active(record):  # type: ignore[attr-defined]
            return {"runs": False, "reason": "policy"}
        if any(isinstance(s, dict) and s.get("enabled") is True for s in site.get("scripts") or []) and not is_trusted_theme(record):
            return {"runs": False, "reason": "site_scripts"}
        return {"runs": True, "reason": None}

    async def _version_build(self, version_id: str) -> Json:
        """What a version was built with, recorded at publish: the theme, whether it was trusted (bundled, or marked trusted) and the hashes of its scripts, and the
        outside ``scriptHosts``; what is installed now decides nothing about trust.  A version never changes, so it is kept (at most 500)."""
        cache: dict[str, Json] = self.__dict__.setdefault("_version_builds", {})
        built = cache.get(version_id)
        if built is None:
            version = (await self.store.get_version(version_id)) or {}  # type: ignore[attr-defined]
            built = {"themeId": version.get("themeId"), "trusted": version.get("themeTrusted") is True, "scripts": list(version.get("themeScripts") or []),
                     "hosts": list(version.get("scriptHosts") or [])}
            if len(cache) > 500:
                cache.clear()
            cache[version_id] = built
        return built

    async def page_policy(self, site: Json, version_id: str, html: str, origin: str) -> Optional[Json]:
        """The Content-Security-Policy of an HTML page of a version, decided when it is served (so a change of ``themeScripts`` is effective at once), or None for
        the plain site policy.  The scripts the page links are sorted: the engine's own files (forms, consent banner) always run; a theme's only while its setting
        lets it run; the owner's own scripts (an ``https`` address, or a file ``/assets/site.<hash>.js`` that is not the engine's) always, and a page that has one
        never runs an untrusted theme's script: the owner's scripts need the real origin (cookies, ``localStorage``), which the sandbox of an untrusted theme's page
        takes away.  A page that runs an untrusted theme's script (and none of the owner's) is sandboxed: ``serve.script_page_csp``.  A theme's script is trusted
        (no sandbox) only if the version was built with a trusted theme (bundled, or marked trusted), the theme installed now with that id is still trusted and still
        has a script with that hash; any other theme script of the version (its recorded hash) is sandboxed, one the version does not know is left out.  A block
        pack's script is code of a server plugin: it runs while the plugin has the pack registered and on (whatever ``themeScripts`` says: that setting is about
        themes), and only the script the registered pack has now (a replaced or switched-off pack's older file is not allowed); the page may then connect to the
        pack's ``publicRoutes`` (rows of the truth table in "Block packs rules" of the Node plugin's CHOICES.md)."""
        from .serve import script_page_csp, trusted_page_csp
        from .service_publish import script_hash

        if "<script" not in html:
            return None
        linked = linked_scripts(html)
        if not linked:
            return None
        engine_addresses = engine_script_addresses()
        base = f"{site['pathPrefix']}/assets/"
        own: list[str] = []
        engine: list[str] = []
        packs: list[str] = []
        themed: dict[str, str] = {}
        built = await self._version_build(version_id)
        for address in linked:
            if address.startswith("https://"):
                # an outside script runs only from a host the version recorded (``scriptHosts``: limited at upload to the hosts the site's own scripts name), never
                # from what a file merely links
                if https_host(address) in built["hosts"] and address not in own:
                    own.append(address)
            elif address.startswith(base):
                name = address[len(base):]
                if _SITE_SCRIPT.fullmatch(name):
                    target = engine if f"/assets/{name}" in engine_addresses else own
                    if address not in target:
                        target.append(address)
                elif name.startswith("pack."):
                    if address not in packs:
                        packs.append(address)
                else:
                    m = _THEME_SCRIPT.fullmatch(name)
                    if m:
                        themed[address] = m.group(1)
        record = await self.store.get_theme(built["themeId"]) if built["themeId"] else None  # type: ignore[attr-defined]
        theme_runs = bool(record) and self.themes.scripts_active(record)  # type: ignore[attr-defined]
        installed: set[str] = set()
        if theme_runs and is_trusted_theme(record):
            try:
                found = await self.themes.bundle_theme(record["id"])  # type: ignore[attr-defined]
            except SiteError:
                found = None
            installed = {script_hash(j["content"]) for j in ((found or {}).get("theme") or {}).get("js") or []}
        trusted_themed = [a for a, h in themed.items() if theme_runs and built["trusted"] and h in installed]
        sandboxed_themed = [a for a, h in themed.items() if theme_runs and a not in trusted_themed and h in built["scripts"]]
        run_themed = [*trusted_themed, *(sandboxed_themed if not own else [])]
        trusted = not sandboxed_themed or bool(own)
        pack_ids: list[str] = []
        run_packs: list[str] = []
        for address in packs:
            m = _PACK_SCRIPT.fullmatch(address[len(base):])
            # only a script the registered pack has now
            if m is None or m.group(2) not in self.blocks.script_hashes(m.group(1)):  # type: ignore[attr-defined]
                continue
            run_packs.append(address)
            if m.group(1) not in pack_ids:
                pack_ids.append(m.group(1))
        routes = list(dict.fromkeys(r for i in pack_ids for r in self.blocks.routes_of(i)))  # type: ignore[attr-defined]
        scripts = [*engine, *run_packs, *run_themed, *[a for a in own if not a.startswith("https:")]]
        if not scripts and not own:
            return None
        # rows of the truth table of "Block packs rules"
        if not trusted:
            return {"csp": script_page_csp(origin, site["pathPrefix"], scripts, routes)}
        outside: list[str] = list(built["hosts"])
        for a in own:
            if a.startswith("https:"):
                host = https_host(a)
                if host and host not in outside:
                    outside.append(host)
        wide = bool(own) or bool(trusted_themed)
        # `connect-src 'self'` only where a script that needs it runs (the owner's, a trusted theme's); the engine's and the packs' reach the public routes of the site
        # and the pack's own
        return {"csp": trusted_page_csp([origin + a for a in scripts], outside, origin, routes, connect_self=wide)}
