"""What a built page may hold that runs or loads code: a port of the site engine's ``script-forms.ts`` (the same left-to-right scan).

The Python server does not run the engine, but a client may upload a built site and the server must refuse every page that carries
script, event handlers, unsafe forms and the like exactly as the engine's scanner does.  This is a security control: it is meant to be at
least as strict as the engine, never looser.  The tokenizer is hand-written on purpose (no ``html.parser``): it must see what the
engine sees.  Case folding is ASCII only, white space is tab, line feed, form feed, carriage return and space, nothing is skipped
(comments, raw text, CDATA and ``<svg>`` content are scanned like any other text).

Where the engine uses a JavaScript regular expression with ``\\s`` (any Unicode white space) in a negated class (the character is
refused), the port refuses the union of the JavaScript and the Python white space; where it is a positive test, the exact JavaScript
set is used.

Public API: ``check_built_scripts(html, allowed, plan=None)``, ``scan_built(html, allowed, strict_addresses, plan)`` and
``check_block_markup(html)``.
"""

from __future__ import annotations

import re
from typing import Any, Iterable, Optional

# The address a theme or pack script is served from (``/<site>/assets/theme.<hash>.js`` or ``pack.<id>.<hash>.js``).
_ADDRESS = re.compile(r"(?:/[a-z0-9][a-z0-9-]{0,62}){0,3}/assets/(?:theme|pack\.[a-z][a-z0-9-]{1,39})\.[0-9a-f]{16,64}\.js")

_REFUSED_ELEMENTS = frozenset(
    [
        "base", "frame", "frameset", "object", "embed", "applet", "portal", "fencedframe", "xmp", "noembed", "noframes", "noscript", "plaintext",
        "handler", "set", "animate", "animatemotion", "animatetransform", "discard",
    ]
)
_URL_ATTRIBUTES = frozenset(
    [
        "href", "src", "srcset", "action", "formaction", "poster", "data", "cite", "background", "longdesc", "ping", "manifest", "codebase",
        "usemap", "icon", "dynsrc", "lowsrc", "xlink:href", "attributionsrc", "imagesrcset", "profile", "archive", "classid",
    ]
)
_REQUEST_ATTRIBUTES = frozenset(["attributionsrc", "ping", "imagesrcset"])
_FORM_OVERRIDES = frozenset(["formaction", "formenctype", "formmethod", "formtarget", "formnovalidate"])
_REFERRER_POLICIES = frozenset(["no-referrer", "same-origin", "strict-origin", "strict-origin-when-cross-origin"])
_NAMED = {"amp": "&", "lt": "<", "gt": ">", "quot": '"', "apos": "'"}

_WS = frozenset(" \t\n\f\r")
_ASCII_LETTERS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ")
_ASCII_DIGITS = frozenset("0123456789")
_HEX_LETTERS = frozenset("abcdefABCDEF")
_NAME_CHARS = _ASCII_LETTERS | _ASCII_DIGITS | frozenset("_:.-")
_LOWER = {c: c + 32 for c in range(65, 91)}

# JavaScript ``\s`` (as a character class body) and the extra characters Python's ``\s`` adds; negated classes refuse both.
_JS_WS_CLASS = "\t\n\x0b\x0c\r \xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
_JS_WS = frozenset("\t\n\x0b\x0c\r \xa0\u1680\u2028\u2029\u202f\u205f\u3000\ufeff") | frozenset(chr(c) for c in range(0x2000, 0x200B))
_ANY_WS_CLASS = _JS_WS_CLASS + "\x1c-\x1f\x85"

_FORM_ACTION_TEXT = re.compile("/(?![/\\\\])[^" + _ANY_WS_CLASS + "\x00-\x1f\x7f\\\\]*")
_EMBED = re.compile(r"https://(?:www\.youtube-nocookie\.com/embed/[A-Za-z0-9_-]{11}|player\.vimeo\.com/video/[0-9]{1,12})")
_BASIC_REF = re.compile(r"&(amp|lt|gt|quot|apos|#39);")
_BAD_AMP = re.compile(r"&(?!(?:amp|lt|gt|quot|apos|#39);)")
_BASIC_DECODE = {"amp": "&", "lt": "<", "gt": ">", "quot": '"', "apos": "'", "#39": "'"}
_REL_SPLIT = re.compile(r"[ \t\n\f\r]+")
_MARKER = re.compile(r"<!--/?qs:")


def lower(s: str) -> str:
    """ASCII case folding: ``A-Z`` become ``a-z``, nothing else changes."""
    return s.translate(_LOWER)


class Refusal(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class Attribute:
    __slots__ = ("name", "value")

    def __init__(self, name: str, value: Optional[str]) -> None:
        self.name = name
        self.value = value  # None: written without a value


class StartTag:
    __slots__ = ("name", "attributes", "slash", "end")

    def __init__(self, name: str, attributes: list, slash: bool, end: int) -> None:
        self.name = name
        self.attributes = attributes
        self.slash = slash
        self.end = end


def read_start_tag(html: str, i: int) -> StartTag:
    """Reads the start tag at ``i`` (a ``<`` and a letter).  Raises a Refusal for what cannot be read."""
    n = len(html)
    j = i + 1
    while j < n and html[j] not in _WS and html[j] != "/" and html[j] != ">":
        j += 1
    name = lower(html[i + 1 : j])
    attributes: list = []
    slash = False
    while True:
        while j < n and html[j] in _WS:
            j += 1
        if j >= n:
            raise Refusal("markup_not_allowed", "The tag <" + name[:30] + " is never closed.")
        c = html[j]
        if c == ">":
            return StartTag(name, attributes, slash, j + 1)
        if c == "/":
            slash = True
            j += 1
            continue
        start = j
        if not (c in _ASCII_LETTERS or c == "_" or c == ":"):
            raise Refusal("markup_not_allowed", "An attribute of <" + name[:30] + "> has a name that is not plain.")
        j += 1
        while j < n and html[j] in _NAME_CHARS:
            j += 1
        if j < n and html[j] not in _WS and html[j] != "/" and html[j] != ">" and html[j] != "=":
            raise Refusal("markup_not_allowed", "An attribute of <" + name[:30] + "> has a name that is not plain.")
        attr = lower(html[start:j])
        k = j
        while k < n and html[k] in _WS:
            k += 1
        if k >= n or html[k] != "=":
            attributes.append(Attribute(attr, None))
            continue
        k += 1
        while k < n and html[k] in _WS:
            k += 1
        q = html[k] if k < n else ""
        if q == '"' or q == "'":
            close = html.find(q, k + 1)
            if close == -1:
                raise Refusal("markup_not_allowed", "The tag <" + name[:30] + " is never closed.")
            value = html[k + 1 : close]
            j = close + 1
        else:
            m = k
            while m < n and html[m] not in _WS and html[m] != ">":
                if html[m] in "\"'=`":
                    raise Refusal("markup_not_allowed", "An attribute value of <" + name[:30] + " has a quote or = in it and is not quoted.")
                m += 1
            if m == k:
                raise Refusal("markup_not_allowed", "An attribute of <" + name[:30] + " has no value after the =.")
            value = html[k:m]
            j = m
        if "<" in value:
            raise Refusal("markup_not_allowed", "An attribute value of <" + name[:30] + " holds a < (the engine writes &lt;).")
        attributes.append(Attribute(attr, value))


def address_of(value: str) -> str:
    """The value of a URL attribute as a browser sees the address: references decoded, characters up to U+0020 and U+007F removed, lower case."""
    out = []
    i = 0
    n = len(value)
    while i < n:
        c = value[i]
        if c != "&":
            out.append(c)
            i += 1
            continue
        nxt = value[i + 1] if i + 1 < n else ""
        if nxt == "#":
            hex_ = i + 2 < n and value[i + 2] in "xX"
            j = i + (3 if hex_ else 2)
            frm = j
            while j < n and (value[j] in _ASCII_DIGITS or (hex_ and value[j] in _HEX_LETTERS)):
                j += 1
            if j == frm:
                out.append("&")
                i += 1
                continue
            digits = value[frm:j].lstrip("0")
            # a very long run of digits is far above U+10FFFF (and Python limits the length of an int conversion)
            cp = 0 if digits == "" else (0x110000 if len(digits) > 8 else int(digits, 16 if hex_ else 10))
            out.append("\ufffd" if cp == 0 or cp > 0x10FFFF or 0xD800 <= cp <= 0xDFFF else chr(cp))
            i = j + 1 if j < n and value[j] == ";" else j
        elif nxt != "" and nxt in _ASCII_LETTERS:
            j = i + 1
            while j < n and (value[j] in _ASCII_LETTERS or value[j] in _ASCII_DIGITS):
                j += 1
            name = value[i + 1 : j]
            if j < n and value[j] == ";" and name in _NAMED:
                out.append(_NAMED[name])
                i = j + 1
            else:
                raise Refusal(
                    "script_not_allowed",
                    "An address holds the character reference &" + name[:20] + ", which the check cannot read: write it plainly.",
                )
        else:
            out.append("&")
            i += 1
    plain = "".join(ch for ch in out if ord(ch) > 0x20 and ord(ch) != 0x7F)
    return lower(plain)


def _check_address(value: str, tag: str, attr: str) -> None:
    a = address_of(value)
    picture = tag in ("img", "source") and attr in ("src", "srcset")
    if a.startswith("javascript:") or a.startswith("vbscript:") or (a.startswith("data:") and not (picture and a.startswith("data:image/"))):
        raise Refusal("script_not_allowed", "An address runs script or is a page of its own (javascript:, vbscript:, data:).")


def decode_basic(v: str) -> str:
    """A value as the engine wrote it: the five basic references decoded."""
    return _BASIC_REF.sub(lambda m: _BASIC_DECODE[m.group(1)], v)


def _form_action_ok(v: str) -> bool:
    return _BAD_AMP.search(v) is None and _FORM_ACTION_TEXT.fullmatch(decode_basic(v)) is not None


def _get(tag: StartTag, name: str) -> Any:
    """The value of the first attribute ``name``: a string, None (no value) or ``_MISSING``."""
    for a in tag.attributes:
        if a.name == name:
            return a.value
    return _MISSING


_MISSING = object()


def _check_tag(tag: StartTag, form_targets: Optional[frozenset]) -> None:
    if tag.name == "iframe":
        src = _get(tag, "src")
        if not isinstance(src, str) or _EMBED.fullmatch(src) is None:
            raise Refusal("markup_not_allowed", "An <iframe> is only allowed for the embed of a YouTube or Vimeo video (the video block).")
    if tag.name in _REFUSED_ELEMENTS:
        raise Refusal("markup_not_allowed", "The element <" + tag.name + "> is not allowed in a built page.")
    for a in tag.attributes:
        if a.name.startswith("on"):
            raise Refusal("script_not_allowed", "The attribute " + a.name + " is an event handler.")
        if a.name == "srcdoc":
            raise Refusal("markup_not_allowed", "The attribute srcdoc is not allowed.")
        if a.name in _REQUEST_ATTRIBUTES:
            raise Refusal("markup_not_allowed", "The attribute " + a.name + " makes the browser send a request to any address and is not allowed.")
        if a.name == "referrerpolicy" and lower(a.value if a.value is not None else "") not in _REFERRER_POLICIES:
            raise Refusal(
                "markup_not_allowed",
                "referrerpolicy may only narrow what the browser sends (no-referrer, same-origin, strict-origin, strict-origin-when-cross-origin).",
            )
        if a.name == "crossorigin" and a.value is not None and a.value != "" and lower(a.value) != "anonymous":
            raise Refusal("markup_not_allowed", "crossorigin may only be empty or anonymous.")
        if a.name in _URL_ATTRIBUTES and a.value is not None:
            if a.name == "srcset":
                part = ""
                for ch in a.value + ",":
                    if ch == "," or ch in _WS:
                        if part != "":
                            _check_address(part, tag.name, a.name)
                            part = ""
                    else:
                        part += ch
            else:
                _check_address(a.value, tag.name, a.name)
    for a in tag.attributes:
        if a.name in _FORM_OVERRIDES:
            raise Refusal("markup_not_allowed", "The attribute " + a.name + " changes where or how a form posts and is not allowed in a built page.")
    if tag.name == "form":
        for a in tag.attributes:
            if a.name == "enctype" or a.name == "target":
                raise Refusal("markup_not_allowed", "The attribute " + a.name + " of a <form> is not allowed in a built page.")
        action = _get(tag, "action")
        if not isinstance(action, str) or not _form_action_ok(action) or _get(tag, "method") != "post":
            raise Refusal(
                "markup_not_allowed",
                'A <form> must have method="post" and an action that is a path of this server (one leading /, no backslash, no white space).',
            )
        if form_targets is not None and decode_basic(action) not in form_targets:
            raise Refusal("markup_not_allowed", "A <form> may only post to a form or an action of this site.")
    if tag.name == "meta" and any(a.name == "http-equiv" for a in tag.attributes):
        raise Refusal("markup_not_allowed", "<meta http-equiv> is not allowed in a built page.")
    if tag.name == "link":
        rel_v = _get(tag, "rel")
        rel = _REL_SPLIT.split(lower(rel_v if isinstance(rel_v, str) else ""))
        as_v = _get(tag, "as")
        if "import" in rel or "modulepreload" in rel or ("preload" in rel and lower(as_v if isinstance(as_v, str) else "") == "script"):
            raise Refusal("markup_not_allowed", "A <link> that loads a script or an import is not allowed in a built page.")


def _counts(items: Iterable[str]) -> dict:
    m: dict = {}
    for t in items:
        m[t] = m.get(t, 0) + 1
    return m


def _planned_address(tag: StartTag) -> str:
    chosen = None
    for a in tag.attributes:
        if a.name == "data-src":
            chosen = a
            break
    if chosen is None:
        for a in tag.attributes:
            if a.name == "src":
                chosen = a
                break
    return decode_basic(chosen.value if chosen is not None and chosen.value is not None else "")


def _head_end(html: str) -> int:
    """The index of the first ``</head`` followed by white space, ``/`` or ``>`` (any ASCII case), or -1."""
    i = html.find("</")
    while i != -1:
        if lower(html[i + 2 : i + 6]) == "head" and (i + 6 >= len(html) or html[i + 6] in _WS or html[i + 6] == "/" or html[i + 6] == ">"):
            return i
        i = html.find("</", i + 2)
    return -1


def _plan_list(plan: dict, key: str) -> list:
    v = plan.get(key)
    return list(v) if isinstance(v, (list, tuple)) else []


def check_built_scripts(html: str, allowed: Iterable[str], plan: Optional[dict] = None) -> dict:
    """Checks a built page.  ``allowed``: the addresses of the scripts of the version.  ``plan``: what the site plans for this page
    (``{"head": [...], "bodyEnd": [...], "forms": [...]}``, see ``built_plan.site_built_plan``); without it (``None``) the page may hold
    no script of the site's own list and no form.  Returns ``{"ok", "code", "message", "scripts"}`` (code and message only when not ok)."""
    return scan_built(html, allowed, True, {"head": [], "bodyEnd": [], "forms": []} if plan is None else plan)


def scan_built(html: str, allowed: Iterable[str], strict_addresses: bool, plan: Optional[dict]) -> dict:
    """The same scan; ``strict_addresses`` False lets the allowed addresses be any; ``plan`` None (a block, not a page) checks no form
    target and allows no site script."""
    addresses = set(allowed)
    if strict_addresses:
        for a in addresses:
            if not isinstance(a, str) or _ADDRESS.fullmatch(a) is None:
                return {"ok": False, "code": "invalid_script_address", "message": str(a) + " is not the address of a theme or pack script.", "scripts": []}
    planned = plan if plan is not None else {}
    head_list = _plan_list(planned, "head")
    body_list = _plan_list(planned, "bodyEnd")
    form_targets = None if plan is None else frozenset(_plan_list(planned, "forms"))
    in_head = _counts(head_list)
    in_body = _counts(body_list)
    head_end_at = _head_end(html) if len(head_list) + len(body_list) > 0 else -1
    scripts: list = []
    try:
        i = html.find("<")
        while i != -1:
            c = html[i + 1] if i + 1 < len(html) else ""
            if c != "" and c in _ASCII_LETTERS:
                tag = read_start_tag(html, i)
                _check_tag(tag, form_targets)
                took = False
                if tag.name == "script":
                    # a tag of the site's own list: byte for byte one of the plan, once, in its placement
                    raw = html[i : tag.end + 9]
                    lst = in_head if (head_end_at != -1 and i < head_end_at) else in_body
                    left = lst.get(raw, 0)
                    if left > 0 and ((i > head_end_at) if lst is in_body else True):
                        lst[raw] = left - 1
                        scripts.append(_planned_address(tag))
                        took = True
                if took:
                    i = html.find("<", tag.end + 9)
                elif tag.name == "script":
                    src = [a for a in tag.attributes if a.name == "src"]
                    defer = [a for a in tag.attributes if a.name == "defer"]
                    ok = (
                        not tag.slash
                        and len(src) == 1
                        and src[0].value is not None
                        and src[0].value in addresses
                        and len(defer) == 1
                        and (defer[0].value is None or defer[0].value == "")
                        and len(tag.attributes) == len(src) + len(defer)
                        and lower(html[tag.end : tag.end + 9]) == "</script>"
                    )
                    if not ok:
                        raise Refusal(
                            "script_not_allowed",
                            "The page holds a script that is not a linked script of its theme or plugins, or a tag of the site's own scripts exactly as the engine writes it for this page.",
                        )
                    scripts.append(src[0].value)
                    i = html.find("<", tag.end + 9)
                else:
                    i = html.find("<", tag.end)
            elif c == "/" and i + 2 < len(html) and html[i + 2] in _ASCII_LETTERS:
                j = i + 2
                while j < len(html) and html[j] not in _WS and html[j] != "/" and html[j] != ">":
                    j += 1
                if lower(html[i + 2 : j]) == "script":
                    raise Refusal("script_not_allowed", "The page holds a script that is not a linked script of its theme or plugins.")
                i = html.find("<", i + 2)
            else:
                i = html.find("<", i + 1)
    except Refusal as e:
        return {"ok": False, "code": e.code, "message": e.message, "scripts": scripts}
    return {"ok": True, "scripts": scripts}


# ---------------------------------------------------------------- block markup

_VOID = frozenset(["area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"])
_OPTIONAL_END = frozenset(["p", "li", "dt", "dd", "tr", "td", "th", "thead", "tbody", "tfoot", "option", "optgroup", "colgroup", "caption", "rt", "rp"])
_TEXT_ELEMENTS = frozenset(["textarea", "title"])
_FORMATTING = frozenset(["a", "b", "big", "code", "em", "font", "i", "nobr", "s", "small", "strike", "strong", "tt", "u"])
_CLOSES_P = frozenset(
    [
        "address", "article", "aside", "blockquote", "center", "details", "dialog", "dir", "div", "dl", "fieldset", "figcaption", "figure", "footer",
        "header", "hgroup", "main", "menu", "nav", "ol", "p", "search", "section", "summary", "ul", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "listing",
        "form", "plaintext", "table", "xmp", "hr", "li", "dd", "dt",
    ]
)
_SCOPE_BOUNDARY = frozenset(["applet", "caption", "html", "table", "td", "th", "marquee", "object", "template", "button"])
_SPECIAL = frozenset(
    [
        "address", "applet", "area", "article", "aside", "base", "basefont", "bgsound", "blockquote", "body", "br", "button", "caption", "center", "col",
        "colgroup", "dd", "details", "dir", "div", "dl", "dt", "embed", "fieldset", "figcaption", "figure", "footer", "form", "frame", "frameset", "h1",
        "h2", "h3", "h4", "h5", "h6", "head", "header", "hgroup", "hr", "html", "iframe", "img", "input", "keygen", "li", "link", "listing", "main",
        "marquee", "menu", "meta", "nav", "noembed", "noframes", "noscript", "object", "ol", "p", "param", "plaintext", "pre", "script", "search",
        "section", "select", "source", "style", "summary", "table", "tbody", "td", "template", "textarea", "tfoot", "th", "thead", "title", "tr", "track",
        "ul", "wbr", "xmp",
    ]
)
TABLE_CONTEXT = {
    "table": frozenset(["caption", "colgroup", "thead", "tbody", "tfoot"]),
    "thead": frozenset(["tr"]),
    "tbody": frozenset(["tr"]),
    "tfoot": frozenset(["tr"]),
    "tr": frozenset(["td", "th"]),
    "colgroup": frozenset(["col"]),
}
_NEEDS_PARENT = {
    "caption": ("table",),
    "colgroup": ("table",),
    "thead": ("table",),
    "tbody": ("table",),
    "tfoot": ("table",),
    "tr": ("thead", "tbody", "tfoot"),
    "td": ("tr",),
    "th": ("tr",),
    "col": ("colgroup",),
    "optgroup": ("select",),
    "option": ("select", "optgroup", "datalist"),
}
_PARSER_SPECIAL = frozenset(
    ["html", "head", "body", "frame", "frameset", "image", "isindex", "keygen", "math", "noscript", "template", "plaintext", "xmp", "noembed", "noframes", "style", "rb", "rtc"]
)
_BREAKOUT = frozenset(
    [
        "b", "big", "blockquote", "body", "br", "center", "code", "dd", "div", "dl", "dt", "em", "embed", "h1", "h2", "h3", "h4", "h5", "h6", "head", "hr",
        "i", "img", "li", "listing", "menu", "meta", "nobr", "ol", "p", "pre", "ruby", "s", "small", "span", "strong", "strike", "sub", "sup", "table", "tt",
        "u", "ul", "var", "font",
    ]
)
_INTEGRATION_POINTS = frozenset(["foreignobject", "desc", "title"])
_HEADINGS = frozenset(["h1", "h2", "h3", "h4", "h5", "h6"])
# In JavaScript an element named like a property of Object.prototype is found in the engine's lookup tables (and makes it throw): refuse it.
_PROTOTYPE_NAMES = frozenset(["constructor", "__proto__"])


def _is_table_context(top: str) -> bool:
    return top in TABLE_CONTEXT or top in _PROTOTYPE_NAMES


def parser_problem(name: str, stack: list, svg_open: int) -> Optional[str]:
    """The problem with a start tag at this place of the stack (the HTML parser would close, move, ignore or rename something), or None."""
    if svg_open > 0:
        if name in _BREAKOUT or name in _INTEGRATION_POINTS:
            return "<" + name + "> inside <svg> leaves the svg for a browser"
        return None
    top = stack[-1] if stack else ""
    if name in _PROTOTYPE_NAMES or top in _PROTOTYPE_NAMES:
        return "<" + name + "> is not an element the check can read"
    if name in _PARSER_SPECIAL:
        return "<" + name + "> is rewritten or dropped by the HTML parser"
    allowed = TABLE_CONTEXT.get(top)
    if allowed is not None and name not in allowed:
        return "<" + name + "> inside <" + top + "> is moved out of the table by the HTML parser"
    needs = _NEEDS_PARENT.get(name)
    if needs is not None and top not in needs:
        return "<" + name + "> needs " + " or ".join("<" + x + ">" for x in needs) + " as its parent, not <" + (top or "div") + ">: the HTML parser would drop or move it"
    if top == "select" or top == "optgroup":
        if name != "option" and not (name == "optgroup" and top == "select"):
            return "<" + name + "> inside <" + top + "> is dropped by the HTML parser"
    elif top == "option" and name != "option":
        return "<" + name + "> inside <option> is dropped by the HTML parser"
    if name in _CLOSES_P:
        for s in range(len(stack) - 1, -1, -1):
            if stack[s] == "p":
                return "<" + name + "> closes the <p> it is in (the HTML parser ends a paragraph there)"
            if stack[s] in _SCOPE_BOUNDARY:
                break
    if name in ("li", "dd", "dt"):
        for s in range(len(stack) - 1, -1, -1):
            e = stack[s]
            if (e == "li") if name == "li" else (e == "dd" or e == "dt"):
                return "<" + name + "> closes the open <" + e + "> the HTML parser finds above it, through any <div>"
            if e in _SPECIAL and e != "address" and e != "div" and e != "p":
                break
    if name in ("button", "a", "form", "nobr") and name in stack:
        return "<" + name + "> inside <" + name + ">: the HTML parser closes the first one"
    if name in _HEADINGS and top in _HEADINGS:
        return "<" + name + "> inside <" + top + ">: the HTML parser closes the first heading"
    return None


def _has_non_ws(s: str) -> bool:
    for ch in s:
        if ch not in _WS:
            return True
    return False


def _find_text_close(html: str, name: str, frm: int) -> int:
    """The index of the first ``</name`` (ASCII case-insensitive) after ``frm`` that is followed by white space (JavaScript ``\\s``), ``/`` or ``>``, or -1."""
    folded = lower(html)
    needle = "</" + name
    at = folded.find(needle, frm)
    while at != -1:
        nxt = at + len(needle)
        if nxt < len(html) and (html[nxt] in _JS_WS or html[nxt] == "/" or html[nxt] == ">"):
            return at
        at = folded.find(needle, at + 1)
    return -1


def check_block_markup(html: str) -> Optional[str]:
    """The output of one own block, ``<div ...>...</div>``, re-read with the tokenizer of ``check_built_scripts`` and the tree rules of the
    HTML parser: it must be one balanced element (the wrapper the engine wrote, closed once, at the very end) that a browser builds as it
    is written, with no comment but the engine's ``<!--qs:...-->`` markers.  Returns the problem, or None."""
    stack: list = []
    svg_open = 0
    i = html.find("<")
    first = True
    pos = 0
    n = len(html)
    try:
        while i != -1:
            top = stack[-1] if stack else ""
            if _is_table_context(top) and _has_non_ws(html[pos:i]):
                return "text inside <" + top + "> is moved out of the table by the HTML parser"
            c = html[i + 1] if i + 1 < n else ""
            if first and not (c == "d" and html.startswith("<div", i) and i + 4 < n and (html[i + 4] in _JS_WS or html[i + 4] in ">/")):
                return "the output does not start with the wrapper <div>"
            if c != "" and c in _ASCII_LETTERS:
                tag = read_start_tag(html, i)
                problem = parser_problem(tag.name, stack, svg_open)
                if problem is not None:
                    return problem
                pos = tag.end
                if tag.name not in _VOID or svg_open > 0:
                    if tag.slash:
                        if svg_open == 0 and tag.name != "svg":
                            return "<" + tag.name + "/> is not a self-closing element"
                    else:
                        stack.append(tag.name)
                        if tag.name == "svg":
                            svg_open += 1
                    first = False
                    if tag.name in _TEXT_ELEMENTS and svg_open == 0 and not tag.slash:
                        close = _find_text_close(html, tag.name, tag.end)
                        if close == -1:
                            return "<" + tag.name + "> is never closed"
                        i = html.find("<", close)
                        pos = n if i == -1 else i
                        continue
                first = False
                i = html.find("<", tag.end)
            elif c == "/" and i + 2 < n and html[i + 2] in _ASCII_LETTERS:
                j = i + 2
                while j < n and html[j] not in _WS and html[j] != "/" and html[j] != ">":
                    j += 1
                name = lower(html[i + 2 : j])
                while j < n and html[j] in _WS:
                    j += 1
                if j >= n or html[j] != ">":
                    return "the end tag </" + name[:30] + " is malformed"
                at = -1
                for s in range(len(stack) - 1, -1, -1):
                    if stack[s] == name:
                        at = s
                        break
                if at == -1:
                    return "</" + name[:30] + "> closes nothing the block opened"
                if name in _FORMATTING and at != len(stack) - 1 and svg_open == 0:
                    return "</" + name + "> closes <" + stack[-1] + "> first: the HTML parser rebuilds mis-nested formatting elements"
                removed = stack[at:]
                del stack[at:]
                svg_open -= sum(1 for x in removed if x == "svg")
                for skipped in removed[1:]:
                    if skipped not in _OPTIONAL_END:
                        return "<" + skipped + "> is not closed before </" + name + ">"
                if len(stack) == 0 and html[j + 1 :] != "":
                    return "the wrapper <div> is closed before the end of the output"
                pos = j + 1
                i = html.find("<", j + 1)
            elif c == "!":
                m = _MARKER.match(html[i : i + 12])
                close = html.find("-->", i + 4) if m else -1
                if close == -1:
                    return "a comment that is not an engine marker (or is never closed)"
                pos = close + 3
                i = html.find("<", close + 3)
            elif c == "?":
                return "a processing instruction"
            else:
                i = html.find("<", i + 1)
    except Refusal as e:
        return e.message
    if first:
        return "the output does not start with the wrapper <div>"
    return None if len(stack) == 0 else "<" + stack[0] + "> is never closed"
