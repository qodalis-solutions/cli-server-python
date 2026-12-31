"""Installed themes on the service: the routes' methods (``list``, ``show``, ``sites``, ``file``, ``download``, ``check``, ``upload``, ``remove``) over
:class:`qodalis_server_site.themes.SiteThemes`, the theme lock and the scripts policy.  Applying a theme to a site, adding its pages, a new site from a theme and
the export of a site are in ``service_theme_apply``; this server never renders, so a preview or a publish is the Console's (409 ``render_on_client``)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Optional

from .model import SiteError, SitePermissions
from .themes import BASE_THEME_ID, InstallFlags

Json = dict[str, Any]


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
