"""Page documents of the site builder: normalization and validation.

A re-implementation of ``normalizeDocument`` and ``validateDocument`` of ``@qodalis/site-engine`` (see its README,
"Validation rules"), proven by the engine's vectors. Servers normalize a document, validate the result and store the
normalized form.
"""

from __future__ import annotations

import json
import math
import re
from functools import lru_cache
from importlib import resources
from typing import Any, Optional

MAX_BLOCKS = 300
MAX_DEPTH = 3
MAX_BYTES = 512 * 1024

_FORBIDDEN_KEYS = frozenset(("__proto__", "constructor", "prototype"))
_ID = re.compile(r"[A-Za-z0-9_-]{1,32}", re.ASCII)
_ANCHOR = re.compile(r"[a-z0-9-]{1,64}", re.ASCII)
_HIDE_ON = ("mobile", "tablet", "desktop")
_URL_SCHEMES = ("http://", "https://", "mailto:", "tel:")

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
            for key, item in src.items():
                key = _strip_nul(key) if isinstance(key, str) else key
                if key in _FORBIDDEN_KEYS:
                    continue
                dst[key] = _copy_child(item, stack)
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
            if field.get("itemFields"):
                item = [_filter_fields(row, field["itemFields"]) if isinstance(row, dict) else row for row in item]
        kept[name] = item
    return kept


def normalize_document(doc: Any, catalog: Optional[dict] = None) -> Any:
    """A copy of ``doc`` without settings keys the catalogue does not define (also inside list rows), without NUL
    characters and without the keys ``__proto__``, ``constructor`` and ``prototype``. Nothing else changes: invalid
    values stay for the validator. The input is not modified."""
    definitions = _definitions(catalog if catalog is not None else load_catalog())
    result = _sanitize(doc)
    if not isinstance(result, dict) or not isinstance(result.get("blocks"), list):
        return result

    stack = list(result["blocks"])
    while stack:
        block = stack.pop()
        if not isinstance(block, dict):
            continue
        definition = definitions.get(block.get("type")) if isinstance(block.get("type"), str) else None
        if definition is not None and isinstance(block.get("settings"), dict):
            block["settings"] = _filter_fields(block["settings"], definition.get("fields", []))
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


def _json_size(value: Any, limit: int) -> int:
    """The UTF-8 size of the compact JSON of ``value``, counted without recursion; stops once it passes ``limit``."""
    size = 0
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            size += 2 + max(len(item) - 1, 0)
            for key, child in item.items():
                size += _utf8_len(json.dumps(key if isinstance(key, str) else str(key), ensure_ascii=False)) + 1
                stack.append(child)
        elif isinstance(item, list):
            size += 2 + max(len(item) - 1, 0)
            stack.extend(item)
        else:
            try:
                size += _utf8_len(json.dumps(item, ensure_ascii=False))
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


_COLLECTION_ID = re.compile(r"[a-z][a-z0-9-]{0,31}/[a-z0-9][a-z0-9-]{0,63}", re.ASCII)
_FIELD_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}", re.ASCII)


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
            self.error(path, "invalid_document", "A block must be an object")
            return

        block_id = block.get("id")
        if isinstance(block_id, str) and _ID.fullmatch(block_id):
            self.block_id = block_id
            if block_id in self.ids:
                self.error(f"{path}.id", "duplicate_id", "The id is used by another block")
            self.ids.add(block_id)
        else:
            self.error(f"{path}.id", "invalid_id", "The id must be 1 to 32 letters, digits, '_' or '-'")

        block_type = block.get("type")
        definition = self.definitions.get(block_type) if isinstance(block_type, str) else None
        if definition is None:
            self.error(f"{path}.type", "unknown_block", "Unknown block type")
            return

        if definition.get("itemPageOnly") and self.page.get("kind") != "item":
            self.error(f"{path}.type", "item_block_outside_item_page", f"A {block_type} block belongs on an item page")

        if parent is not None:
            allowed = parent.get("allowedChildren")
            if (block_type not in allowed) if allowed is not None else (block_type == "section"):
                self.error(f"{path}.type", "child_not_allowed", f"A {parent['type']} cannot hold a {block_type}")

        if "hideOn" in block:
            hide_on = block["hideOn"]
            if not isinstance(hide_on, list):
                self.error(f"{path}.hideOn", "invalid_type", "hideOn must be a list")
            else:
                for k, entry in enumerate(hide_on):
                    if not isinstance(entry, str) or entry not in _HIDE_ON:
                        self.error(f"{path}.hideOn[{k}]", "invalid_option", "Use mobile, tablet or desktop")

        settings = block.get("settings")
        if not isinstance(settings, dict):
            self.error(f"{path}.settings", "invalid_document", "settings must be an object")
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
            self.error(f"{path}.children", "invalid_type", "children must be a list")
        elif not children:
            return
        elif not definition.get("container"):
            self.error(f"{path}.children", "not_container", f"A {block_type} cannot have children")
        elif depth >= MAX_DEPTH:
            self.error(f"{path}.children", "too_deep", f"Blocks can be nested {MAX_DEPTH} levels deep")
        else:
            for k, child in enumerate(children):
                self.block(child, f"{path}.children[{k}]", depth + 1, definition)
                self.block_id = None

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
        if _is_empty(value) or (kind == "list" and isinstance(value, list) and len(value) == 0):
            if self.is_required(field):
                self.error(path, "required", f"{field.get('label', field['name'])} is required.")
            return

        if kind == "string":
            if not isinstance(value, str) or "\n" in value or "\r" in value:
                self.error(path, "invalid_type", "Expected a single line of text")
            elif len(value) > field.get("maxLength", _DEFAULT_MAX_LENGTH["string"]):
                self.error(path, "too_long", "The text is too long")
        elif kind in ("text", "markdown"):
            if not isinstance(value, str):
                self.error(path, "invalid_type", "Expected text")
            elif len(value) > field.get("maxLength", _DEFAULT_MAX_LENGTH[kind]):
                self.error(path, "too_long", "The text is too long")
        elif kind == "anchor":
            self.anchor(value, path)
        elif kind == "number":
            if not _is_number(value) or not _finite(value):
                self.error(path, "invalid_type", "Expected a number")
            elif (field.get("min") is not None and value < field["min"]) or (
                field.get("max") is not None and value > field["max"]
            ):
                self.error(path, "out_of_range", "The number is out of range")
        elif kind == "boolean":
            if not isinstance(value, bool):
                self.error(path, "invalid_type", "Expected true or false")
        elif kind == "select":
            if not isinstance(value, str):
                self.error(path, "invalid_type", "Expected one of the options")
            elif value not in [o["value"] for o in field.get("options", [])]:
                self.error(path, "invalid_option", "Not one of the options")
        elif kind in ("media", "form"):
            self.reference(value, path, kind)
        elif kind == "collection":
            self.collection(value, path)
        elif kind == "datafield":
            self.datafield(value, field, path)
        elif kind == "link":
            self.link(value, path)
        elif kind == "list":
            self.list(value, field, path)

    def collection(self, value: Any, path: str) -> None:
        if not isinstance(value, str):
            self.error(path, "invalid_type", "Expected text")
        elif not _COLLECTION_ID.fullmatch(value) or (self.collections is not None and value not in self.collections):
            self.error(path, "unknown_collection", "The collection does not exist.")

    def datafield(self, value: Any, field: dict, path: str) -> None:
        if not isinstance(value, str):
            self.error(path, "invalid_type", "Expected text")
            return
        if not _FIELD_NAME.fullmatch(value):
            self.error(path, "unknown_field", "Not a field name.")
            return
        collection = self.field_collection(field)
        info = self.collections.get(collection) if collection is not None and self.collections is not None else None
        if info is not None:
            fields = info.get("fields") if isinstance(info, dict) else None
            found = next(
                (f for f in (fields if isinstance(fields, list) else []) if isinstance(f, dict) and f.get("name") == value),
                None,
            )
            types = field.get("fieldTypes")
            if found is None or (types and found.get("type") not in types):
                self.error(path, "unknown_field", "Not a usable field of the collection.")

    def anchor(self, value: Any, path: str) -> None:
        if not isinstance(value, str):
            self.error(path, "invalid_type", "Expected text")
        elif not _ANCHOR.fullmatch(value) or value == "main" or value.endswith("-sent") or value.endswith("-error"):
            self.error(path, "invalid_anchor", "Use lowercase letters, digits and '-' (not main, -sent or -error)")
        elif value in self.anchors:
            self.error(path, "duplicate_anchor", "The anchor is used elsewhere in the page")
        else:
            self.anchors.add(value)

    def reference(self, value: Any, path: str, kind: str) -> None:
        if not isinstance(value, str):
            self.error(path, "invalid_type", "Expected an id")
        elif len(value) > 64:
            self.error(path, "too_long", "The id is too long")
        else:
            known, code = (self.media_ids, "unknown_media") if kind == "media" else (self.form_ids, "unknown_form")
            if known is not None and value not in known:
                self.error(path, code, f"Unknown {kind}")

    def link(self, value: Any, path: str) -> None:
        if not isinstance(value, dict):
            self.error(path, "invalid_type", "Expected a link")
            return
        link_type = value.get("type")
        if link_type == "page":
            page_id = value.get("pageId")
            if not isinstance(page_id, str) or page_id == "":
                self.error(f"{path}.pageId", "invalid_link", "Choose a page")
            elif self.page_ids is not None and page_id not in self.page_ids:
                self.error(f"{path}.pageId", "unknown_page", "Unknown page")
        elif link_type == "url":
            url = value.get("url")
            if not isinstance(url, str) or not _is_valid_address(url):
                self.error(f"{path}.url", "invalid_link", "Not a valid address")
            elif len(url) > 2000:
                self.error(f"{path}.url", "too_long", "The address is too long")
        else:
            self.error(f"{path}.type", "invalid_type", "The link type must be page or url")

    def list(self, value: Any, field: dict, path: str) -> None:
        if not isinstance(value, list):
            self.error(path, "invalid_type", "Expected a list")
            return
        if len(value) > field.get("maxItems", _DEFAULT_MAX_ITEMS):
            self.error(path, "too_many_items", "Too many items")
            return
        for i, row in enumerate(value):
            if not isinstance(row, dict):
                self.error(f"{path}[{i}]", "invalid_type", "Expected an object")
                continue
            for item_field in field.get("itemFields", []):
                self.field(row.get(item_field["name"]), item_field, f"{path}[{i}].{item_field['name']}")


_REF_KEYS = ("mediaIds", "formIds", "pageIds", "collections", "itemPages")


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
    the item pages of the site; for the ``not_an_item_collection`` check of a list's item page). ``page`` is the page
    that holds the document (``{"kind": "page"|"item", "itemCollection": str|None}``, absent: an ordinary page); its
    own errors (path ``kind`` or ``itemCollection``) come first."""
    validator = _Validator(catalog if catalog is not None else load_catalog(), _as_refs(refs), page)
    if page:
        validator.check_page(validator.page)

    if not isinstance(doc, dict):
        validator.error("", "invalid_document", "The document must be an object")
        return validator.errors
    if _is_number(doc.get("version")) is False or doc.get("version") != 1:
        validator.error("version", "invalid_document", "version must be 1")
    blocks = doc.get("blocks")
    if not isinstance(blocks, list):
        validator.error("blocks", "invalid_document", "blocks must be a list")
        return validator.errors
    if _json_size(doc, MAX_BYTES) > MAX_BYTES:
        validator.error("", "too_long", "The document is over 512 KB")
        return validator.errors
    if _count_blocks(blocks, MAX_BLOCKS) > MAX_BLOCKS:
        validator.error("blocks", "too_many_blocks", f"A page holds at most {MAX_BLOCKS} blocks")
        return validator.errors

    for i, block in enumerate(blocks):
        validator.block(block, f"blocks[{i}]", 1, None)
    return validator.errors
