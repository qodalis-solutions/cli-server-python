"""A site as a theme package (the Node plugin's ``theme-export.ts``; spec "Exporting a site as a theme"): the tokens as edited, the default header and footer,
the pages and shared sections chosen, the pictures they use (into ``assets/``), and from the theme the site is on its stylesheets, scripts, block styles, own
blocks and files, so the copy keeps working alone.  Forms, menu items, submissions, rows of collections, redirects and addresses are not part of it: a theme is
a look, not a backup.  Pure: the service reads the site and installs the result.

Differences from the Node file, on purpose: a page of the input may carry ``sourceId`` (the id the page has in the site); a page link to it is mapped to the
exported page (Node maps by the exported id only, so every link of a document, which names a site page id, became ``#``)."""

from __future__ import annotations

import copy
import json
import re
import struct
import unicodedata
import zlib
from typing import Any, Optional

from .theme_apply import warning

Json = dict[str, Any]

IMAGE_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif", "image/avif": "avif", "image/svg+xml": "svg"}
#: What a package of the site's own making does not keep of the theme it started from.
DROPPED = [re.compile(r"theme\.json\Z"), re.compile(r"package\.json\Z"), re.compile(r"parts/"), re.compile(r"pages/"), re.compile(r"sections/"),
           re.compile(r"README\.md\Z"), re.compile(r"screenshots/(?!cover\.)")]
COVERS = ("screenshots/cover.png", "screenshots/cover.jpg", "screenshots/cover.webp")
_CUSTOM_FONT = re.compile(r"custom:([^\n\r\u2028\u2029]+)")
_HEX_COLOUR = re.compile(r"#([0-9a-fA-F]{6})\Z")


def _js_truthy(value: Any) -> bool:
    """JavaScript truthiness (an empty list or object is truthy)."""
    if value is None or value is False:
        return False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value != 0 and value == value
    return value != ""


def _text(value: Any) -> bytes:
    return (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)


def _rgb(hex_colour: Any, fallback: tuple[int, int, int]) -> tuple[int, int, int]:
    m = _HEX_COLOUR.match(hex_colour) if isinstance(hex_colour, str) else None
    return (int(m.group(1)[0:2], 16), int(m.group(1)[2:4], 16), int(m.group(1)[4:6], 16)) if m else fallback


def cover_png(tokens: Json) -> bytes:
    """A 1600x1000 PNG in the colours of the theme (the background and a band of the primary colour): the cover when the site has none from a theme."""
    width, height = 1600, 1000
    colours = tokens.get("colors") if isinstance(tokens.get("colors"), dict) else {}
    background = _rgb(colours.get("background"), (255, 255, 255))
    surface = _rgb(colours.get("surface"), (238, 238, 238))
    primary = _rgb(colours.get("primary"), (30, 90, 160))
    rows = {c: b"\x00" + bytes(c) * width for c in (background, surface, primary)}
    raw = b"".join(rows[primary if y > height * 0.78 else surface if y > height * 0.55 else background] for y in range(height))
    head = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", head) + _chunk(b"IDAT", zlib.compress(raw, 9)) + _chunk(b"IEND", b"")


def _slug(value: str, maximum: int) -> str:
    s = unicodedata.normalize("NFKD", value)
    s = re.sub("[\u0300-\u036f]", "", s).lower()
    s = re.sub(r"[^a-z0-9]+", "-", s)
    s = re.sub(r"^-+|-+$", "", s)[:maximum]
    return re.sub(r"-+$", "", s)


def unique_ids(names: list[str], fallback: str, maximum: int = 40) -> list[str]:
    """``[a-z][a-z0-9-]`` ids of a list of names, unique (``about``, ``about-2``)."""
    seen: set[str] = set()
    out: list[str] = []
    for name in names:
        base = _slug(name, maximum - 3) or fallback
        found = base
        i = 2
        while found in seen:
            found = f"{base}-{i}"
            i += 1
        seen.add(found)
        out.append(found)
    return out


def build_export(inp: Json) -> Json:
    """``{files, warnings}`` of an export.  ``inp``: ``meta`` (``id, name, version, author, description``), ``engineRange``, ``tokens``, ``menus``
    (``header``, ``footer`` menu ids), ``current`` (``manifest`` and ``files`` of the theme the site is on), ``header`` / ``footer`` (``name``,
    ``document``), ``pages`` (``id, name, description, slug, seo, document``, and ``sourceId``), ``sections`` (``id, name, document``), ``media``
    (media id -> ``bytes, alt, fileName, contentType``), ``sharedParts`` (part id -> document), ``customFonts`` (font id -> woff2 bytes), ``licence``,
    ``catalog``.  Files are ``{path, content}`` with a ``str`` or ``bytes`` content."""
    warnings: list[Json] = []
    files: dict[str, Any] = {}
    meta = inp["meta"]
    current = inp.get("current")
    for f in (current or {}).get("files") or []:
        if not any(r.match(f["path"]) for r in DROPPED):
            files[f["path"]] = f["content"] if isinstance(f["content"], str) else bytes(f["content"])

    media_in: dict[str, Json] = inp.get("media") or {}
    asset_of: dict[str, str] = {}

    def bring_picture(media_id: str) -> Optional[str]:
        known = asset_of.get(media_id)
        if known:
            return known
        media = media_in.get(media_id)
        ext = IMAGE_EXTENSIONS.get(media["contentType"]) if media else None
        if not media or not ext:
            return None
        base = _slug(re.sub(r"\.[A-Za-z0-9]+\Z", "", media["fileName"]), 60) or "picture"
        path = f"assets/{base}.{ext}"
        i = 2
        while path in files:
            path = f"assets/{base}-{i}.{ext}"
            i += 1
        files[path] = media["bytes"]
        asset_of[media_id] = path
        return path

    by_type = {b["type"]: b for b in inp["catalog"]["blocks"]}
    # a link names the page by the id it has in the site (``sourceId``) and becomes the id of the exported page
    page_id_of = {p.get("sourceId", p["id"]): p["id"] for p in inp["pages"]}
    dropped = {"menus": 0, "shared": 0, "pictures": 0}
    state = {"inlined": 0, "counter": 0}

    def fresh_ids(blocks: list) -> list:
        """A copy of a block tree with new ids (a part used twice in one document would repeat them)."""
        out = []
        for b in blocks:
            state["counter"] += 1
            out.append({**b, "id": f"{str(b.get('id'))[:24]}-s{state['counter']}", **({"children": fresh_ids(b["children"])} if b.get("children") else {})})
        return out

    def settings_of(fields: list, values: Json) -> Json:
        """The settings of a block turned into a package's: pictures to paths (with their alt text next to them), page links to the exported pages, no form."""
        out = dict(values)
        for f in fields:
            name = f["name"]
            if name not in values:
                continue
            value = values[name]
            kind = f.get("type")
            if kind == "media":
                path = bring_picture(value) if isinstance(value, str) else None
                if path:
                    out[name] = path
                    out[f"{name}Alt"] = (media_in.get(value) or {}).get("alt") or ""
                else:
                    out.pop(name, None)
                    dropped["pictures"] += 1
            elif kind == "form":
                out.pop(name, None)
            elif kind == "link" and isinstance(value, dict) and value.get("type") == "page":
                mapped = page_id_of.get(str(value.get("pageId")))
                out[name] = {"type": "page", "pageId": mapped} if mapped else {"type": "url", "url": "#"}
            elif kind == "list" and isinstance(value, list):
                out[name] = [settings_of(f.get("itemFields") or [], row) if isinstance(row, dict) else row for row in value]
        return out

    # The own blocks of the theme the site was on are `<that id>:<name>`; in the copy they are `<new id>:<name>`
    old_prefix = f"{current['manifest']['id']}:" if current and current["manifest"]["id"] != meta["id"] else None

    def renamed(block_type: str) -> str:
        return f"{meta['id']}:{block_type[len(old_prefix):]}" if old_prefix and block_type.startswith(old_prefix) else block_type

    def convert(blocks: Optional[list], depth: int = 0) -> list:
        out: list = []
        for b in blocks or []:
            definition = by_type.get(b.get("type"))
            settings = dict(b.get("settings") or {})
            if b.get("type") == "menu":
                menu_id = settings.get("menu")
                menus = inp.get("menus") or {}
                name = "header" if menu_id and menu_id == menus.get("header") else "footer" if menu_id and menu_id == menus.get("footer") else None
                if not name:
                    dropped["menus"] += 1
                    continue
                settings["menu"] = name
            if b.get("type") == "shared":
                # a theme has no shared parts: the block is replaced by a copy of the part where it was used (two levels of shared inside shared at most)
                part = (inp.get("sharedParts") or {}).get(str(settings.get("part"))) if depth < 2 else None
                if not part:
                    dropped["shared"] += 1
                    continue
                state["inlined"] += 1
                out.extend(convert(fresh_ids(copy.deepcopy(part.get("blocks") or [])), depth + 1))
                continue
            style = copy.deepcopy(b["style"]) if b.get("style") else None
            for block_set in (style or {}).values():
                if isinstance(block_set, dict) and isinstance(block_set.get("backgroundImage"), str):
                    path = bring_picture(block_set["backgroundImage"])
                    if path:
                        block_set["backgroundImage"] = path
                    else:
                        del block_set["backgroundImage"]
            node = {**b, "type": renamed(b["type"]), "settings": settings_of(definition["fields"], settings) if definition else settings}
            if style:
                node["style"] = style
            if "children" in b and b["children"] is not None:
                node["children"] = convert(b["children"], depth)
            out.append(node)
        return out

    def document_of(doc: Json) -> Json:
        return {**doc, "blocks": convert(doc.get("blocks"))}

    # parts, pages, sections
    parts: list[str] = []
    defaults: Json = {}
    for kind in ("header", "footer"):
        part = inp.get(kind)
        if not part:
            continue
        files[f"parts/{kind}.json"] = json.dumps({"kind": kind, "name": part["name"], "document": document_of(part["document"])}, indent=2, ensure_ascii=False)
        parts.append(kind)
        defaults[kind] = kind
    for p in inp["pages"]:
        files[f"pages/{p['id']}.json"] = json.dumps({"name": p["name"], "description": p["description"], "slug": p["slug"], "seo": p["seo"],
                                                     "document": document_of(p["document"])}, indent=2, ensure_ascii=False)
        if p["slug"] == "/":
            defaults["home"] = p["id"]
    for s in inp["sections"]:
        files[f"sections/{s['id']}.json"] = json.dumps({"name": s["name"], "category": "Shared", "blocks": document_of(s["document"])["blocks"]}, indent=2, ensure_ascii=False)
    if dropped["menus"]:
        warnings.append(warning("menu_left_out", f"{dropped['menus']} menu block(s) of other menus than the site's header and footer menu were left out", {"count": dropped["menus"]}))
    if state["inlined"]:
        warnings.append(warning("shared_inlined", f"{state['inlined']} shared block(s) were replaced by a copy of their part (a theme has no shared parts)", {"count": state["inlined"]}))
    if dropped["shared"]:
        warnings.append(warning("shared_left_out", f"{dropped['shared']} shared block(s) were left out (the part is gone or nested too deeply)", {"count": dropped["shared"]}))
    if dropped["pictures"]:
        warnings.append(warning("picture_left_out", f"{dropped['pictures']} picture(s) were left out (a type a package does not take, or a file that is gone)", {"count": dropped["pictures"]}))

    # tokens: as edited.  A package keeps its fonts in `fonts`, not in `tokens.fonts.custom`: the site's own fonts the tokens use become `fonts/site-<id>.woff2`,
    # an `@font-face` in the manifest, and a stylesheet `css/site-fonts.css` that sets the body and heading family (a font the site has but does not use is left out)
    tokens = copy.deepcopy(inp["tokens"])
    fonts_token = tokens.get("fonts") if isinstance(tokens.get("fonts"), dict) else {}
    custom = fonts_token.get("custom") if isinstance(fonts_token.get("custom"), list) else []
    package_fonts: list[Json] = []
    families: dict[str, str] = {}
    custom_fonts: Json = inp.get("customFonts") or {}
    for key in ("fontBody", "fontHeading"):
        m = _CUSTOM_FONT.fullmatch(str(tokens.get(key)))
        font_id = m.group(1) if m else None
        font = next((f for f in custom if isinstance(f, dict) and f.get("id") == font_id), None)
        data = custom_fonts.get(font_id) if font_id else None
        if not font or not data:
            if font_id:
                warnings.append(warning("font_not_exported", f'the font "{font_id}" of the site is gone, its text uses a standard font', {"font": font_id}))
                tokens[key] = "humanist" if key == "fontBody" else "classic"
            continue
        path = f"fonts/site-{font['id']}.woff2"
        if path not in files:
            files[path] = bytes(data)
            weight = font.get("weight")
            package_fonts.append({"family": font["family"], "file": path, "weight": str(weight if weight is not None else 400), "style": "normal"})
            warnings.append(warning("font_included", f"This theme includes the font {font['family']}. Make sure its licence allows redistribution before you share the package.", {"font": font["family"]}))
            if inp.get("licence"):
                files[f"licenses/site-{font['id']}.txt"] = inp["licence"][:60000]
        families[key] = font["family"]
        tokens[key] = "humanist" if key == "fontBody" else "classic"
    font_css: Optional[str] = None
    if families:
        def quote(family: str) -> str:
            return '"' + family.replace('"', "").replace("\\", "") + '"'

        font_css = ":root {\n"
        if families.get("fontBody"):
            font_css += f"  --qs-font-body: {quote(families['fontBody'])}, system-ui, sans-serif;\n"
        if families.get("fontHeading"):
            font_css += f"  --qs-font-heading: {quote(families['fontHeading'])}, system-ui, sans-serif;\n"
        font_css += "}\n"
        files["css/site-fonts.css"] = font_css
    tokens.pop("fonts", None)

    cur = (current or {}).get("manifest") or {}
    manifest: Json = {
        "api": 1, "id": meta["id"], "name": meta["name"], "version": meta["version"], "author": meta["author"], "description": meta["description"],
    }
    if cur.get("license"):
        manifest["license"] = cur["license"]
    manifest["engine"] = inp["engineRange"]
    manifest["tokens"] = tokens
    if _js_truthy(cur.get("schemes")):
        manifest["schemes"] = cur["schemes"]
    if _js_truthy(cur.get("fonts")) or package_fonts:
        manifest["fonts"] = [*(cur.get("fonts") or []), *package_fonts]
    if _js_truthy(cur.get("css")) or font_css:
        manifest["css"] = [*(cur.get("css") or []), *(["css/site-fonts.css"] if font_css else [])]
    if _js_truthy(cur.get("js")):
        manifest["js"] = cur["js"]
    if _js_truthy(cur.get("blockStyles")):
        manifest["blockStyles"] = cur["blockStyles"]
    if _js_truthy(cur.get("blocks")):
        manifest["blocks"] = [{**b, "type": renamed(b["type"])} for b in cur["blocks"]]
    if parts:
        manifest["parts"] = parts
    if inp["pages"]:
        manifest["pages"] = [p["id"] for p in inp["pages"]]
    if inp["sections"]:
        manifest["sections"] = [s["id"] for s in inp["sections"]]
    if defaults:
        manifest["defaults"] = defaults
    files["theme.json"] = _text(manifest)
    files["package.json"] = _text({
        "name": f"site-theme-{meta['id']}", "version": meta["version"], "description": meta["description"], "keywords": ["qodalis-site-theme"],
        "qodalis": {"kind": "site-theme"}, "license": cur.get("license") if cur.get("license") is not None else "UNLICENSED",
    })
    if not any(p in files for p in COVERS):
        files["screenshots/cover.png"] = cover_png(inp["tokens"])
    return {"files": [{"path": path, "content": content} for path, content in files.items()], "warnings": warnings}
