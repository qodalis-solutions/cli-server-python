"""Pure helpers of applying a theme to a site (the Node plugin's ``theme-apply.ts``; the rules are in "Themes rules" of its CHOICES.md): the tokens a
theme and a scheme give, the demo menus of a theme's parts mapped to the site's own, the package paths and page links of a theme's pages mapped to the
site's media and pages, and the reserved addresses (the prefixes the server answers itself).

A document is a dict ``{"blocks": [...]}``; a block is ``{"id", "type", "settings"?, "style"?, "children"?}``.  Nothing here touches a store."""

from __future__ import annotations

import copy
import re
from typing import Any, Callable, Mapping, Optional

from .inputs import js_trim
from .theme_package import package_media_alt

Json = dict[str, Any]

PACKAGE_PATH = re.compile(r"assets/[a-z0-9._/-]+", re.ASCII)


def _utf16_key(text: str) -> bytes:
    return text.encode("utf-16-be", "surrogatepass")


def tokens_of(manifest: Mapping[str, Any], scheme_id: Optional[str]) -> Json:
    """The tokens of a theme with a scheme on top: the scheme's colours replace the colours one by one, any other key it names replaces the theme's."""
    base = copy.deepcopy(manifest.get("tokens") or {})
    scheme = next((s for s in (manifest.get("schemes") or []) if s.get("id") == scheme_id), None) if scheme_id else None
    for key, value in ((scheme or {}).get("tokens") or {}).items():
        current = base.get(key)
        if key in ("colors", "darkColors"):
            base[key] = {**(current if isinstance(current, dict) else {}), **(value if isinstance(value, dict) else {})}
        else:
            base[key] = copy.deepcopy(value)
    return base


def keep_site_own(nxt: Json, site: Json, used_palette: Any) -> Json:
    """Keeps what the site has of its own in the tokens a theme brings: the fonts it uploaded, and the palette colours its pages still use (appended when
    the theme has not got them).  Returns ``{"tokens", "keptColours"}``."""
    out = copy.deepcopy(nxt)
    fonts = site.get("fonts")
    own = fonts.get("custom") if isinstance(fonts, dict) else None
    if isinstance(own, list) and own:
        out["fonts"] = {**(out.get("fonts") or {}), "custom": copy.deepcopy(own)}
    palette = out["palette"] if isinstance(out.get("palette"), list) else []
    have = {c.get("id") for c in palette}
    kept: list[str] = []
    for colour in site.get("palette") or []:
        if colour.get("id") in used_palette and colour.get("id") not in have:
            palette.append(copy.deepcopy(colour))
            kept.append(colour["id"])
    if kept:
        out["palette"] = palette
    return {"tokens": out, "keptColours": sorted(kept, key=_utf16_key)}


def walk(blocks: Optional[list], visit: Callable[[Json], Optional[Json]]) -> list:
    """The blocks mapped by ``visit`` (``None`` drops a block), children included."""
    out: list = []
    for b in blocks or []:
        mapped = visit(b)
        if mapped is None:
            continue
        children = mapped.get("children")
        out.append({**mapped, "children": walk(children, visit)} if isinstance(children, list) else mapped)
    return out


def map_menus(doc: Json, menus: Mapping[str, Optional[str]]) -> Json:
    """The demo menus of a theme part (``header`` and ``footer``) become the site's own menus; a menu block whose menu the site has not got is left out.
    Returns ``{"document", "dropped"}``."""
    dropped = 0

    def visit(b: Json) -> Optional[Json]:
        nonlocal dropped
        if b.get("type") != "menu":
            return b
        settings = b.get("settings") if isinstance(b.get("settings"), dict) else {}
        wanted = settings.get("menu")
        menu_id = menus.get("header") if wanted == "header" else menus.get("footer") if wanted == "footer" else None
        if not menu_id:
            dropped += 1
            return None
        return {**b, "settings": {**settings, "menu": menu_id}}

    blocks = walk(copy.deepcopy(doc.get("blocks")), visit)
    return {"document": {**doc, "blocks": blocks}, "dropped": dropped}


def _is_path(x: Any) -> bool:
    return isinstance(x, str) and PACKAGE_PATH.fullmatch(x) is not None


def package_paths_of(doc: Json) -> dict[str, Optional[str]]:
    """The package paths (``assets/x.svg``) a page document of a theme names in its settings and background images, each with the alt text the package
    declares for it (``imageAlt`` next to the field): a string (``""`` = decorative) or ``None`` when the package says nothing."""
    out: dict[str, Optional[str]] = {}

    def visit_object(values: Json) -> None:
        for name, value in values.items():
            if _is_path(value):
                if value not in out:
                    out[value] = package_media_alt(values, name)
            elif isinstance(value, list):
                for row in value:
                    if isinstance(row, dict):
                        visit_object(row)

    def visit(b: Json) -> Json:
        visit_object(b.get("settings") if isinstance(b.get("settings"), dict) else {})
        style = b.get("style") if isinstance(b.get("style"), dict) else {}
        for block_set in style.values():
            if isinstance(block_set, dict) and _is_path(block_set.get("backgroundImage")):
                path = block_set["backgroundImage"]
                if path not in out:
                    out[path] = None
        return b

    walk(copy.deepcopy(doc.get("blocks")), visit)
    return out


def warning(code: str, message: str, params: Optional[Json] = None) -> Json:
    """A warning of an apply, an add, a create or an export: a stable ``code``, the English ``message`` and the values it names (``params``), so a client can translate it."""
    return {"code": code, "message": message, "params": params or {}}


#: The first path segments the server always answers under (the API, the sockets, the Console, the plugin's assets); the server's own list of mounts
#: (``server.mounts``) is added to them.  A site page or link cannot live there.
RESERVED_ADDRESS_SEGMENTS = ("api", "ws", "qd", "assets")

_ROOT = re.compile(r"[/\\](?![/\\])")
_SINGLE_SLASH = re.compile(r"/(?!/)")
_QUERY_OR_FRAGMENT = re.compile(r"[?#].*", re.S)
_BAD_ESCAPE = re.compile(r"%(?![0-9A-Fa-f]{2})")
_DOT_ESCAPES = re.compile(r"(?:%2e|\.)+", re.I | re.A)
_HAS_DOT_ESCAPE = re.compile(r"%2e", re.I | re.A)


def _decode_uri_component(raw: str) -> Optional[str]:
    """``decodeURIComponent``: ``None`` where it throws (a malformed escape, or bytes that are not UTF-8)."""
    if _BAD_ESCAPE.search(raw):
        return None
    from urllib.parse import unquote

    try:
        return unquote(raw, encoding="utf-8", errors="strict")
    except UnicodeDecodeError:
        return None


def first_segment(path: str) -> Optional[str]:
    """The first segment of a path as a browser would reach it: the address is cut at ``?`` or ``#``, backslashes read as slashes, percent escapes decoded
    once, ``.`` and ``..`` resolved and slashes collapsed, then lower-cased.  ``None`` for an address that is not a root path, or whose segments still hold
    a dot segment after the decode (``%252e``)."""
    if not _ROOT.match(path):
        return None
    raw = _QUERY_OR_FRAGMENT.sub("", path, count=1).replace("\\", "/")
    decoded = _decode_uri_component(raw)
    if decoded is None:
        return None
    out: list[str] = []
    for part in decoded.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if out:
                out.pop()
        else:
            out.append(part)
    # a dot segment hidden under a second layer of escapes is not resolved here: refuse it as reserved
    if any(_DOT_ESCAPES.fullmatch(p) and _HAS_DOT_ESCAPE.search(p) for p in out):
        return None
    return out[0].lower() if out else ""


def is_reserved_address(path: str, extra: Any = ()) -> bool:
    """Whether a path of this server (``/api/...``) is under a reserved prefix.  Query and fragment are ignored; only paths that start with a single ``/`` count."""
    trimmed = js_trim(path)
    first = first_segment(trimmed)
    # an address that still holds a dot segment after one decode, or does not decode, is refused too: a browser would resolve it somewhere else
    if first is None:
        return _SINGLE_SLASH.match(trimmed) is not None
    return first in RESERVED_ADDRESS_SEGMENTS or first in extra


def reserved_targets(value: Any, found: Optional[list] = None, extra: Any = ()) -> list[str]:
    """The link targets (``{"type": "url", "url": "/api/x"}``) anywhere in a JSON value that point under a reserved prefix of the server."""
    if found is None:
        found = []
    if isinstance(value, list):
        for x in value:
            reserved_targets(x, found, extra)
    elif isinstance(value, dict):
        if value.get("type") == "url" and isinstance(value.get("url"), str) and is_reserved_address(value["url"], extra):
            found.append(value["url"])
        for x in value.values():
            reserved_targets(x, found, extra)
    return found


def has_open_form(doc: Json) -> bool:
    """Whether a document has a form block that names no form (a page of a theme cannot know the forms of the site that will use it)."""
    open_form = False

    def visit(b: Json) -> Json:
        nonlocal open_form
        settings = b.get("settings") if isinstance(b.get("settings"), dict) else {}
        if b.get("type") == "form" and not settings.get("form"):
            open_form = True
        return b

    walk(copy.deepcopy(doc.get("blocks")), visit)
    return open_form


def remap_document(doc: Json, media: Mapping[str, str], pages: Mapping[str, str], form_id: Optional[str] = None) -> Json:
    """Replaces package paths and the page ids of links in a document: ``media`` maps a path to a media id, ``pages`` a theme page id to the site's page id
    (a link to another page becomes ``#``)."""

    def map_value(value: Any) -> Any:
        # a picture of the package that was not brought into the site (its type is not a site's) is left empty
        if isinstance(value, str):
            return media.get(value) or "" if PACKAGE_PATH.fullmatch(value) else value
        if isinstance(value, list):
            return [map_value(x) for x in value]
        if isinstance(value, dict):
            if value.get("type") == "page" and isinstance(value.get("pageId"), str):
                page_id = pages.get(value["pageId"])
                return {**value, "pageId": page_id} if page_id else {"type": "url", "url": "#"}
            return {k: map_value(x) for k, x in value.items()}
        return value

    def visit(b: Json) -> Json:
        out = dict(b)
        settings = map_value(b.get("settings")) if "settings" in b else None
        if b.get("type") == "form" and form_id and not (settings or {}).get("form"):
            settings = {**(settings or {}), "form": form_id}
        if "settings" in b or settings is not None:
            out["settings"] = settings
        if b.get("style"):
            out["style"] = map_value(b["style"])
        return out

    return {**doc, "blocks": walk(copy.deepcopy(doc.get("blocks")), visit)}
