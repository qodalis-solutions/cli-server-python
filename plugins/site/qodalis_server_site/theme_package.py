"""Reads and checks a theme package (the files of a folder, a ``.zip`` or an npm tarball, in memory) and a block pack: the engine's
``theme-package.ts``.  The checks are the contract of the three servers and the codes are stable.  Nothing is raised for a bad
package: it is ``errors``.  Python does not run the engine, so the result is the verdict and the data a server stores
(``manifest``, ``theme``), never a build.

A file is ``{"path": str, "content": bytes | str}``; an issue is ``{"path", "code", "message", "field"?, "line"?}``."""

from __future__ import annotations

import json
import re
from typing import Any, Optional

from .block_template import compile_template
from .css_check import process_css
from .documents import load_catalog, validate_document
from .svg_check import svg_problem
from .theme import contrast_ratio, validate_theme
from .theme_blocks import (JS_WS, MAX_BLOCKS_PER_PACKAGE, MAX_STYLES_PER_BLOCK, OWN_TYPE, STYLE_ID, catalog_for, is_number, sanitize_fields,
                           valid_class_name)

PACKED_BYTES = 20 * 1024 * 1024
UNPACKED_BYTES = 40 * 1024 * 1024
MAX_FILES = 400
FILE_BYTES = 5 * 1024 * 1024
TEXT_FILE_BYTES = 512 * 1024
MAX_CSS = 8
MAX_JS = 8
MAX_SCREENSHOTS = 9
PATH_LENGTH = 160
#: A README, a LICENSE or a licence text is at most this long.
DOC_BYTES = 64 * 1024

_SEMVER = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?", re.ASCII)
_THEME_ID = re.compile(r"[a-z][a-z0-9-]{1,39}", re.ASCII)
_FILE_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}", re.ASCII)
_IMAGE_EXT = "png|jpe?g|gif|webp|avif|svg|ico"
#: ``README.md``, ``LICENSE``, ``LICENSE.md`` and ``licenses/<name>.txt``: kept in the package, never built into a site.
_DOC_PATH = re.compile(r"(?:README\.md|LICENSE|LICENSE\.md|licenses/[A-Za-z0-9][A-Za-z0-9._-]{0,59}\.txt)", re.ASCII)
_PATH_RULES = [
    ("package", re.compile(r"package\.json", re.ASCII)),
    ("manifest", re.compile(r"theme\.json", re.ASCII)),
    ("screenshot", re.compile(r"screenshots/[a-z0-9._-]+\.(?:png|jpe?g|webp)", re.ASCII)),
    ("font", re.compile(r"fonts/[a-z0-9._-]+\.woff2", re.ASCII)),
    ("asset", re.compile(r"assets/(?:[a-z0-9._-]+/){0,3}[a-z0-9._-]+\.(?:" + _IMAGE_EXT + ")", re.ASCII)),
    ("css", re.compile(r"css/[a-z0-9._-]+\.css", re.ASCII)),
    ("js", re.compile(r"js/[a-z0-9._-]+\.js", re.ASCII)),
    ("block", re.compile(r"blocks/[a-z][a-z0-9-]{0,39}\.html", re.ASCII)),
    ("part", re.compile(r"parts/[a-z0-9][a-z0-9-]{0,63}\.json", re.ASCII)),
    ("page", re.compile(r"pages/[a-z0-9][a-z0-9-]{0,63}\.json", re.ASCII)),
    ("section", re.compile(r"sections/[a-z0-9][a-z0-9-]{0,63}\.json", re.ASCII)),
    ("doc", _DOC_PATH),
]
_TEXT_KINDS = frozenset(("package", "manifest", "css", "js", "block", "part", "page", "section", "doc"))
_CONTROL = re.compile("[\u0000-\u0008\u000b\u000e-\u001f\u007f]")
_PATH_CHARS = re.compile(r"[a-z0-9._/-]+", re.ASCII)
_HTTPS = re.compile(r"https://[^" + JS_WS + r"/?#]+(?:[/?#][^" + JS_WS + r"]*)?")
_ENGINE_RANGE = re.compile(r"[0-9A-Za-z.^~<>=| *-]+", re.ASCII)
_PKG_NAME = re.compile(r"(?:@[a-z0-9~-][a-z0-9._~-]*/)?[a-z0-9~-][a-z0-9._~-]*", re.ASCII)
_FONT_FAMILY = re.compile(r"[A-Za-z0-9 ._-]{1,40}", re.ASCII)
_FONT_WEIGHT = re.compile(r"[1-9]00(?: [1-9]00)?", re.ASCII)
_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,62}", re.ASCII)
_COVER = re.compile(r"screenshots/cover\.(?:png|jpe?g|webp)", re.ASCII)
_BLOCK_TEMPLATE = re.compile(r"blocks/[a-z][a-z0-9-]{0,39}\.html", re.ASCII)
_PACK_ROUTE = re.compile(r"/[A-Za-z0-9._~/-]{0,200}", re.ASCII)
_MANIFEST_KEYS = frozenset(("api", "id", "name", "version", "author", "description", "license", "homepage", "demo", "engine", "tokens", "schemes",
                            "fonts", "css", "js", "blockStyles", "blocks", "parts", "pages", "sections", "defaults"))
MEDIA_ALT_SUFFIX = "Alt"
MEDIA_ALT_MAX = 300


def path_problem(path: Any) -> Optional[str]:
    """Why a package path is not allowed, or None."""
    if not isinstance(path, str) or path == "":
        return "The path is empty."
    if len(path) > PATH_LENGTH:
        return f"The path has more than {PATH_LENGTH} characters."
    if not _PATH_CHARS.fullmatch(path):
        return "A path has only a-z, 0-9, ., _, - and /."
    if path.startswith("/") or path.endswith("/") or "//" in path:
        return "A path is relative and has no empty part."
    if any(s in (".", "..") or s.startswith(".") for s in path.split("/")):
        return 'A path has no ".", ".." or hidden part.'
    return None


def kind_of(path: str) -> Optional[str]:
    for kind, rx in _PATH_RULES:
        if rx.fullmatch(path):
            return kind
    return None


def _magic(ext: str, b: bytes) -> Optional[bool]:
    n = len(b)
    if ext == "png":
        return n > 24 and b[:8] == b"\x89PNG\r\n\x1a\n"
    if ext == "jpg":
        return n > 4 and b[0] == 0xFF and b[1] == 0xD8 and b[2] == 0xFF
    if ext == "gif":
        return n > 6 and b[:4] == b"GIF8"
    if ext == "webp":
        return n > 30 and b[:4] == b"RIFF" and b[8:12] == b"WEBP"
    if ext == "avif":
        return n > 12 and b[4:8] == b"ftyp"
    if ext == "ico":
        return n > 6 and b[0] == 0 and b[1] == 0 and b[2] == 1 and b[3] == 0
    if ext == "woff2":
        return n > 4 and b[:4] == b"wOF2"
    return None


def image_size(b: bytes) -> Optional[dict]:
    """The width and height of a png, jpeg or webp image, or None."""
    n = len(b)
    if _magic("png", b):
        return {"width": int.from_bytes(b[16:20], "big"), "height": int.from_bytes(b[20:24], "big")}
    if _magic("jpg", b):
        p = 2
        while p + 9 < n:
            if b[p] != 0xFF:
                p += 1
                continue
            marker = b[p + 1]
            if marker == 0xFF:
                p += 1
                continue
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                return {"height": (b[p + 5] << 8) | b[p + 6], "width": (b[p + 7] << 8) | b[p + 8]}
            if marker == 0xD8 or 0xD0 <= marker <= 0xD7 or marker == 0x01:
                p += 2
                continue
            p += 2 + ((b[p + 2] << 8) | b[p + 3])
        return None
    if _magic("webp", b):
        tag = bytes(b[12:16]).decode("latin-1")
        if tag == "VP8 " and n > 30:
            return {"width": (b[26] | (b[27] << 8)) & 0x3FFF, "height": (b[28] | (b[29] << 8)) & 0x3FFF}
        if tag == "VP8L" and n > 25:
            return {"width": 1 + (b[21] | ((b[22] & 0x3F) << 8)), "height": 1 + ((b[22] >> 6) | (b[23] << 2) | ((b[24] & 0x0F) << 10))}
        if tag == "VP8X" and n > 30:
            return {"width": 1 + (b[24] | (b[25] << 8) | (b[26] << 16)), "height": 1 + (b[27] | (b[28] << 8) | (b[29] << 16))}
    return None


def _fold(p: str) -> str:
    """ASCII case folding only (``A``..``Z`` to ``a``..``z``): package paths are ASCII."""
    return "".join(chr(ord(c) + 32) if "A" <= c <= "Z" else c for c in p)


def tree_problems(paths: list) -> list:
    """``[(path, code, message)]`` for paths that name one file for a reader that folds ASCII case (``duplicate_path``, on the later path) or that sit
    below a path that is a file (``path_conflict``).  The whole list is checked, so the order does not matter (the engine's ``treeProblems``)."""
    out: list = []
    by_fold: dict = {}
    unique: list = []
    for p in paths:
        key = _fold(p)
        if key in by_fold:
            out.append((p, "duplicate_path", f"{p} and {by_fold[key]} are the same name when case is ignored."))
        else:
            by_fold[key] = p
            unique.append(p)
    for p in unique:
        parts = _fold(p).split("/")
        for i in range(1, len(parts)):
            head = "/".join(parts[:i])
            if head in by_fold:
                out.append((p, "path_conflict", f"{p} is inside {by_fold[head]}, which is a file."))
                break
    return out


class _Report:
    def __init__(self) -> None:
        self.errors: list = []
        self.warnings: list = []

    def err(self, path: str, code: str, message: str, field: Optional[str] = None, line: Optional[int] = None) -> None:
        self.errors.append(self._issue(path, code, message, field, line))

    def warn(self, path: str, code: str, message: str, field: Optional[str] = None, line: Optional[int] = None) -> None:
        self.warnings.append(self._issue(path, code, message, field, line))

    @staticmethod
    def _issue(path: str, code: str, message: str, field: Optional[str], line: Optional[int]) -> dict:
        issue: dict = {"path": path, "code": code, "message": message}
        if field is not None:
            issue["field"] = field
        if line is not None:
            issue["line"] = line
        return issue


def _decode(content: Any) -> Optional[str]:
    if isinstance(content, str):
        return content[1:] if content.startswith("\ufeff") else content
    try:
        text = bytes(content).decode("utf-8")
    except UnicodeDecodeError:
        return None
    # TextDecoder drops one byte order mark itself, then the engine drops one more
    if text.startswith("\ufeff"):
        text = text[1:]
    return text[1:] if text.startswith("\ufeff") else text


def _bytes_of(content: Any) -> int:
    return len(content.encode("utf-8", "surrogatepass")) if isinstance(content, str) else len(content)


def _is_content(content: Any) -> bool:
    return isinstance(content, (bytes, bytearray, memoryview, str))


def _js_string(v: Any) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, str):
        return v
    if isinstance(v, (int, float)):
        return json.dumps(v)
    if isinstance(v, list):
        return ",".join("" if x is None else _js_string(x) for x in v)
    return "[object Object]"


def _check_file_content(r: _Report, path: str, kind: str, content: Any) -> Optional[str]:
    """The checks every file of a package or pack gets: text is UTF-8 without control characters, an SVG passes the allow-list, a binary file
    has the magic bytes of its type.  Returns the text of a text file."""
    if kind in _TEXT_KINDS or (kind == "asset" and path.endswith(".svg")):
        t = _decode(content)
        if t is None:
            r.err(path, "invalid_encoding", "The file is not valid UTF-8 text.")
            return None
        if _CONTROL.search(t):
            r.err(path, "invalid_character", "The file holds a control character.")
            return None
        if kind == "asset":
            bad = svg_problem(t)
            if bad:
                r.err(path, "unsafe_svg", f"{bad}.")
        return t
    if isinstance(content, str):
        r.err(path, "invalid_file", "An image or a font is given as bytes.")
        return None
    ext = path[path.rfind(".") + 1:]
    ok = _magic("jpg" if ext == "jpeg" else ext, bytes(content))
    if ok is False:
        r.err(path, "invalid_file", f"The file is not a real {ext.upper()} file.")
    return None


def package_media_alt(values: Any, field: str) -> Optional[str]:
    """The alt text of a picture of a theme document: the setting ``<field>Alt`` next to the media field (``""`` marks a decorative picture);
    None when there is none or it is not valid."""
    v = values.get(field + MEDIA_ALT_SUFFIX) if isinstance(values, dict) else None
    return v if isinstance(v, str) and len(v) <= MEDIA_ALT_MAX and not _CONTROL.search(v) else None


def _text_binding(v: Any) -> Optional[str]:
    try:
        from .site_texts import text_binding
    except ImportError:  # pragma: no cover - the module is part of the same change set
        return None
    return text_binding(v)


def _check_document(r: _Report, path: str, field: str, doc: Any, cat: dict, page_ids: set, assets: set, part: Optional[str] = None) -> None:
    defs = {b["type"]: b for b in cat["blocks"]}
    for e in validate_document(doc, cat, None, {"part": part} if part else None):
        r.err(path, e["code"], e["message"], field=f"{field}.{e['path']}" if e.get("path") else field)
    blocks = doc.get("blocks") if isinstance(doc, dict) and isinstance(doc.get("blocks"), list) else []

    def check_media(value: Any, at: str) -> None:
        if isinstance(value, str) and value != "" and value not in assets:
            r.err(path, "unknown_media", f'The image "{value[:60]}" is not a file in assets/ of the package: images in a theme\'s documents are named by their package path.', field=at)

    def walk_fields(fields: list, values: dict, at: str) -> None:
        for f in fields:
            v = values.get(f["name"])
            t = f["type"]
            if t == "media":
                check_media(v, f"{at}.{f['name']}")
                if isinstance(v, str) and v != "" and v in assets:
                    alt_key = f["name"] + MEDIA_ALT_SUFFIX
                    if alt_key not in values:
                        r.warn(path, "missing_alt", f'The picture {v} has no alt text: write {alt_key} next to {f["name"]} (an empty text, "", marks the picture as decoration).', field=f"{at}.{alt_key}")
                    elif package_media_alt(values, f["name"]) is None:
                        r.err(path, "invalid_alt", f'{alt_key} is the alt text of the picture: text of at most {MEDIA_ALT_MAX} characters, without control characters ("" for a decoration).', field=f"{at}.{alt_key}")
            elif t == "link" and isinstance(v, dict) and v.get("type") == "page" and isinstance(v.get("pageId"), str) and v["pageId"] not in page_ids:
                r.err(path, "unknown_page", f'The link goes to the page "{v["pageId"]}", which is not a page of the package.', field=f"{at}.{f['name']}")
            elif t == "link" and isinstance(v, dict) and v.get("type") == "action" and ("actionId" in v or not isinstance(v.get("placeholder"), str)):
                r.err(path, "action_in_theme", 'A theme carries no action: a button that does something is { "type": "action", "placeholder": "<name>" } and stays disabled until the owner of a site binds an action to it.', field=f"{at}.{f['name']}")
            elif t in ("string", "text", "markdown") and _text_binding(v) is not None:
                r.err(path, "text_in_theme", "A theme carries no binding to a text of a site: it cannot know which texts a site has, and could publish one the owner kept for internal use. Write the text in the document.", field=f"{at}.{f['name']}")
            elif t == "list" and isinstance(v, list) and f.get("itemFields"):
                for i, item in enumerate(v):
                    if isinstance(item, dict):
                        walk_fields(f["itemFields"], item, f"{at}.{f['name']}[{i}]")

    def walk(items: list, at: str) -> None:
        for i, b in enumerate(items):
            if not isinstance(b, dict):
                continue
            here = f"{at}[{i}]"
            btype = b.get("type")
            d = defs.get(btype) if isinstance(btype, str) else None
            if d is None and isinstance(btype, str) and OWN_TYPE.fullmatch(btype):
                r.warn(path, "foreign_block", f"The block type {btype} is not provided by this package: a site without it shows a placeholder.", field=f"{here}.type")
            if d is not None and isinstance(b.get("settings"), dict):
                walk_fields(d["fields"], b["settings"], f"{here}.settings")
            style = b.get("style")
            if isinstance(style, dict) and isinstance(style.get("base"), dict):
                check_media(style["base"].get("backgroundImage"), f"{here}.style.base.backgroundImage")
            if isinstance(b.get("children"), list):
                walk(b["children"], f"{here}.children")

    walk(blocks, f"{field}.blocks")


_RELAXED_TYPES = ("form", "collection", "datafield", "menu", "part")


def _relaxed(cat: dict) -> dict:
    """Documents of a theme leave out what only a site can know: the form, collection, menu and part fields are not required."""
    def relax(f: dict) -> dict:
        if f["type"] in _RELAXED_TYPES:
            return {k: v for k, v in f.items() if k not in ("required", "requiredWhen")}
        if f.get("itemFields"):
            return {**f, "itemFields": [relax(x) for x in f["itemFields"]]}
        return f

    return {**cat, "blocks": [{**b, "fields": [relax(f) for f in b["fields"]]} for b in cat["blocks"]]}


def _check_contrast(r: _Report, tokens: dict, field: str) -> None:
    sets = [(f"{field}.colors", tokens.get("colors"))]
    if tokens.get("darkMode") != "off" or tokens.get("scheme") == "dark":
        sets.append((f"{field}.darkColors", tokens.get("darkColors")))
    for at, p in sets:
        for fg, bg in (("text", "background"), ("muted", "background"), ("primaryText", "primary")):
            if isinstance(p, dict) and isinstance(p.get(fg), str) and isinstance(p.get(bg), str) and contrast_ratio(p[fg], p[bg]) < 4.5:
                ratio = contrast_ratio(p[fg], p[bg])
                r.warn("theme.json", "low_contrast", f"{fg} on {bg} has a contrast of {ratio:.2f}:1; WCAG AA asks for 4.5:1.", field=f"{at}.{fg}")


def _text(o: dict, k: str, r: _Report, path: str, max_: int, required: bool = False, field: Optional[str] = None) -> Optional[str]:
    v = o.get(k)
    f = field if field is not None else k
    if v is None or v == "":
        if required:
            r.err(path, "required", f"{k} is required.", field=f)
        return None
    if not isinstance(v, str):
        r.err(path, "invalid_type", f"{k} must be text.", field=f)
        return None
    if len(v) > max_:
        r.err(path, "too_long", f"{k} has at most {max_} characters.", field=f)
        return None
    return v


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not valid JSON")


def _parse_json(text: str) -> Any:
    return json.loads(text, parse_constant=_reject_constant)


def read_theme_package(input_: Any, packed_size: Optional[int] = None) -> dict:
    """Reads and checks a theme package.  ``input_`` is the list of ``{path, content}`` files; ``packed_size`` the size of the archive they came
    from (20 MB at most).  Returns ``{manifest, errors, warnings, theme}``: ``manifest`` as written (None when ``theme.json`` is missing or not an
    object), ``theme`` (what a build takes: ``{id, version, css, js, files, blocks, blockStyles, fonts?}``) or None when there are errors."""
    r = _Report()

    def result(manifest: Optional[dict], theme: Optional[dict] = None) -> dict:
        return {"manifest": manifest, "errors": r.errors, "warnings": r.warnings, "theme": theme if not r.errors else None}

    if not isinstance(input_, list):
        r.err("", "invalid_package", "The package is not a list of files.")
        return result(None)
    if packed_size is not None and packed_size > PACKED_BYTES:
        r.err("", "package_too_large", "A package is at most 20 MB packed.")
    if len(input_) > MAX_FILES:
        r.err("", "too_many_files", f"A package has at most {MAX_FILES} files.")
        return result(None)

    # ---- the file list
    files: dict = {}
    total = 0
    for f in input_:
        path = f.get("path") if isinstance(f, dict) else None
        is_doc = isinstance(path, str) and _DOC_PATH.fullmatch(path) is not None
        bad = None if is_doc else path_problem(path)
        if bad:
            r.err(path[:80] if isinstance(path, str) else "", "invalid_path", bad)
            continue
        if path in files:
            r.err(path, "duplicate_path", "The package has this file twice.")
            continue
        kind = kind_of(path)
        if not kind:
            r.err(path, "unknown_file", "This file is not part of a theme package: only package.json, theme.json, screenshots/, fonts/, assets/, css/, js/, blocks/, parts/, pages/ and sections/ are allowed, besides README.md, LICENSE, LICENSE.md and licenses/*.txt.")
            continue
        content = f.get("content")
        if not _is_content(content):
            r.err(path, "invalid_package", "The content of a file is text or bytes.")
            continue
        size = _bytes_of(content)
        total += size
        limit = DOC_BYTES if kind == "doc" else TEXT_FILE_BYTES if kind in ("css", "js") else FILE_BYTES
        if size > limit:
            what = "README, LICENSE or licence text is at most 64 KB" if kind == "doc" else "stylesheet or script is at most 512 KB" if kind in ("css", "js") else "file is at most 5 MB"
            r.err(path, "file_too_large", f"A {what}.")
        files[path] = {"content": content, "kind": kind, "size": size}
    if total > UNPACKED_BYTES:
        r.err("", "package_too_large", "A package is at most 40 MB unpacked.")
    for path, code, message in tree_problems(list(files)):
        r.err(path, code, message)
        del files[path]

    def kinds(k: str) -> list:
        return sorted(p for p, v in files.items() if v["kind"] == k)

    if len(kinds("css")) > MAX_CSS:
        r.err("css", "too_many_css", f"A package has at most {MAX_CSS} stylesheets.")
    if len(kinds("js")) > MAX_JS:
        r.err("js", "too_many_js", f"A package has at most {MAX_JS} scripts.")

    # ---- text files, and what a binary file must look like
    texts: dict = {}
    for path in sorted(files):
        t = _check_file_content(r, path, files[path]["kind"], files[path]["content"])
        if t is not None:
            texts[path] = t

    # ---- package.json and theme.json
    def read_json(path: str) -> Optional[dict]:
        t = texts.get(path)
        if t is None:
            if path not in files:
                r.err(path, "missing_file", f"The package has no {path}.")
            return None
        try:
            v = _parse_json(t)
        except (ValueError, RecursionError) as e:
            r.err(path, "invalid_json", f"The file is not valid JSON: {str(e)[:120]}")
            return None
        if not isinstance(v, dict):
            r.err(path, "invalid_json", "The file must hold a JSON object.")
            return None
        return v

    pkg = read_json("package.json")
    m = read_json("theme.json")
    if pkg is not None:
        _text(pkg, "name", r, "package.json", 214, required=True)
        name = pkg.get("name")
        if isinstance(name, str) and not _PKG_NAME.fullmatch(name):
            r.err("package.json", "invalid_name", "The npm package name is not valid.", field="name")
        pv = pkg.get("version")
        if not isinstance(pv, str) or not _SEMVER.fullmatch(pv):
            r.err("package.json", "invalid_version", "version must be a semantic version (1.2.3).", field="version")
        q = pkg.get("qodalis")
        if not isinstance(q, dict) or q.get("kind") != "site-theme":
            r.err("package.json", "invalid_kind", 'package.json needs "qodalis": { "kind": "site-theme" }.', field="qodalis.kind")
        kw = pkg.get("keywords")
        if not isinstance(kw, list) or "qodalis-site-theme" not in kw:
            r.warn("package.json", "missing_keyword", 'Add the keyword "qodalis-site-theme" so the Plugin store finds the theme.', field="keywords")
    if m is None:
        if not any(p in files for p in ("screenshots/cover.png", "screenshots/cover.jpg", "screenshots/cover.webp")):
            r.err("screenshots/cover.png", "missing_cover", "A theme needs a cover screenshot (screenshots/cover.png, .jpg or .webp, 1600x1000).")
        return result(None)
    for k in m:
        if k not in _MANIFEST_KEYS:
            r.warn("theme.json", "unknown_key", f'"{k}" is not a field of theme.json and is ignored.', field=k)
    MJ = "theme.json"
    api = m.get("api")
    if not (is_number(api) and api == 1):
        if is_number(api) and api == int(api) and api > 1:
            r.err(MJ, "unsupported_api", f"This theme is written for site theme api {int(api)}; this engine reads api 1.", field="api")
        else:
            r.err(MJ, "invalid_api", "api must be 1.", field="api")
    id_ = _text(m, "id", r, MJ, 40, required=True)
    if id_ is not None and not _THEME_ID.fullmatch(id_):
        r.err(MJ, "invalid_id", "The theme id has 2 to 40 characters of a-z, 0-9 and -, and starts with a letter.", field="id")
    elif id_ == "base":
        r.err(MJ, "reserved_id", '"base" is the built-in theme and cannot be a package id.', field="id")
    _text(m, "name", r, MJ, 60, required=True)
    version = _text(m, "version", r, MJ, 64, required=True)
    if version is not None and not _SEMVER.fullmatch(version):
        r.err(MJ, "invalid_version", "version must be a semantic version (1.2.3).", field="version")
    elif version is not None and pkg is not None and isinstance(pkg.get("version"), str) and pkg["version"] != version:
        r.err(MJ, "version_mismatch", f"theme.json says {version} and package.json says {pkg['version']}.", field="version")
    _text(m, "author", r, MJ, 80, required=True)
    _text(m, "description", r, MJ, 500, required=True)
    _text(m, "license", r, MJ, 40)
    for k in ("homepage", "demo"):
        v = _text(m, k, r, MJ, 300)
        if v is not None and not _HTTPS.fullmatch(v):
            r.err(MJ, "invalid_url", f"{k} must be an https address.", field=k)
    engine = _text(m, "engine", r, MJ, 64, required=True)
    if engine is not None and not _ENGINE_RANGE.fullmatch(engine):
        r.err(MJ, "invalid_engine", "engine is a version range like ^3.1.0.", field="engine")

    # tokens and schemes
    tokens = m.get("tokens")
    if not isinstance(tokens, dict):
        r.err(MJ, "required", "tokens is required: the complete theme of the site builder.", field="tokens")
    else:
        for e in validate_theme(tokens):
            r.err(MJ, e["code"], e["message"], field=f"tokens.{e['path']}" if e.get("path") else "tokens")
        custom = tokens["fonts"].get("custom") if isinstance(tokens.get("fonts"), dict) else None
        if isinstance(custom, list) and len(custom) > 0:
            r.err(MJ, "invalid_tokens", 'A theme lists its fonts in "fonts", not in tokens.fonts.custom (those are media of a site).', field="tokens.fonts.custom")
        _check_contrast(r, tokens, "tokens")
    if "schemes" in m:
        raw = m["schemes"]
        if not isinstance(raw, list) or len(raw) > 12:
            r.err(MJ, "invalid_scheme", "schemes is a list of at most 12 colour variations.", field="schemes")
        else:
            seen: set = set()
            for i, s in enumerate(raw):
                at = f"schemes[{i}]"
                if (not isinstance(s, dict) or not isinstance(s.get("id"), str) or not STYLE_ID.fullmatch(s["id"]) or not isinstance(s.get("name"), str)
                        or s["name"] == "" or len(s["name"]) > 40 or not isinstance(s.get("tokens"), dict)):
                    r.err(MJ, "invalid_scheme", "A scheme is { id, name, tokens } (id a-z, 0-9, -).", field=at)
                elif s["id"] in seen:
                    r.err(MJ, "duplicate_id", f'The scheme id "{s["id"]}" is used twice.', field=f"{at}.id")
                else:
                    seen.add(s["id"])
                    if isinstance(tokens, dict):
                        merged = {**tokens, **s["tokens"]}
                        for e in validate_theme(merged):
                            r.err(MJ, e["code"], e["message"], field=f"{at}.tokens.{e['path']}" if e.get("path") else f"{at}.tokens")
                        _check_contrast(r, merged, f"{at}.tokens")

    # files named by the manifest
    def list_(k: str, kind: str, max_: int, dir_: str) -> list:
        if k not in m:
            return []
        v = m[k]
        if not isinstance(v, list) or len(v) > max_:
            r.err(MJ, "invalid_type", f"{k} is a list of at most {max_} paths.", field=k)
            return []
        out: list = []
        for i, p in enumerate(v):
            at = f"{k}[{i}]"
            if not isinstance(p, str) or (kind not in ("css", "js") and not _FILE_ID.fullmatch(p)):
                r.err(MJ, "invalid_path", f"{k} names files of {dir_}.", field=at)
            else:
                path = p if kind in ("css", "js") else f"{dir_}{p}.json"
                if path not in files:
                    r.err(MJ, "missing_file", f"{path} is not in the package.", field=at)
                elif files[path]["kind"] != kind:
                    r.err(MJ, "wrong_file_type", f"{path} is not a {kind} file.", field=at)
                elif path in out:
                    r.err(MJ, "duplicate_path", f"{path} is listed twice.", field=at)
                else:
                    out.append(path)
        return out

    css_files = list_("css", "css", MAX_CSS, "css/")
    js_files = list_("js", "js", MAX_JS, "js/")
    part_ids = list_("parts", "part", 40, "parts/")
    page_ids = list_("pages", "page", 60, "pages/")
    section_ids = list_("sections", "section", 80, "sections/")

    def id_of(p: str) -> str:
        return p[p.rfind("/") + 1:-5]

    for k, kind, listed in (("css", "css", css_files), ("js", "js", js_files), ("parts", "part", part_ids), ("pages", "page", page_ids), ("sections", "section", section_ids)):
        for p in kinds(kind):
            if p not in listed:
                r.warn(p, "unused_file", f'The file is not listed in "{k}" of theme.json and is not used.')

    # fonts
    fonts: list = []
    if "fonts" in m:
        raw = m["fonts"]
        if not isinstance(raw, list) or len(raw) > 16:
            r.err(MJ, "invalid_font", "fonts is a list of at most 16 fonts.", field="fonts")
        else:
            for i, f in enumerate(raw):
                at = f"fonts[{i}]"
                if (not isinstance(f, dict) or not isinstance(f.get("family"), str) or not _FONT_FAMILY.fullmatch(f["family"])
                        or not isinstance(f.get("weight"), str) or not _FONT_WEIGHT.fullmatch(f["weight"]) or f.get("style") not in ("normal", "italic")
                        or not isinstance(f.get("file"), str)):
                    r.err(MJ, "invalid_font", 'A font is { family (A-Z a-z 0-9 space . _ -), file, weight ("400" or "300 700"), style }.', field=at)
                elif f["file"] not in files or files[f["file"]]["kind"] != "font":
                    r.err(MJ, "missing_file", f"{f['file']} is not a font file (fonts/<name>.woff2) of the package.", field=f"{at}.file")
                else:
                    fonts.append({"family": f["family"], "file": f["file"], "weight": f["weight"], "style": f["style"]})
    asset_paths = set(kinds("asset"))

    # own blocks
    blocks: list = []
    block_types: set = set()
    if "blocks" in m:
        raw = m["blocks"]
        if not isinstance(raw, list) or len(raw) > MAX_BLOCKS_PER_PACKAGE:
            r.err(MJ, "invalid_block", f"blocks is a list of at most {MAX_BLOCKS_PER_PACKAGE} blocks.", field="blocks")
        else:
            for i, b in enumerate(raw):
                at = f"blocks[{i}]"
                if not isinstance(b, dict):
                    r.err(MJ, "invalid_block", "A block must be an object.", field=at)
                    continue
                type_ = b["type"] if isinstance(b.get("type"), str) else ""
                tm = OWN_TYPE.fullmatch(type_)
                if not tm or tm.group(1) != id_:
                    r.err(MJ, "invalid_block_type", f'A block type is "{id_ if id_ is not None else "<theme id>"}:<name>" (a-z, 0-9, -).', field=f"{at}.type")
                    continue
                if type_ in block_types:
                    r.err(MJ, "duplicate_block", f"The block type {type_} is used twice.", field=f"{at}.type")
                    continue
                block_types.add(type_)
                _text(b, "name", r, MJ, 60, required=True, field=f"{at}.name")
                _text(b, "category", r, MJ, 40, required=True, field=f"{at}.category")
                _text(b, "icon", r, MJ, 40, field=f"{at}.icon")
                _text(b, "description", r, MJ, 200, field=f"{at}.description")
                fields, issues = sanitize_fields(b.get("fields"), f"{at}.fields")
                for e in issues:
                    r.err(MJ, e["code"], e["message"], field=e["path"])
                template = b["template"] if isinstance(b.get("template"), str) else ""
                expected = f"blocks/{tm.group(2)}.html"
                if template != expected:
                    r.err(MJ, "invalid_template_path", f"The template of {type_} must be {expected}.", field=f"{at}.template")
                elif template not in files:
                    r.err(MJ, "missing_file", f"{template} is not in the package.", field=f"{at}.template")
                elif fields is not None:
                    src = texts.get(template)
                    if src is not None:
                        c = compile_template(src, fields, b.get("container") is True, lambda p: p in asset_paths)
                        for e in c["errors"]:
                            r.err(template, e["code"], e["message"], line=e.get("line"))
                        for e in c["warnings"]:
                            r.warn(template, e["code"], e["message"], line=e.get("line"))
                for k in ("container", "needsStorage"):
                    if k in b and not isinstance(b[k], bool):
                        r.err(MJ, "invalid_block", f"{k} must be true or false.", field=f"{at}.{k}")
                if fields is not None:
                    entry = {"type": type_, "name": _js_string(b.get("name")), "category": _js_string(b.get("category")), "template": template, "fields": fields}
                    if b.get("container") is True:
                        entry["container"] = True
                    if isinstance(b.get("icon"), str):
                        entry["icon"] = b["icon"]
                    if isinstance(b.get("description"), str):
                        entry["description"] = b["description"]
                    blocks.append(entry)
            for p in kinds("block"):
                if not any(b["template"] == p for b in blocks):
                    r.warn(p, "unused_file", "No block of theme.json uses this template.")
    else:
        for p in kinds("block"):
            r.warn(p, "unused_file", "No block of theme.json uses this template.")

    # block styles
    block_styles: dict = {}
    if "blockStyles" in m:
        raw = m["blockStyles"]
        if not isinstance(raw, dict):
            r.err(MJ, "invalid_block_style", "blockStyles maps a block type to a list of styles.", field="blockStyles")
        else:
            catalog_types = {b["type"] for b in load_catalog()["blocks"]}
            for type_ in sorted(raw):
                at = f"blockStyles.{type_}"
                lst = raw[type_]
                if type_ not in catalog_types and type_ not in block_types:
                    r.err(MJ, "unknown_block", f"{type_} is neither a block of the catalogue nor an own block of this theme.", field=at)
                elif not isinstance(lst, list) or len(lst) > MAX_STYLES_PER_BLOCK:
                    r.err(MJ, "invalid_block_style", f"A block has at most {MAX_STYLES_PER_BLOCK} styles.", field=at)
                else:
                    ids: set = set()
                    ok: list = []
                    for i, s in enumerate(lst):
                        if (not isinstance(s, dict) or not isinstance(s.get("id"), str) or not STYLE_ID.fullmatch(s["id"]) or not isinstance(s.get("name"), str)
                                or s["name"] == "" or len(s["name"]) > 40 or not valid_class_name(s.get("className"))):
                            r.err(MJ, "invalid_block_style", "A block style is { id (a-z, 0-9, -), name, className (one to four class names) }.", field=f"{at}[{i}]")
                        elif s["id"] in ids:
                            r.err(MJ, "duplicate_id", f'The style id "{s["id"]}" is used twice for {type_}.', field=f"{at}[{i}].id")
                        else:
                            ids.add(s["id"])
                            ok.append({"id": s["id"], "name": s["name"], "className": s["className"]})
                    block_styles[type_] = ok

    # stylesheets
    def resolve_for_check(p: str) -> Optional[str]:
        return f"/{p}" if p in files else None

    for p in css_files:
        t = texts.get(p)
        if t is not None:
            _, css_errors = process_css(t, "css", resolve_for_check)
            for e in css_errors:
                r.err(p, e["code"], e["message"], line=e.get("line"))

    # documents: parts, pages, sections
    cat = _relaxed(catalog_for({"id": id_ or "", "blocks": blocks, "blockStyles": block_styles}))
    page_id_set = {id_of(p) for p in page_ids}
    for p in part_ids:
        j = read_json(p)
        if j is None:
            continue
        kind = j.get("kind")
        if kind not in ("header", "footer", "shared"):
            r.err(p, "invalid_part", 'A part has "kind": "header", "footer" or "shared".', field="kind")
            continue
        _text(j, "name", r, p, 60, required=True)
        _check_document(r, p, "document", j.get("document"), cat, page_id_set, asset_paths, kind)
    for p in page_ids:
        j = read_json(p)
        if j is None:
            continue
        _text(j, "name", r, p, 80, required=True)
        _text(j, "description", r, p, 300)
        slug = j.get("slug")
        if not isinstance(slug, str) or not (slug == "/" or _SLUG.fullmatch(slug)):
            r.err(p, "invalid_slug", 'slug is "/" for the home page or a name of a-z, 0-9 and -.', field="slug")
        seo = j.get("seo")
        if "seo" in j and (not isinstance(seo, dict) or ("title" in seo and not isinstance(seo["title"], str)) or ("description" in seo and not isinstance(seo["description"], str))):
            r.err(p, "invalid_type", "seo is { title?, description? }.", field="seo")
        _check_document(r, p, "document", j.get("document"), cat, page_id_set, asset_paths)
    for p in section_ids:
        j = read_json(p)
        if j is None:
            continue
        _text(j, "name", r, p, 60, required=True)
        _text(j, "category", r, p, 40, required=True)
        _check_document(r, p, "blocks", {"version": 1, "blocks": j.get("blocks")}, cat, page_id_set, asset_paths)

    # defaults
    if "defaults" in m:
        defaults = m["defaults"]
        if not isinstance(defaults, dict):
            r.err(MJ, "invalid_type", "defaults is { header?, footer?, home? }.", field="defaults")
        else:
            for k in ("header", "footer", "home"):
                if k not in defaults:
                    continue
                v = defaults[k]
                at = f"defaults.{k}"
                if not isinstance(v, str):
                    r.err(MJ, "invalid_type", f"{k} names a {'page' if k == 'home' else 'part'} of the package.", field=at)
                elif (v not in page_id_set) if k == "home" else (f"parts/{v}.json" not in part_ids):
                    r.err(MJ, "unknown_page" if k == "home" else "unknown_part", f'"{v}" is not listed in {"pages" if k == "home" else "parts"}.', field=at)
                elif k != "home":
                    j = read_json(f"parts/{v}.json")
                    if j is not None and j.get("kind") != k:
                        r.err(MJ, "wrong_part_kind", f'The part "{v}" is not a {k}.', field=at)

    # screenshots
    shots = kinds("screenshot")
    cover = next((p for p in shots if _COVER.fullmatch(p)), None)
    if not cover:
        r.err("screenshots/cover.png", "missing_cover", "A theme needs a cover screenshot (screenshots/cover.png, .jpg or .webp, 1600x1000).")
    else:
        c = files[cover]["content"]
        size = None if isinstance(c, str) else image_size(bytes(c))
        if not size:
            r.err(cover, "invalid_file", "The size of the cover cannot be read.")
        elif size["width"] != 1600 or size["height"] != 1000:
            r.err(cover, "cover_size", f"The cover is {size['width']}x{size['height']}; it must be 1600x1000.")
    if len(shots) > MAX_SCREENSHOTS:
        r.err("screenshots", "too_many_screenshots", "A theme has a cover and at most 8 more screenshots.")

    if r.errors:
        return result(m)
    theme: dict = {
        "id": m["id"], "version": m["version"],
        "css": [texts[p] for p in css_files],
        "js": [{"path": p, "content": texts[p]} for p in js_files],
        "files": sorted(({"path": p, "content": texts.get(p, f["content"])} for p, f in files.items() if f["kind"] in ("asset", "font", "block")),
                        key=lambda x: x["path"]),
        "blocks": blocks, "blockStyles": block_styles,
    }
    if fonts:
        theme["fonts"] = fonts
    return result(m, theme)


def check_block_pack(pack: Any) -> dict:
    """Checks a block pack as a plugin registers it (``site.blocks``): the same rules as the blocks, stylesheets and scripts of a theme.
    Block types are ``<pack id>:<name>``; templates are ``blocks/<name>.html`` in ``files``.  Returns ``{errors, warnings}``."""
    r = _Report()

    def done() -> dict:
        return {"errors": r.errors, "warnings": r.warnings}

    if not isinstance(pack, dict) or not isinstance(pack.get("id"), str) or not _THEME_ID.fullmatch(pack["id"]):
        r.err("", "invalid_id", "The plugin id has 2 to 40 characters of a-z, 0-9 and -, and starts with a letter.", field="id")
        return done()
    name = pack.get("name")
    if not isinstance(name, str) or name == "" or len(name) > 60:
        r.err("", "invalid_type", "name is 1 to 60 characters.", field="name")
    files: dict = {}
    total = 0
    raw_files = pack.get("files")
    for f in raw_files if isinstance(raw_files, list) else []:
        bad = path_problem(f.get("path")) if isinstance(f, dict) else "The file is not an object."
        path = _js_string(f.get("path")) if isinstance(f, dict) else ""
        if bad or not _is_content(f.get("content")):
            r.err(path[:80], "invalid_path", bad or "The content of a file is text or bytes.")
        elif kind_of(path) not in ("asset", "font", "css", "js", "block"):
            r.err(path, "unknown_file", "A pack brings blocks/, css/, js/, assets/ and fonts/ files only.")
        elif path in files:
            r.err(path, "duplicate_path", "The pack has this file twice.")
        else:
            total += _bytes_of(f["content"])
            files[path] = f["content"]
            kind = kind_of(path)
            if _bytes_of(f["content"]) > (TEXT_FILE_BYTES if kind in ("css", "js") else FILE_BYTES):
                r.err(path, "file_too_large", "A stylesheet or script is at most 512 KB." if kind in ("css", "js") else "A file is at most 5 MB.")
            else:
                _check_file_content(r, path, kind, f["content"])
    for path, code, message in tree_problems(list(files)):
        r.err(path, code, message)
    if len(files) > MAX_FILES or total > UNPACKED_BYTES:
        r.err("", "package_too_large", "A pack has at most 400 files and 40 MB.")

    def text_of(path: str, max_: int) -> Optional[str]:
        c = files.get(path)
        t = _decode(c) if c is not None else None
        if t is None:
            r.err(path, "invalid_encoding" if path in files else "missing_file", "The file is not valid UTF-8 text." if path in files else f"The pack has no file {path}.")
        elif _bytes_of(t) > max_:
            r.err(path, "file_too_large", "A stylesheet or script is at most 512 KB.")
            return None
        return t

    for kind in ("css", "js"):
        lst = pack.get(kind)
        if kind in pack and lst is not None and (not isinstance(lst, list) or len(lst) > 8):
            r.err("", "invalid_type", f"{kind} is a list of at most 8 paths.", field=kind)
            continue
        for p in lst or []:
            if not isinstance(p, str) or (p in files and kind_of(p) != kind) or (p not in files and not any(e["path"] == p for e in r.errors)):
                r.err(_js_string(p), "wrong_file_type" if p in files else "missing_file", f"{_js_string(p)} is not a {kind} file of the pack.", field=kind)
                continue
            t = text_of(p, TEXT_FILE_BYTES)
            if t is not None and kind == "css":
                base = p[:p.rfind("/")]
                _, css_errors = process_css(t, base, lambda a: f"/{a}" if a in files else None)
                for e in css_errors:
                    r.err(p, e["code"], e["message"], line=e.get("line"))
    routes = pack.get("publicRoutes")
    if "publicRoutes" in pack and routes is not None and (not isinstance(routes, list) or len(routes) > 8
                                                          or any(not isinstance(x, str) or not _PACK_ROUTE.fullmatch(x) for x in routes)):
        r.err("", "invalid_route", "publicRoutes is a list of at most 8 paths of the plugin (/api/v1/qd/site/public/..., a-z, 0-9, . _ ~ - /).", field="publicRoutes")
    blocks = pack.get("blocks")
    if not isinstance(blocks, list) or len(blocks) > MAX_BLOCKS_PER_PACKAGE:
        r.err("", "invalid_block", f"blocks is a list of at most {MAX_BLOCKS_PER_PACKAGE} blocks.", field="blocks")
        return done()
    seen: set = set()
    for i, b in enumerate(blocks):
        at = f"blocks[{i}]"
        tm = OWN_TYPE.fullmatch(b["type"]) if isinstance(b, dict) and isinstance(b.get("type"), str) else None
        if not isinstance(b, dict) or not tm or tm.group(1) != pack["id"]:
            r.err("", "invalid_block_type", f'A block type is "{pack["id"]}:<name>" (a-z, 0-9, -).', field=f"{at}.type")
            continue
        if b["type"] in seen:
            r.err("", "duplicate_block", f"The block type {b['type']} is used twice.", field=f"{at}.type")
            continue
        seen.add(b["type"])
        if not isinstance(b.get("name"), str) or b["name"] == "" or not isinstance(b.get("category"), str) or b["category"] == "":
            r.err("", "required", "A block needs a name and a category.", field=at)
        for k in ("container", "needsStorage"):
            if k in b and not isinstance(b[k], bool):
                r.err("", "invalid_block", f"{k} must be true or false.", field=f"{at}.{k}")
        fields, issues = sanitize_fields(b.get("fields"), f"{at}.fields")
        for e in issues:
            r.err("", e["code"], e["message"], field=e["path"])
        template = b.get("template")
        if not isinstance(template, str) or not _BLOCK_TEMPLATE.fullmatch(template):
            r.err("", "invalid_template_path", "A template is blocks/<name>.html.", field=f"{at}.template")
        elif fields is not None:
            src = text_of(template, 64 * 1024)
            if src is not None:
                c = compile_template(src, fields, b.get("container") is True, lambda p: p in files and kind_of(p) == "asset")
                for e in c["errors"]:
                    r.err(template, e["code"], e["message"], line=e.get("line"))
                for e in c["warnings"]:
                    r.warn(template, e["code"], e["message"], line=e.get("line"))
    return done()
