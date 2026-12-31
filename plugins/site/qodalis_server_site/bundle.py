"""Helpers on site bundles and documents: the references of a document and the stamp of a bundle."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Optional

from .documents import load_catalog


def collect_refs(doc: Any, catalog: Optional[dict] = None) -> dict[str, set]:
    """The media, form and page ids a document points at (by the catalogue's field types, also inside list rows):
    ``{media, forms, pages, parts, menus, palettes}`` (part ids of ``part`` fields, menu ids of ``menu`` fields, colour ids of
    ``palette:<id>`` style values).  ``catalog``: the site's own (the theme's blocks too); default the engine's."""
    refs: dict[str, set] = {"media": set(), "forms": set(), "pages": set(), "parts": set(), "menus": set(), "palettes": set()}
    by_type = {b["type"]: b for b in (catalog or load_catalog())["blocks"]}

    def visit_value(field: dict, value: Any) -> None:
        if value is None:
            return
        kind = field.get("type")
        if kind == "media" and isinstance(value, str) and value:
            refs["media"].add(value)
        elif kind == "form" and isinstance(value, str) and value:
            refs["forms"].add(value)
        elif kind == "part" and isinstance(value, str) and value:
            refs["parts"].add(value)
        elif kind == "menu" and isinstance(value, str) and value:
            refs["menus"].add(value)
        elif kind == "link" and isinstance(value, dict) and value.get("type") == "page" and isinstance(value.get("pageId"), str):
            refs["pages"].add(value["pageId"])
        elif kind == "list" and isinstance(value, list):
            for row in value:
                if isinstance(row, dict):
                    for f in field.get("itemFields", []):
                        visit_value(f, row.get(f["name"]))

    def visit_style(style: Any) -> None:
        # style = {base?, tablet?, mobile?} of enumerated values: backgroundImage is a media id, palette:<id> a colour of the theme
        if not isinstance(style, dict):
            return
        for values in style.values():
            if not isinstance(values, dict):
                continue
            for key, value in values.items():
                if not isinstance(value, str) or not value:
                    continue
                if key == "backgroundImage":
                    refs["media"].add(value)
                elif value.startswith("palette:"):
                    refs["palettes"].add(value[len("palette:"):])

    stack = list(doc.get("blocks", [])) if isinstance(doc, dict) and isinstance(doc.get("blocks"), list) else []
    while stack:
        block = stack.pop()
        if not isinstance(block, dict):
            continue
        definition = by_type.get(block.get("type")) if isinstance(block.get("type"), str) else None
        settings = block.get("settings") if isinstance(block.get("settings"), dict) else {}
        for field in (definition or {}).get("fields", []):
            visit_value(field, settings.get(field["name"]))
        visit_style(block.get("style"))
        if isinstance(block.get("children"), list):
            stack.extend(block["children"])
    return refs


def canonical_json(value: Any) -> str:
    """JSON with the keys of every object sorted: the same value gives the same text whatever the order the keys were made in."""
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def sha256_hex(data: Any) -> str:
    raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    return hashlib.sha256(raw).hexdigest()


def stamp_of(bundle: Any) -> str:
    """The stamp of a bundle: SHA-256 of its canonical serialization.  Opaque to clients: the same stored state gives
    the same stamp and any change to what the bundle holds changes it."""
    return sha256_hex(canonical_json(bundle))
