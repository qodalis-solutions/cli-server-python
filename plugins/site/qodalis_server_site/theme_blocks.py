"""The own blocks of a theme or a block pack: the fields they declare (sanitized key by key), their block styles and the catalogue
an editor and the validator use for a site (the engine's ``theme-blocks.ts``)."""

from __future__ import annotations

import math
import re
from typing import Any, Optional

from .documents import load_catalog

OWN_TYPE = re.compile(r"([a-z][a-z0-9-]{1,39}):([a-z][a-z0-9-]{0,39})", re.ASCII)
STYLE_ID = re.compile(r"[a-z][a-z0-9-]{0,31}", re.ASCII)
_FIELD_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}", re.ASCII)
_OPTION_VALUE = re.compile(r"[A-Za-z0-9_-]{1,40}", re.ASCII)
_CLASS_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}", re.ASCII)
FIELD_TYPES = ("string", "text", "markdown", "number", "boolean", "anchor", "anchorRef", "select", "media", "link", "form", "collection",
               "datafield", "menu", "part", "list")
CATEGORIES = ("layout", "content", "media", "marketing", "form")
MAX_FIELDS = 40
MAX_BLOCKS_PER_PACKAGE = 64
MAX_STYLES_PER_BLOCK = 12
MAX_OWN_BLOCKS = 512

# JavaScript's \s (ECMAScript WhiteSpace and LineTerminator), which differs from Python's
JS_WS_CHARS = "\t\n\v\f\r \u00a0\u1680" + "".join(chr(c) for c in range(0x2000, 0x200B)) + "\u2028\u2029\u202f\u205f\u3000\ufeff"
JS_WS = "\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"  # as the inside of a regular expression class
_CLASS_NAME = re.compile(r"[^" + JS_WS + r"]+(?: [^" + JS_WS + r"]+){0,3}")


def is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _is_int(v: Any, lo: int, hi: int) -> bool:
    return is_number(v) and v == int(v) and lo <= v <= hi


def _sanitize_field(raw: Any, path: str, depth: int, issues: list) -> Optional[dict]:
    def bad(message: str) -> None:
        issues.append({"path": path, "code": "invalid_field", "message": message})
        return None

    if not isinstance(raw, dict):
        return bad("A field must be an object.")
    name = raw.get("name")
    if not isinstance(name, str) or not _FIELD_NAME.fullmatch(name) or name == "children":
        return bad('A field name is a letter followed by letters, digits and _ (up to 64), and is not "children".')
    label = raw.get("label")
    if not isinstance(label, str) or label.strip(JS_WS_CHARS) == "" or len(label) > 80:
        return bad(f"The field {name} needs a label of 1 to 80 characters.")
    type_ = raw.get("type")
    if not isinstance(type_, str) or type_ not in FIELD_TYPES:
        return bad(f"The field {name} has an unknown type.")
    f: dict = {"name": name, "label": label, "type": type_}
    if "required" in raw:
        if not isinstance(raw["required"], bool):
            return bad(f"required of {name} must be true or false.")
        f["required"] = raw["required"]
    for key in ("maxLength", "maxItems"):
        if key in raw:
            if not _is_int(raw[key], 1, 100 if key == "maxItems" else 20000):
                return bad(f"{key} of {name} must be a whole number{' from 1 to 100' if key == 'maxItems' else ' from 1 to 20000'}.")
            f[key] = raw[key]
    for key in ("min", "max"):
        if key in raw:
            if not is_number(raw[key]):
                return bad(f"{key} of {name} must be a number.")
            f[key] = raw[key]
    for key in ("tokens", "deprecated", "table"):
        if key in raw:
            if (key == "tokens" and raw[key] is not False) or (key != "tokens" and not isinstance(raw[key], bool)):
                return bad(f"{key} of {name} is not valid.")
            f[key] = raw[key]
    if "itemLabel" in raw:
        if not isinstance(raw["itemLabel"], str) or not _FIELD_NAME.fullmatch(raw["itemLabel"]):
            return bad(f"itemLabel of {name} is not a field name.")
        f["itemLabel"] = raw["itemLabel"]
    if type_ == "select":
        opts = raw.get("options")
        if not isinstance(opts, list) or len(opts) < 1 or len(opts) > 50:
            return bad(f"The select {name} needs 1 to 50 options.")
        options: list = []
        for o in opts:
            if (not isinstance(o, dict) or not isinstance(o.get("value"), str) or not _OPTION_VALUE.fullmatch(o["value"])
                    or not isinstance(o.get("label"), str) or o["label"] == "" or len(o["label"]) > 80 or any(x["value"] == o["value"] for x in options)):
                return bad(f"An option of {name} needs a unique value (A-Z, a-z, 0-9, _ and -) and a label.")
            options.append({"value": o["value"], "label": o["label"]})
        f["options"] = options
    if "default" in raw:
        d = raw["default"]
        if type_ == "boolean":
            ok = isinstance(d, bool)
        elif type_ == "number":
            ok = is_number(d)
        elif type_ == "select":
            ok = isinstance(d, str) and any(o["value"] == d for o in f.get("options", []))
        elif type_ == "list":
            ok = False
        else:
            ok = isinstance(d, str) and len(d) <= 2000
        if not ok:
            return bad(f"The default of {name} does not fit its type.")
        f["default"] = d
    if type_ == "list":
        if depth >= 1:
            return bad(f"The list {name} cannot sit inside another list.")
        item_fields = raw.get("itemFields")
        if not isinstance(item_fields, list) or len(item_fields) < 1 or len(item_fields) > 20:
            return bad(f"The list {name} needs 1 to 20 itemFields.")
        items: list = []
        for i, entry in enumerate(item_fields):
            item = _sanitize_field(entry, f"{path}.itemFields[{i}]", depth + 1, issues)
            if item is None:
                return None
            if any(x["name"] == item["name"] for x in items):
                return bad(f"The list {name} has two item fields called {item['name']}.")
            items.append(item)
        if f.get("itemLabel") and not any(x["name"] == f["itemLabel"] for x in items):
            return bad(f"itemLabel of {name} names no item field.")
        f["itemFields"] = items
    return f


def sanitize_fields(raw: Any, path: str) -> tuple[Optional[list], list]:
    """The fields of an own block, sanitized: ``(fields, issues)``; ``fields`` is None when any of them is invalid."""
    issues: list = []
    if not isinstance(raw, list):
        return None, [{"path": path, "code": "invalid_field", "message": "fields must be a list."}]
    if len(raw) > MAX_FIELDS:
        return None, [{"path": path, "code": "invalid_field", "message": f"A block has at most {MAX_FIELDS} fields."}]
    out: list = []
    for i, entry in enumerate(raw):
        f = _sanitize_field(entry, f"{path}[{i}]", 0, issues)
        if f is not None and any(x["name"] == f["name"] for x in out):
            issues.append({"path": f"{path}[{i}]", "code": "invalid_field", "message": f"Two fields are called {f['name']}."})
            return None, issues
        if f is None:
            return None, issues
        out.append(f)
    return out, issues


def valid_class_name(v: Any) -> bool:
    """The class names of a block style: one to four tokens."""
    return isinstance(v, str) and _CLASS_NAME.fullmatch(v) is not None and all(_CLASS_TOKEN.fullmatch(t) for t in v.split(" "))


def sanitize_styles(raw: Any) -> list:
    out: list = []
    if not isinstance(raw, list):
        return out
    for s in raw:
        if (isinstance(s, dict) and isinstance(s.get("id"), str) and STYLE_ID.fullmatch(s["id"]) and isinstance(s.get("name"), str) and s["name"] != ""
                and len(s["name"]) <= 40 and valid_class_name(s.get("className")) and not any(x["id"] == s["id"] for x in out)
                and len(out) < MAX_STYLES_PER_BLOCK):
            out.append({"id": s["id"], "name": s["name"], "className": s["className"]})
    return out


def _style_keys(catalog: dict) -> list:
    return list(catalog["styles"]["keys"])


def own_definition(block: Any, owner_kind: str, owner_id: str, variants: list, catalog: Optional[dict] = None) -> Optional[dict]:
    """The definition of an own block, or None when the block is unusable (bad type for its owner, bad fields)."""
    if not isinstance(block, dict) or not isinstance(block.get("type"), str):
        return None
    m = OWN_TYPE.fullmatch(block["type"])
    if not m or m.group(1) != owner_id or not isinstance(block.get("name"), str) or block["name"] == "":
        return None
    fields, _ = sanitize_fields(block.get("fields"), "fields")
    if fields is None:
        return None
    category = block["category"] if isinstance(block.get("category"), str) and block["category"] != "" else "Other"
    keys = _style_keys(catalog or load_catalog())
    container = block.get("container") is True
    d: dict = {
        "type": block["type"], "title": block["name"], "category": category if category in CATEGORIES else "content", "fields": fields,
        "styles": keys if container else [k for k in keys if k != "gap"], "source": {"kind": owner_kind, "id": owner_id}, "group": category,
    }
    if container:
        d["container"] = True
    if isinstance(block.get("icon"), str):
        d["icon"] = block["icon"]
    if isinstance(block.get("description"), str):
        d["description"] = block["description"]
    if block.get("needsStorage") is True:
        d["needsStorage"] = True
    if variants:
        d["variants"] = variants
    return d


def catalog_for(theme: Optional[dict] = None, packs: Optional[list] = None) -> dict:
    """The catalogue an editor and the validator use for a site: the engine's blocks (with the block styles the theme gives them) followed
    by the own blocks of the theme and then of every pack (by pack id).  Without a theme that has blocks or styles and without packs it
    is the engine's catalogue itself (never modified: it is shared)."""
    base = load_catalog()
    styles = theme.get("blockStyles") if isinstance(theme, dict) and isinstance(theme.get("blockStyles"), dict) else {}
    own: list = []
    seen: set = set()

    def add(defs: list) -> None:
        for d in defs:
            if d["type"] not in seen and len(own) < MAX_OWN_BLOCKS:
                seen.add(d["type"])
                own.append(d)

    def defs_of(blocks: Any, kind: str, owner_id: str, style_of) -> list:
        out = []
        for b in (blocks[:MAX_BLOCKS_PER_PACKAGE] if isinstance(blocks, list) else []):
            t = b.get("type") if isinstance(b, dict) and isinstance(b.get("type"), str) else ""
            d = own_definition(b, kind, owner_id, style_of(t), base)
            if d is not None:
                out.append(d)
        return out

    def own_styles(t: str) -> list:
        return sanitize_styles(styles[t]) if t in styles else []

    if isinstance(theme, dict) and isinstance(theme.get("id"), str):
        add(defs_of(theme.get("blocks"), "theme", theme["id"], own_styles))
    for pack in sorted((p for p in (packs or []) if isinstance(p, dict) and isinstance(p.get("id"), str)), key=lambda p: p["id"]):
        add(defs_of(pack.get("blocks"), "pack", pack["id"], lambda _t: []))
    catalog_types = {b["type"] for b in base["blocks"]}
    styled = [t for t in styles if t in catalog_types and sanitize_styles(styles[t])]
    if not own and not styled:
        return base
    blocks = [({**b, "variants": sanitize_styles(styles[b["type"]])} if b["type"] in styled else b) for b in base["blocks"]]
    return {**base, "blocks": blocks + own}
