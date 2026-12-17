"""Qodalis CLI content plugin: articles and news links (slugs with redirects, statuses with scheduling, categories, tags,
taxonomies, SEO fields, revisions), feed importers (RSS and Atom) as jobs, moderated comments, a public API with RSS/Atom
feeds and a sitemap, and the admin API, terminal commands, MCP tools and Console page to manage it."""

from __future__ import annotations

#: The package's icon on the Qodalis Console's plugins page (``CliInstalledPlugin.icon``).
__plugin_icon__ = "📰"

from .builder import CliContentBuilder, CliContentPlugin
from .commands import CliContentCommandProcessor
from .common import (
    COMMENTS_MODERATE,
    CONTENT_ADMIN,
    CONTENT_MIGRATION_SOURCE,
    CONTENT_PERMISSION_ENTRIES,
    CONTENT_PREFIX,
    CONTENT_PUBLIC_PREFIX,
    CONTENT_PUBLISH,
    CONTENT_READ,
    CONTENT_SOURCES,
    CONTENT_WRITE,
    ContentError,
    canonical_source_url,
    slugify,
)
from .console_page import CONTENT_CONSOLE_PAGE, CONTENT_CONSOLE_PREFIX, content_page
from .controller import create_content_router
from .importer import ContentImportContext, ContentImporter, default_fetcher, parse_feed
from .memory_store import MemoryContentStore
from .public import create_public_router
from .service import Actor, ContentCommenter, ContentService
from .store import ArticleQuery, CommentQuery, ContentStore

__all__ = [
    "Actor", "ArticleQuery", "COMMENTS_MODERATE", "CONTENT_ADMIN", "CONTENT_CONSOLE_PAGE", "CONTENT_CONSOLE_PREFIX",
    "CONTENT_MIGRATION_SOURCE", "CONTENT_PERMISSION_ENTRIES", "CONTENT_PREFIX", "CONTENT_PUBLIC_PREFIX", "CONTENT_PUBLISH",
    "CONTENT_READ", "CONTENT_SOURCES", "CONTENT_WRITE", "CliContentBuilder", "CliContentCommandProcessor", "CliContentPlugin",
    "CommentQuery", "ContentCommenter", "ContentError", "ContentImportContext", "ContentImporter", "ContentService", "ContentStore", "MemoryContentStore", "content_page",
    "canonical_source_url", "create_content_router", "create_public_router", "default_fetcher", "parse_feed", "slugify",
]


def __getattr__(name: str):  # the database store needs the databases plugin: imported when asked for
    if name in ("SqlContentStore", "content_migrations", "table_names"):
        from . import sql_store, migrations

        return getattr(sql_store, name, None) or getattr(migrations, name)
    raise AttributeError(name)
