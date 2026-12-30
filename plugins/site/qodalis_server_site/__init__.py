"""Qodalis CLI site plugin: a site builder (several sites, block-based pages, drafts and publishing, revisions, versions with
rollback, redirects, menus, forms, uploads, a zip export), served at the server's root, with the admin API, terminal
commands, MCP tools and the Console's Site page.  This server does not render: the Console builds with the site engine and
uploads the files."""

from __future__ import annotations

#: The package's icon on the Qodalis Console's plugins page (``QdInstalledPlugin.icon``).
__plugin_icon__ = "🌐"

from .documents import load_catalog, normalize_document, validate_document
from .builder import QdSiteBuilder, QdSitePlugin
from .memory_store import MemorySiteStore
from .service import SiteService
from .service_base import SYSTEM_CALLER, SiteCaller, SiteServiceOptions
from .store import SiteStore

__all__ = [
    "QdSiteBuilder", "QdSitePlugin", "MemorySiteStore", "SiteService", "SiteServiceOptions", "SiteCaller", "SYSTEM_CALLER",
    "SiteStore", "load_catalog", "normalize_document", "validate_document",
]
