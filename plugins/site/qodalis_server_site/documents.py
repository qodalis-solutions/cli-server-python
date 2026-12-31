"""Page documents of the site builder: normalization and validation.

A re-implementation of ``normalizeDocument``, ``validateDocument``, ``validateChrome`` and ``validateParts`` of
``@qodalis/site-engine`` (see its README, "Validation rules", "Normalization", "Parts" and "Portability rules for
ports"), proven by the engine's vectors. Servers normalize a document, validate the result and store the normalized
form.
"""

from __future__ import annotations

import json
import math
import re
from functools import lru_cache
from importlib import resources
from typing import Any, Optional

from .site_actions import action_link, action_value_ok
from .site_texts import text_binding

MAX_BLOCKS = 500
MAX_DEPTH = 6
MAX_SHARED_BLOCKS = 20
MAX_DOCUMENT_BYTES = 512 * 1024
MAX_BYTES = MAX_DOCUMENT_BYTES
MAX_REF_LENGTH = 64
# The render budgets of a page (the engine's catalogue constants; the renderer and the publish step use them).
MAX_RENDERED_BLOCKS = 2000
MAX_PAGE_BYTES = 2 * 1024 * 1024
MAX_TABLE_ROWS = 100
MAX_TABLE_COLUMNS = 12
MAX_URL_LENGTH = 2000

_FORBIDDEN_KEYS = frozenset(("__proto__", "constructor", "prototype"))
_ID = re.compile(r"[A-Za-z0-9_-]{1,32}", re.ASCII)
_PART_ID = re.compile(r"[A-Za-z0-9_-]{1,64}", re.ASCII)
_PALETTE_REF = re.compile(r"palette:[a-z0-9-]{1,32}", re.ASCII)
_PART_KINDS = ("header", "footer", "shared")
_BREAKPOINTS = ("base", "tablet", "mobile")
_HERO_LAYOUT_TO_VARIANT = {"centered": "centered", "split": "image-right", "image-background": "image-behind"}
_ANCHOR = re.compile(r"[a-z0-9-]{1,64}", re.ASCII)
_HIDE_ON = ("mobile", "tablet", "desktop")
_URL_SCHEMES = ("http://", "https://", "mailto:", "tel:")
# a block of a theme or a plugin: `<owner>:<name>` (the engine's OWN_TYPE)
_OWN_TYPE = re.compile(r"([a-z][a-z0-9-]{1,39}):([a-z][a-z0-9-]{0,39})", re.ASCII)
_VARIANT = re.compile(r"[a-z][a-z0-9-]{0,31}", re.ASCII)
_ACTION_ID = re.compile(r"[A-Za-z0-9_-]{1,32}", re.ASCII)
_LONE_SURROGATE = re.compile("[\ud800-\udfff]")

_DEFAULT_MAX_LENGTH = {"string": 300, "text": 2000, "markdown": 20000}
_DEFAULT_MAX_ITEMS = 24


# --------------------------------------------------------------------------------------------------------------------
# catalogue


@lru_cache(maxsize=1)
def _load_catalog_cached() -> dict:
    text = resources.files(__package__).joinpath("catalog.json").read_text(encoding="utf-8")
    return json.loads(text)


def load_catalog() -> dict:
    """The block catalogue shipped with the package (a copy of the engine's ``dist/catalog.json``)."""
    return _load_catalog_cached()


def _definitions(catalog: dict) -> dict:
    return {b["type"]: b for b in catalog.get("blocks", [])}


# --------------------------------------------------------------------------------------------------------------------
# normalization


def _strip_nul(text: str) -> str:
    return text.replace("\x00", "") if "\x00" in text else text


def _sanitize(value: Any) -> Any:
    """A deep copy without NUL characters (in strings and keys) and without the keys ``__proto__``, ``constructor``
    and ``prototype``. Iterative: a hostile document can be nested far deeper than Python's recursion limit."""
    if not isinstance(value, (dict, list)):
        return _strip_nul(value) if isinstance(value, str) else value

    root: Any = {} if isinstance(value, dict) else []
    stack = [(value, root)]
    while stack:
        src, dst = stack.pop()
        if isinstance(src, dict):
            # the raw keys sorted by code point: of keys that become equal the last one wins, whatever the input's order
            for raw in sorted(src):
                key = _strip_nul(raw) if isinstance(raw, str) else raw
                if key in _FORBIDDEN_KEYS:
                    continue
                dst[key] = _copy_child(src[raw], stack)
        else:
            for item in src:
                dst.append(_copy_child(item, stack))
    return root


def _copy_child(item: Any, stack: list) -> Any:
    if isinstance(item, dict):
        child: Any = {}
    elif isinstance(item, list):
        child = []
    else:
        return _strip_nul(item) if isinstance(item, str) else item
    stack.append((item, child))
    return child


def _filter_fields(value: Any, fields: list) -> Any:
    """Keep only the keys of ``fields`` in an object (in the catalogue's field order, like the engine); list fields
    filter their object rows by ``itemFields`` the same way."""
    if not isinstance(value, dict):
        return value
    kept = {}
    for field in fields:
        name = field["name"]
        if name not in value:
            continue
        item = value[name]
        if field.get("type") == "list" and isinstance(item, list):
            if field.get("itemFields") is not None:
                item = [_filter_fields(row, field["itemFields"]) if isinstance(row, dict) else row for row in item]
        kept[name] = item
    return kept


def _is_empty_value(value: Any) -> bool:
    return value is None or (isinstance(value, str) and value == "")


def hide_on_to_style(hide_on: Any) -> Optional[dict]:
    """``hideOn`` as a ``style`` (desktop is ``base.hidden``; tablet and mobile override it when they differ from the
    width above); None when ``hideOn`` is not a list of the three names."""
    if not isinstance(hide_on, list) or not all(isinstance(v, str) and v in _HIDE_ON for v in hide_on):
        return None
    d, t, m = "desktop" in hide_on, "tablet" in hide_on, "mobile" in hide_on
    out: dict = {}
    if d:
        out["base"] = {"hidden": True}
    if t != d:
        out["tablet"] = {"hidden": t}
    if m != t:
        out["mobile"] = {"hidden": m}
    return out


def _move_hide_on(node: dict) -> None:
    if "hideOn" not in node:
        return
    legacy = hide_on_to_style(node["hideOn"])
    if legacy is None:
        return
    if not legacy:
        del node["hideOn"]
        return
    style = node.get("style") if "style" in node else None
    if "style" in node and not isinstance(style, dict):
        return  # the hideOn stays for the validator
    del node["hideOn"]
    style = dict(style) if isinstance(style, dict) else {}
    for bp in _BREAKPOINTS:
        hidden = legacy.get(bp)
        if hidden is None:
            continue
        existing = style.get(bp)
        if bp in style and not isinstance(existing, dict):
            continue
        merged = dict(existing) if isinstance(existing, dict) else {}
        if "hidden" not in merged:
            merged["hidden"] = hidden["hidden"]
        style[bp] = merged
    node["style"] = style


def _move_hero_layout(node: dict) -> None:
    settings = node.get("settings")
    if node.get("type") != "hero" or not isinstance(settings, dict):
        return
    layout = settings.get("layout")
    if not isinstance(layout, str) or layout not in _HERO_LAYOUT_TO_VARIANT:
        return
    if not _is_empty_value(settings.get("variant")):
        return
    del settings["layout"]
    settings["variant"] = _HERO_LAYOUT_TO_VARIANT[layout]


def normalize_document(doc: Any, catalog: Optional[dict] = None) -> Any:
    """A copy of ``doc`` that is the normal form the validator and the renderer work on: NUL characters removed from
    strings and keys, the keys ``__proto__``, ``constructor`` and ``prototype`` never copied (of keys that become equal
    the last one in code point order wins, so the result does not depend on key order), the settings of every block of
    a catalogue type reduced to the keys the catalogue defines (also inside list rows), ``hideOn`` moved into ``style``
    and a hero's ``layout`` moved into ``variant``. Invalid values stay for the validator. The input is not modified."""
    definitions = _definitions(catalog if catalog is not None else load_catalog())
    if not isinstance(doc, dict):
        return doc
    result = _sanitize(doc)
    if not isinstance(result.get("blocks"), list):
        return result

    stack = list(result["blocks"])
    while stack:
        block = stack.pop()
        if not isinstance(block, dict):
            continue
        definition = definitions.get(block.get("type")) if isinstance(block.get("type"), str) else None
        if definition is not None and isinstance(block.get("settings"), dict):
            block["settings"] = _filter_fields(block["settings"], definition.get("fields", []))
        _move_hide_on(block)
        _move_hero_layout(block)
        children = block.get("children")
        if isinstance(children, list):
            stack.extend(children)
    return result


# --------------------------------------------------------------------------------------------------------------------
# validation


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _finite(value: Any) -> bool:
    try:
        return math.isfinite(value)
    except OverflowError:  # an integer too large for a float: Infinity in JavaScript
        return False


def _is_absent(value: Any, field: dict) -> bool:
    if value is None or (isinstance(value, str) and value == ""):
        return True
    return field.get("type") == "list" and bool(field.get("required")) and isinstance(value, list) and len(value) == 0


def _is_valid_address(url: str) -> bool:
    if any(ord(c) <= 0x20 or ord(c) == 0x7F for c in url):
        return False
    if url.startswith("#"):
        return True
    if url.startswith("/"):
        return len(url) == 1 or url[1] not in "/\\"
    for scheme in _URL_SCHEMES:
        head = url[: len(scheme)]
        if len(url) > len(scheme) and head.isascii() and head.lower() == scheme:
            return True
    return False


def _utf8_len(text: str) -> int:
    """UTF-8 size of a string; a lone surrogate counts as U+FFFD (3 bytes) instead of raising."""
    return len(text.encode("utf-8", "surrogatepass"))


def _json_utf8_len(text: str) -> int:
    """UTF-8 size of JSON text; the engine measures ``JSON.stringify``, which writes a lone surrogate as a 6 character
    escape (``\\ud800``): it counts 6 bytes, not the 3 of U+FFFD."""
    return _utf8_len(text) + 3 * len(_LONE_SURROGATE.findall(text))


def _json_size(value: Any, limit: int) -> int:
    """The UTF-8 size of the compact JSON of ``value`` as ``JSON.stringify`` writes it (a lone surrogate counts 6
    bytes), counted without recursion; stops once it passes ``limit``."""
    size = 0
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            size += 2 + max(len(item) - 1, 0)
            for key, child in item.items():
                size += _json_utf8_len(json.dumps(key if isinstance(key, str) else str(key), ensure_ascii=False)) + 1
                stack.append(child)
        elif isinstance(item, list):
            size += 2 + max(len(item) - 1, 0)
            stack.extend(item)
        else:
            try:
                size += _json_utf8_len(json.dumps(item, ensure_ascii=False))
            except (TypeError, ValueError):
                size += _utf8_len(str(item)) + 2
        if size > limit:
            return size
    return size


def _count_blocks(blocks: list, limit: int) -> int:
    """Every entry of every ``children`` list counts, whatever it is; stops once it passes ``limit``."""
    count = 0
    stack = [blocks]
    while stack:
        entries = stack.pop()
        for entry in entries:
            count += 1
            if count > limit:
                return count
            if isinstance(entry, dict) and isinstance(entry.get("children"), list):
                stack.append(entry["children"])
    return count


def _count_blocks_of_type(blocks: list, block_type: str) -> int:
    count = 0
    stack = [blocks]
    while stack:
        for entry in stack.pop():
            if isinstance(entry, dict):
                if entry.get("type") == block_type:
                    count += 1
                if isinstance(entry.get("children"), list):
                    stack.append(entry["children"])
    return count


def _cell_count(line: str) -> int:
    start, end = 0, len(line)
    while start < end and line[start] in " \t":
        start += 1
    while end > start and line[end - 1] in " \t":
        end -= 1
    pipes = 0
    i = start
    while i < end:
        if line[i] == "\\":
            i += 1
        elif line[i] == "|":
            pipes += 1
        i += 1
    if start < end and line[start] == "|":
        pipes -= 1
    if end - 1 > start and line[end - 1] == "|" and line[end - 2] != "\\":
        pipes -= 1
    return max(1, pipes + 1)


def table_too_big(body: str) -> bool:
    """A Markdown table of more than 100 rows (lines with a ``|`` besides the header and the delimiter) or 12 columns."""
    lines = [line for line in body.split("\n") if "|" in line]
    columns = max((_cell_count(line) for line in lines), default=0)
    return max(0, len(lines) - 2) > MAX_TABLE_ROWS or columns > MAX_TABLE_COLUMNS


_COLLECTION_ID = re.compile(r"[a-z][a-z0-9-]{0,31}/[a-z0-9][a-z0-9-]{0,63}", re.ASCII)
_FIELD_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}", re.ASCII)


_ANCHOR_MESSAGE = ("{label} has 1 to 64 characters of a-z, 0-9 and -, and is not \"main\" or a name ending in -sent or "
                   "-error.")


def _valid_anchor(value: str) -> bool:
    return _ANCHOR.fullmatch(value) is not None and value != "main" and not value.endswith("-sent") \
        and not value.endswith("-error")


def _ref_set(refs: dict, key: str) -> set:
    value = refs.get(key)
    return set() if value is None else set(value)


def _is_empty(value: Any) -> bool:
    return value is None or (isinstance(value, str) and value == "")


class _Validator:
    def __init__(self, catalog: dict, refs: Optional[dict], page: Any) -> None:
        self.definitions = _definitions(catalog)
        self.errors: list = []
        self.ids: set = set()
        self.anchors: set = set()
        self.media_ids = self.form_ids = self.page_ids = None
        self.text_names: Optional[set] = None
        self.action_ids: Optional[set] = None
        self.menu_ids: Optional[set] = None
        self.palette_ids: Optional[set] = None
        self.parts: Optional[dict] = None
        self.styles = (catalog.get("styles") or load_catalog().get("styles") or {}).get("keys", {})
        self.collections: Optional[dict] = None
        self.item_pages: Optional[dict] = None
        if refs is not None:
            collections = refs.get("collections")
            self.collections = collections if isinstance(collections, dict) else {}
            item_pages = refs.get("itemPages")
            self.item_pages = item_pages if isinstance(item_pages, dict) else None
            self.media_ids = _ref_set(refs, "mediaIds")
            self.form_ids = _ref_set(refs, "formIds")
            self.page_ids = _ref_set(refs, "pageIds")
            self.menu_ids = None if refs.get("menuIds") is None else _ref_set(refs, "menuIds")
            self.palette_ids = None if refs.get("paletteIds") is None else _ref_set(refs, "paletteIds")
            self.text_names = None if refs.get("textNames") is None else _ref_set(refs, "textNames")
            self.action_ids = None if refs.get("actionIds") is None else _ref_set(refs, "actionIds")
            parts = refs.get("parts")
            self.parts = parts if isinstance(parts, dict) else None
        self.page: dict = page if isinstance(page, dict) else {}
        self.block_id: Optional[str] = None
        self.definition: Optional[dict] = None
        self.settings: Optional[dict] = None
        self.paged_seen = False

    def error(self, path: str, code: str, message: str) -> None:
        entry = {"path": path, "code": code, "message": message}
        if self.block_id is not None:
            entry["blockId"] = self.block_id
        self.errors.append(entry)

    # the page that holds the document

    def check_page(self, page: dict) -> None:
        kind = page.get("kind")
        if kind is not None and kind != "page" and kind != "item":
            self.error("kind", "invalid_option", "A page is a page or an item page.")
            return
        if kind != "item":
            return
        collection = page.get("itemCollection")
        if _is_empty(collection):
            self.error("itemCollection", "required", "An item page needs a collection.")
        elif not isinstance(collection, str):
            self.error("itemCollection", "invalid_type", "The collection must be text.")
        elif not _COLLECTION_ID.fullmatch(collection) or (self.collections is not None and collection not in self.collections):
            self.error("itemCollection", "unknown_collection", "The collection does not exist.")
        elif self.collections is not None:
            info = self.collections[collection]
            key = info.get("keyField") if isinstance(info, dict) else None
            if not isinstance(key, str) or key == "":
                self.error("itemCollection", "not_an_item_collection",
                           "The collection has no key field, so it cannot have item pages.")

    # blocks

    def block(self, block: Any, path: str, depth: int, parent: Optional[dict]) -> None:
        self.block_id = None
        if not isinstance(block, dict):
            self.error(path, "invalid_document", "A block must be an object.")
            return

        block_id = block.get("id")
        if isinstance(block_id, str) and _ID.fullmatch(block_id) and not block_id.startswith("builtin-"):
            self.block_id = block_id
            if block_id in self.ids:
                self.error(f"{path}.id", "duplicate_id", f"The block id \"{block_id}\" is used twice.")
            self.ids.add(block_id)
        else:
            self.error(f"{path}.id", "invalid_id", "A block id has 1 to 32 characters of A-Z, a-z, 0-9, _ and -, and does not start with \"builtin-\".")

        block_type = block.get("type")
        definition = self.definitions.get(block_type) if isinstance(block_type, str) else None
        if definition is None:
            if isinstance(block_type, str) and _OWN_TYPE.fullmatch(block_type):
                # a block of a theme or a plugin the site does not have (any more): the document stays valid, the page
                # leaves the block out; only the structure is checked
                self.foreign(block, path, depth, self.block_id)
                return
            self.error(f"{path}.type", "unknown_block", "Unknown block type.")
            return
        self.variant(block, path)

        if definition.get("itemPageOnly") and self.page.get("kind") != "item":
            self.error(f"{path}.type", "item_block_outside_item_page", f"A {block_type} block belongs on an item page.")

        if block_type == "shared" and self.page.get("part"):
            self.error(f"{path}.type", "shared_in_part",
                       "A shared block cannot be placed in a header, a footer or a shared part.")

        if parent is not None:
            allowed = parent.get("allowedChildren")
            if (block_type not in allowed) if allowed is not None else (block_type == "section"):
                self.error(f"{path}.type", "child_not_allowed", f"A {parent['type']} cannot contain a {block_type}.")

        if "hideOn" in block:
            hide_on = block["hideOn"]
            if not isinstance(hide_on, list):
                self.error(f"{path}.hideOn", "invalid_type", "hideOn must be a list.")
            else:
                for k, entry in enumerate(hide_on):
                    if not isinstance(entry, str) or entry not in _HIDE_ON:
                        self.error(f"{path}.hideOn[{k}]", "invalid_option", "Use mobile, tablet or desktop.")

        style = block.get("style")
        if style is not None:
            self.check_style(style, f"{path}.style", definition)

        settings = block.get("settings")
        if not isinstance(settings, dict):
            self.error(f"{path}.settings", "invalid_document", "A block must have settings (an object).")
        else:
            self.definition, self.settings = definition, settings
            for field in definition.get("fields", []):
                self.field(settings.get(field["name"]), field, f"{path}.settings.{field['name']}")
            if block_type == "data-list":
                self.check_data_list(settings, f"{path}.settings")
            self.definition = self.settings = None

        if "children" not in block:
            return
        children = block["children"]
        if not isinstance(children, list):
            self.error(f"{path}.children", "invalid_type", "children must be a list.")
        elif not children:
            return
        elif not definition.get("container"):
            self.error(f"{path}.children", "not_container", f"A {block_type} cannot have children.")
        elif depth + 1 > MAX_DEPTH:
            self.error(f"{path}.children", "too_deep", "Blocks can be nested six levels deep.")
        else:
            for k, child in enumerate(children):
                self.block(child, f"{path}.children[{k}]", depth + 1, definition)
                self.block_id = None

    def variant(self, block: dict, path: str) -> None:
        """``variant`` is a block style id of the theme: its form is checked, an id the theme does not have is not an
        error (a theme can change under a document)."""
        variant = block.get("variant")
        if variant is not None and (not isinstance(variant, str) or not _VARIANT.fullmatch(variant)):
            self.error(f"{path}.variant", "invalid_variant",
                       "A block style id has 1 to 32 characters of a-z, 0-9 and -, and starts with a letter.")

    def foreign(self, block: dict, path: str, depth: int, block_id: Optional[str]) -> None:
        """A block whose type has the form of a theme's or plugin's (``owner:name``) but is not in the catalogue: only
        the structure is checked (variant, settings an object, children and their depth); its children are checked as
        blocks without a parent."""
        self.block_id = block_id
        self.variant(block, path)
        if not isinstance(block.get("settings"), dict):
            self.error(f"{path}.settings", "invalid_document", "A block must have settings (an object).")
        if "children" not in block:
            return
        children = block["children"]
        if not isinstance(children, list):
            self.error(f"{path}.children", "invalid_type", "children must be a list.")
        elif not children:
            return
        elif depth + 1 > MAX_DEPTH:
            self.error(f"{path}.children", "too_deep", "Blocks can be nested six levels deep.")
        else:
            for k, child in enumerate(children):
                self.block(child, f"{path}.children[{k}]", depth + 1, None)
                self.block_id = None

    def style_value_ok(self, key: str, value: Any) -> bool:
        spec = self.styles.get(key)
        if spec is None:
            return False
        kind = spec.get("kind")
        if kind == "enum":
            return isinstance(value, str) and value in spec["values"]
        if kind == "color":
            return isinstance(value, str) and (value in spec["values"] or _PALETTE_REF.fullmatch(value) is not None)
        if kind == "media":
            return isinstance(value, str) and value != "" and len(value) <= MAX_REF_LENGTH
        if kind == "boolean":
            return isinstance(value, bool)
        return False

    def check_style(self, style: Any, path: str, definition: dict) -> None:
        """``style``: ``base``, ``tablet`` and ``mobile`` sets (any other key: ``unknown_style``), each with the style keys
        the block takes (``unknown_style`` for any other) and a value of the key (``invalid_style``; ``backgroundImage``
        only in ``base``; unknown media id: ``unknown_media``). Fixed order: the breakpoints, then other keys sorted by
        code point, and inside a set the keys sorted by code point."""
        if not isinstance(style, dict):
            self.error(path, "invalid_type", "The style must be an object.")
            return
        allowed = definition.get("styles") or []
        known = [bp for bp in _BREAKPOINTS if bp in style]
        others = sorted(k for k in style if k not in _BREAKPOINTS)
        for bp in known + others:
            if bp not in _BREAKPOINTS:
                self.error(f"{path}.{bp}", "unknown_style", "A style has base, tablet and mobile.")
                continue
            style_set = style[bp]
            if style_set is None:
                continue
            if not isinstance(style_set, dict):
                self.error(f"{path}.{bp}", "invalid_type", "A style set must be an object.")
                continue
            for key in sorted(style_set):
                p = f"{path}.{bp}.{key}"
                value = style_set[key]
                if key not in self.styles or key not in allowed:
                    self.error(p, "unknown_style", f"{definition.get('title', definition['type'])} has no style \"{key}\".")
                elif _is_empty(value):
                    continue
                elif not self.style_value_ok(key, value):
                    self.error(p, "invalid_style", f"Not a value of \"{key}\".")
                elif key == "backgroundImage":
                    if bp != "base":
                        self.error(p, "invalid_style", "A background image is set for every width, not for tablet or mobile.")
                    elif self.media_ids is not None and value not in self.media_ids:
                        self.error(p, "unknown_media", "The background image does not exist.")
                elif isinstance(value, str) and value.startswith("palette:") and self.palette_ids is not None \
                        and value[8:] not in self.palette_ids:
                    self.error(p, "invalid_style", "The theme has no palette colour with that id.")

    def check_data_list(self, settings: dict, path: str) -> None:
        if settings.get("paged") is True:
            if self.paged_seen:
                self.error(f"{path}.paged", "multiple_paged_lists", "A page can have only one paged list.")
            self.paged_seen = True
        link = settings.get("itemPage")
        if (
            settings.get("linkTo") == "item"
            and self.item_pages is not None
            and isinstance(link, dict)
            and link.get("type") == "page"
            and isinstance(link.get("pageId"), str)
            and link["pageId"] != ""
        ):
            page_id = link["pageId"]
            known = self.page_ids is None or page_id in self.page_ids
            if known and (page_id not in self.item_pages or self.item_pages[page_id] != settings.get("collection")):
                self.error(f"{path}.itemPage.pageId", "not_an_item_collection",
                           "The linked page is not an item page of this collection.")

    # fields

    def field_collection(self, field: dict) -> Optional[str]:
        """The collection a ``datafield`` reads from, or None when it cannot be told."""
        source = field.get("collectionFrom")
        if source:
            value = self.settings.get(source) if self.settings is not None else None
            return value if isinstance(value, str) else None
        value = self.page.get("itemCollection") if self.page.get("kind") == "item" else None
        return value if isinstance(value, str) else None

    def is_required(self, field: dict) -> bool:
        if field.get("required"):
            return True
        when = field.get("requiredWhen")
        if not when or self.settings is None or self.definition is None:
            return False
        value = self.settings.get(when["field"])
        if _is_empty(value):
            value = next((f.get("default") for f in self.definition.get("fields", []) if f["name"] == when["field"]), None)
        return isinstance(value, str) and value in when["values"]

    def field(self, value: Any, field: dict, path: str) -> None:
        kind = field.get("type")
        label = field.get("label", field["name"])
        if _is_empty(value) or (kind == "list" and isinstance(value, list) and len(value) == 0):
            if self.is_required(field):
                self.error(path, "required", f"{label} is required.")
            return

        if kind in ("string", "text", "markdown"):
            bound = text_binding(value)
            if bound is not None:
                # a text of the site: the build puts it in, within the limits of the field
                if self.text_names is not None and bound not in self.text_names:
                    self.error(path, "unknown_text", "The site has no text with this name.")
                return
            if not isinstance(value, str):
                self.error(path, "invalid_type", f"{label} must be text.")
                return
            if kind == "string" and ("\n" in value or "\r" in value):
                self.error(path, "invalid_type", f"{label} must be one line.")
                return
            maximum = field.get("maxLength")
            if maximum is None:
                maximum = _DEFAULT_MAX_LENGTH[kind]
            if len(value) > maximum:
                self.error(path, "too_long", f"{label} has at most {maximum} characters.")
                return
            if field.get("table") and table_too_big(value):
                self.error(path, "too_many_items",
                           f"{label} has at most {MAX_TABLE_ROWS} rows and {MAX_TABLE_COLUMNS} columns.")
        elif kind == "anchor":
            if not isinstance(value, str):
                self.error(path, "invalid_type", f"{label} must be text.")
            elif not _valid_anchor(value):
                self.error(path, "invalid_anchor", _ANCHOR_MESSAGE.format(label=label))
            elif value in self.anchors:
                self.error(path, "duplicate_anchor", f"The anchor \"{value}\" is used twice.")
            else:
                self.anchors.add(value)
        elif kind == "anchorRef":
            # a reference: the same name rules as an anchor, but it is not declared, so it never repeats
            if not isinstance(value, str):
                self.error(path, "invalid_type", f"{label} must be text.")
            elif not _valid_anchor(value):
                self.error(path, "invalid_anchor", _ANCHOR_MESSAGE.format(label=label))
        elif kind == "number":
            if not _is_number(value) or not _finite(value):
                self.error(path, "invalid_type", f"{label} must be a number.")
            elif (field.get("min") is not None and value < field["min"]) or (
                field.get("max") is not None and value > field["max"]
            ):
                self.error(path, "out_of_range", f"{label} is out of range.")
        elif kind == "boolean":
            if not isinstance(value, bool):
                self.error(path, "invalid_type", f"{label} must be true or false.")
        elif kind == "select":
            if not isinstance(value, str):
                self.error(path, "invalid_type", f"{label} must be text.")
            elif not any(o.get("value") == value for o in (field.get("options") or [])):
                self.error(path, "invalid_option", f"{label} is not one of the options.")
        elif kind in ("media", "form"):
            self.reference(value, path, kind, label)
        elif kind == "menu":
            self.menu(value, path, label)
        elif kind == "part":
            self.part(value, path, label)
        elif kind == "collection":
            self.collection(value, path, label)
        elif kind == "datafield":
            self.datafield(value, field, path, label)
        elif kind == "link":
            self.link(value, path, label)
        elif kind == "list":
            self.list(value, field, path, label)

    def menu(self, value: Any, path: str, label: str) -> None:
        if not isinstance(value, str):
            self.error(path, "invalid_type", f"{label} must be an id.")
        elif len(value) > MAX_REF_LENGTH:
            self.error(path, "too_long", f"{label} is not a valid id.")
        elif self.menu_ids is not None and value not in self.menu_ids:
            self.error(path, "unknown_menu", f"{label} does not exist.")

    def part(self, value: Any, path: str, label: str) -> None:
        if not isinstance(value, str):
            self.error(path, "invalid_type", f"{label} must be an id.")
        elif len(value) > MAX_REF_LENGTH:
            self.error(path, "too_long", f"{label} is not a valid id.")
        elif self.parts is not None:
            if value not in self.parts:
                self.error(path, "unknown_part", f"{label} does not exist.")
            else:
                info = self.parts[value]
                if not isinstance(info, dict) or info.get("kind") != "shared":
                    self.error(path, "wrong_part_kind", f"{label} is not a shared part.")

    def collection(self, value: Any, path: str, label: str) -> None:
        if not isinstance(value, str):
            self.error(path, "invalid_type", f"{label} must be text.")
        elif not _COLLECTION_ID.fullmatch(value) or (self.collections is not None and value not in self.collections):
            self.error(path, "unknown_collection", f"{label} does not exist.")

    def datafield(self, value: Any, field: dict, path: str, label: str) -> None:
        if not isinstance(value, str):
            self.error(path, "invalid_type", f"{label} must be text.")
            return
        if not _FIELD_NAME.fullmatch(value):
            self.error(path, "unknown_field", f"{label} is not a field name.")
            return
        collection = self.field_collection(field)
        info = self.collections.get(collection) if collection is not None and self.collections is not None else None
        if info is not None:
            fields = info.get("fields") if isinstance(info, dict) else None
            found = next(
                (f for f in (fields if isinstance(fields, list) else []) if isinstance(f, dict) and f.get("name") == value),
                None,
            )
            types = field.get("fieldTypes")  # an empty list allows no field at all, as in the engine
            if found is None or (types is not None and found.get("type") not in types):
                self.error(path, "unknown_field", f"{label} is not a usable field of the collection.")

    def reference(self, value: Any, path: str, kind: str, label: str) -> None:
        if not isinstance(value, str):
            self.error(path, "invalid_type", f"{label} must be an id.")
        elif len(value) > MAX_REF_LENGTH:
            self.error(path, "too_long", f"{label} is not a valid id.")
        else:
            known, code = (self.media_ids, "unknown_media") if kind == "media" else (self.form_ids, "unknown_form")
            if known is not None and value not in known:
                self.error(path, code, f"{label} does not exist.")

    def link(self, value: Any, path: str, label: str) -> None:
        if not isinstance(value, dict):
            self.error(path, "invalid_type", f"{label} must be a link.")
            return
        link_type = value.get("type")
        if link_type == "page":
            page_id = value.get("pageId")
            if not isinstance(page_id, str) or page_id == "":
                self.error(f"{path}.pageId", "invalid_link", "A page link needs a page id.")
            elif self.page_ids is not None and page_id not in self.page_ids:
                self.error(f"{path}.pageId", "unknown_page", "The linked page does not exist.")
        elif link_type == "url":
            url = value.get("url")
            if not isinstance(url, str) or not _is_valid_address(url):
                self.error(f"{path}.url", "invalid_link",
                           "Use an http(s), mailto or tel address, a path starting with / or an anchor.")
            elif len(url) > MAX_URL_LENGTH:
                self.error(f"{path}.url", "too_long", "The address has at most 2000 characters.")
        elif link_type == "action":
            self.action_link(value, path)
        else:
            self.error(f"{path}.type", "invalid_type", "A link is a page, a url or an action.")

    def action_link(self, value: dict, path: str) -> None:
        """``{"type": "action", "actionId", "values"?}`` (the id of an action of the site) or, in a theme,
        ``{"type": "action", "placeholder": name}``; no other key."""
        keys = list(value)
        if isinstance(value.get("actionId"), str) and all(k in ("type", "actionId", "values") for k in keys):
            action_id = value["actionId"]
            if not _ACTION_ID.fullmatch(action_id):
                self.error(f"{path}.actionId", "invalid_link", "An action link needs the id of an action.")
            elif self.action_ids is not None and action_id not in self.action_ids:
                self.error(f"{path}.actionId", "unknown_action", "The action does not exist.")
            if "values" in value:
                values = value["values"]
                if (
                    not isinstance(values, dict)
                    or len(values) > 10
                    or any(not action_value_ok(k, x) for k, x in values.items())
                ):
                    self.error(f"{path}.values", "invalid_link",
                               "values are text (500 characters) or { from: \"row\", field } for the names the action allows (at most 10).")
        elif isinstance(value.get("placeholder"), str) and all(k in ("type", "placeholder") for k in keys):
            if action_link(value) is None:
                self.error(f"{path}.placeholder", "invalid_link", "The placeholder is a name of 1 to 80 characters.")
        else:
            self.error(path, "invalid_link",
                       "An action link is { type: \"action\", actionId } (or { type: \"action\", placeholder: name } in a theme).")

    def list(self, value: Any, field: dict, path: str, label: str) -> None:
        if not isinstance(value, list):
            self.error(path, "invalid_type", f"{label} must be a list.")
            return
        maximum = field.get("maxItems")
        if maximum is None:
            maximum = _DEFAULT_MAX_ITEMS
        if len(value) > maximum:
            self.error(path, "too_many_items", f"{label} has at most {maximum} items.")
            return
        for i, row in enumerate(value):
            if not isinstance(row, dict):
                self.error(f"{path}[{i}]", "invalid_type", "A list item must be an object.")
                continue
            for item_field in field.get("itemFields") or []:
                self.field(row.get(item_field["name"]), item_field, f"{path}[{i}].{item_field['name']}")


_REF_KEYS = ("mediaIds", "formIds", "pageIds", "menuIds", "parts", "paletteIds", "collections", "itemPages",
             "textNames", "actionIds")


def _as_refs(refs: Any) -> Optional[dict]:
    if refs is None:
        return None
    return {key: refs.get(key) for key in _REF_KEYS}


def validate_document(
    doc: Any, catalog: Optional[dict] = None, refs: Optional[dict] = None, page: Optional[dict] = None
) -> list:
    """The problems of a document (normalize it first), as ``{path, blockId?, code, message}``: document order, then
    the field order of the catalogue; ``[]`` when valid.

    ``refs`` (the engine's ``Refs``) switches on the reference checks; a key missing from it is an empty set. Keys:
    ``mediaIds``, ``formIds``, ``pageIds`` (any iterable of ids; ``unknown_media``, ``unknown_form``, ``unknown_page``),
    ``collections`` (``{"<source>/<collection>": {"keyField": str|None, "fields": [{"name", "type", "label"?}]}}``;
    ``unknown_collection``, ``unknown_field``, ``not_an_item_collection``) and ``itemPages`` (``{pageId: collectionId}``,
    the item pages of the site; for the ``not_an_item_collection`` check of a list's item page), ``menuIds`` (iterable;
    ``unknown_menu`` at a ``menu`` field; absent or None: not checked), ``parts`` (``{partId: {"kind": "header"|"footer"|
    "shared"}}``; ``unknown_part`` / ``wrong_part_kind`` at a ``part`` field; absent: not checked) and ``paletteIds``
    (iterable; a ``palette:<id>`` style value not in it is ``invalid_style``; absent: not checked), ``textNames`` (iterable;
    a ``{"bind": {"text": name}}`` value of a string, text or markdown field whose name is not in it is ``unknown_text``;
    absent: not checked) and ``actionIds`` (iterable; an ``action`` link to an id not in it is ``unknown_action``; absent:
    not checked). ``page`` is the page
    that holds the document (``{"kind": "page"|"item", "itemCollection": str|None, "part": "header"|"footer"|"shared"}``,
    absent: an ordinary page; ``part`` set: the document is a part's, so a ``shared`` block is ``shared_in_part``); its
    own errors (path ``kind`` or ``itemCollection``) come first."""
    validator = _Validator(catalog if catalog is not None else load_catalog(), _as_refs(refs), page)
    if page:
        validator.check_page(validator.page)

    if not isinstance(doc, dict):
        validator.error("", "invalid_document", "The document must be an object.")
        return validator.errors
    if _is_number(doc.get("version")) is False or doc.get("version") != 1:
        validator.error("version", "invalid_document", "The document version must be 1.")
    blocks = doc.get("blocks")
    if not isinstance(blocks, list):
        validator.error("blocks", "invalid_document", "The document must have a list of blocks.")
        return validator.errors
    if _json_size(doc, MAX_BYTES) > MAX_BYTES:
        validator.error("", "too_long", "The document is larger than 512 KB.")
        return validator.errors
    if _count_blocks(blocks, MAX_BLOCKS) > MAX_BLOCKS:
        validator.error("blocks", "too_many_blocks", f"A document has at most {MAX_BLOCKS} blocks.")
        return validator.errors
    if _count_blocks_of_type(blocks, "shared") > MAX_SHARED_BLOCKS:
        validator.error("blocks", "too_many_shared", f"A document has at most {MAX_SHARED_BLOCKS} shared blocks.")

    for i, block in enumerate(blocks):
        validator.block(block, f"blocks[{i}]", 1, None)
    return validator.errors


def validate_chrome(chrome: Any, parts: Optional[dict] = None, site: bool = False) -> list:
    """The ``header`` and ``footer`` of a page (``default`` and ``none`` allowed) or, with ``site=True``, of the site
    (absent: the built-in one, or the id of a part). ``parts`` is ``{partId: {"kind": ...}}`` (absent: only the form is
    checked). Errors at ``header`` or ``footer``, header first: not text ``invalid_type``, over 64 code points
    ``too_long``, not a part ``unknown_part``, a part of another kind ``wrong_part_kind``. None and ``''`` are absent."""
    errors: list = []
    value = chrome if isinstance(chrome, dict) else {}
    for kind in ("header", "footer"):
        item = value.get(kind)
        if _is_empty(item):
            continue
        if not isinstance(item, str):
            errors.append({"path": kind, "code": "invalid_type", "message": f"The {kind} must be text."})
        elif not site and item in ("default", "none"):
            continue
        elif len(item) > MAX_REF_LENGTH:
            errors.append({"path": kind, "code": "too_long", "message": f"The {kind} is not a valid id."})
        elif isinstance(parts, dict):
            if item not in parts:
                errors.append({"path": kind, "code": "unknown_part", "message": f"The {kind} does not exist."})
            elif not isinstance(parts[item], dict) or parts[item].get("kind") != kind:
                errors.append({"path": kind, "code": "wrong_part_kind", "message": f"That part is not a {kind}."})
    return errors


def validate_parts(parts: Any) -> list:
    """The list of parts of a site: not a list ``invalid_type`` at ``parts``; per entry at ``parts[i]``: not an object
    ``invalid_type``; ``id`` missing ``required``, not text ``invalid_type``, outside ``[A-Za-z0-9_-]{1,64}``
    ``invalid_id``, used before ``duplicate_id``; ``kind`` missing ``required``, not header, footer or shared
    ``invalid_option``. None is no list at all (valid)."""
    errors: list = []
    if parts is None:
        return errors
    if not isinstance(parts, list):
        return [{"path": "parts", "code": "invalid_type", "message": "The parts must be a list."}]
    seen: set = set()
    for i, part in enumerate(parts):
        base = f"parts[{i}]"
        if not isinstance(part, dict):
            errors.append({"path": base, "code": "invalid_type", "message": "A part must be an object."})
            continue
        part_id, kind = part.get("id"), part.get("kind")
        if _is_empty(part_id):
            errors.append({"path": f"{base}.id", "code": "required", "message": "id is required."})
        elif not isinstance(part_id, str):
            errors.append({"path": f"{base}.id", "code": "invalid_type", "message": "id must be text."})
        elif not _PART_ID.fullmatch(part_id):
            errors.append({"path": f"{base}.id", "code": "invalid_id",
                           "message": "An id has 1 to 64 characters of a-z, A-Z, 0-9, _ and -."})
        elif part_id in seen:
            errors.append({"path": f"{base}.id", "code": "duplicate_id", "message": f"The id \"{part_id}\" is used twice."})
        else:
            seen.add(part_id)
        if _is_empty(kind):
            errors.append({"path": f"{base}.kind", "code": "required", "message": "kind is required."})
        elif not isinstance(kind, str) or kind not in _PART_KINDS:
            errors.append({"path": f"{base}.kind", "code": "invalid_option",
                           "message": "A part is a header, a footer or a shared part."})
    return errors
