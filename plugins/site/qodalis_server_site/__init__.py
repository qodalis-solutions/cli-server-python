"""Qodalis CLI site plugin: a site builder (block-based pages, menus, forms, media)."""

from __future__ import annotations

from .documents import load_catalog, normalize_document, validate_document

__all__ = ["load_catalog", "normalize_document", "validate_document"]
