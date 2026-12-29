"""Qodalis CLI docs plugin — markdown guides from folders or code, with front
matter and variables, served as JSON for the portal site."""

from __future__ import annotations

#: The package's icon on the Qodalis Console's plugins page (``QdInstalledPlugin.icon``).
__plugin_icon__ = "📚"

from .qd_docs_builder import DEFAULT_BASE_PATH, QdDocsBuilder, QdDocsPlugin
from .docs_command import CliDocsCommandProcessor, DocsModule
from .pages import DocsPage, parse_page

__all__ = [
    "CliDocsCommandProcessor",
    "DocsModule",
    "QdDocsBuilder",
    "QdDocsPlugin",
    "DEFAULT_BASE_PATH",
    "DocsPage",
    "parse_page",
]
