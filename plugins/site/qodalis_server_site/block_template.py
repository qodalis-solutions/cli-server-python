"""Compile check of the block templates of a theme (``blocks/<name>.html``): a port of ``compileTemplate`` of the site engine
(``site-engine/src/block-template.ts``) without the rendering.  Python never renders a template; it only refuses the ones the engine
would refuse, with the same codes and lines, in the same order.  This is a security control: every limit and list of the engine is
kept as it is, and where JavaScript and Python differ the stricter reading is taken.

``compile_template(source, fields, container=False, has_file=None)`` returns ``{"template", "errors", "warnings"}``; ``template`` is
``None`` when there are errors, else ``{"usesChildren": bool, "assets": [paths]}``.  Errors and warnings are ``{code, message, line}``.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from typing import Any, Callable, Dict, List, Optional, Tuple

MAX_TEMPLATE_BYTES = 64 * 1024
MAX_NODES = 2000
MAX_NESTING = 6
MAX_EACH_NESTING = 3

PH = "\ue100"
CTRL = "\ue101"

# JavaScript's \s (and String.trim): not Python's (which has \x1c-\x1f and \x85, and lacks \ufeff).
JS_WS_CHARS = "\t\n\x0b\x0c\r \xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
_S = r"[\t\n\x0b\x0c\r \xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]"

_NAME = r"[A-Za-z][A-Za-z0-9_]{0,63}"
ASSET_PATH = re.compile(r"assets/[a-z0-9._/-]{1,150}\Z")
BAD_CHARS = re.compile("[\u0000-\u0008\u000b\u000e-\u001f\u007f\ue000\ue001\ue100\ue101]")
RE_IF = re.compile(r"#if" + _S + r"+(" + _NAME + r")\Z")
RE_IF_EQ = re.compile(
    r"#if" + _S + r"+\(" + _S + r"*eq" + _S + r"+(" + _NAME + r")" + _S + r"+(?:\"([^\"\\<>&\u0000-\u001f\u007f\ue000-\ue1ff{}]{0,64})\"|(-?[0-9]{1,9}(?:\.[0-9]{1,6})?))" + _S + r"*\)\Z"
)
RE_EACH = re.compile(r"#each" + _S + r"+(" + _NAME + r")\Z")
RE_HELPER = re.compile(r"(md|link|media|button)" + _S + r"+(" + _NAME + r")\Z")
RE_ALT = re.compile(r"media" + _S + r"+(" + _NAME + r")" + _S + r"+\"alt\"\Z")
RE_NAME = re.compile(_NAME + r"\Z")
RE_ASSET = re.compile(r"asset" + _S + r"+\"([^\"]*)\"\Z")


def _utf16_len(s: str) -> int:
    return len(s) + sum(1 for c in s if ord(c) > 0xFFFF)


def _line_at(s: str, pos: int) -> int:
    return 1 + s.count("\n", 0, min(pos, len(s)))


# ---------------------------------------------------------------- parser

def parse_template(source: str) -> Tuple[List[dict], List[dict]]:
    errors: List[dict] = []
    root: dict = {"kind": "root", "list": [], "inElse": False, "open": 0, "node": None}
    stack: List[dict] = [root]
    count = 0
    pos = 0
    line = 1

    def err(code: str, message: str, at: int) -> None:
        errors.append({"code": code, "message": message, "line": _line_at(source, at)})

    def push(node: dict) -> None:
        nonlocal count
        count += 1
        if count > MAX_NODES:
            if count == MAX_NODES + 1:
                err("template_too_complex", "A template has at most %d parts." % MAX_NODES, pos)
            return
        stack[-1]["list"].append(node)

    n = len(source)
    while pos < n and len(errors) < 30:
        start = source.find("{{", pos)
        text_end = n if start == -1 else start
        if text_end > pos:
            push({"t": "text", "text": source[pos:text_end], "line": line})
            line += source.count("\n", pos, text_end)
        if start == -1:
            break
        if source[start + 2: start + 3] == "{":
            err("template_raw_output", "Triple braces are not allowed: nothing is ever written without escaping.", start)
            close = source.find("}}", start + 3)
            pos = n if close == -1 else close + 2
            line += source.count("\n", start, pos)
            continue
        end = source.find("}}", start + 2)
        if end == -1:
            err("template_syntax", "A {{ is never closed.", start)
            break
        inner = source[start + 2: end]
        tag_line = line
        line = tag_line + source.count("\n", start, end + 2)
        pos = end + 2
        if "{{" in inner:
            err("template_syntax", "A {{ is never closed.", start)
            continue
        body = inner.strip(JS_WS_CHARS)
        m = None
        if body == "children":
            push({"t": "children", "line": tag_line})
        elif body == "@index":
            push({"t": "index", "line": tag_line})
        elif RE_IF.match(body):
            m = RE_IF.match(body)
            node = {"t": "if", "name": m.group(1), "ftype": "string", "has_eq": False, "eq": None, "then": [], "else": [], "line": tag_line}
            push(node)
            if len(stack) > MAX_NESTING:
                err("template_too_deep", "Blocks nest at most %d levels." % MAX_NESTING, start)
                continue
            stack.append({"kind": "if", "list": node["then"], "node": node, "inElse": False, "open": tag_line})
        elif _match_if_eq(body):
            m = _match_if_eq(body)
            node = {"t": "if", "name": m.group(1), "ftype": "string", "has_eq": True,
                    "eq": m.group(2) if m.group(2) is not None else float(m.group(3)),
                    "then": [], "else": [], "line": tag_line}
            push(node)
            if len(stack) > MAX_NESTING:
                err("template_too_deep", "Blocks nest at most %d levels." % MAX_NESTING, start)
                continue
            stack.append({"kind": "if", "list": node["then"], "node": node, "inElse": False, "open": tag_line})
        elif RE_EACH.match(body):
            m = RE_EACH.match(body)
            node = {"t": "each", "name": m.group(1), "body": [], "line": tag_line}
            push(node)
            if len(stack) > MAX_NESTING or sum(1 for f in stack if f["kind"] == "each") >= MAX_EACH_NESTING:
                err("template_too_deep", "Blocks nest at most %d levels and each at most %d." % (MAX_NESTING, MAX_EACH_NESTING), start)
                continue
            stack.append({"kind": "each", "list": node["body"], "node": node, "inElse": False, "open": tag_line})
        elif body == "else":
            f = stack[-1]
            if f["kind"] != "if" or f["inElse"]:
                err("template_unbalanced", "{{else}} belongs inside {{#if}} (once).", start)
            else:
                f["inElse"] = True
                f["list"] = f["node"]["else"]
        elif body == "/if" or body == "/each":
            f = stack[-1]
            if f["kind"] != body[1:]:
                err("template_unbalanced", "{{%s}} does not close the open block." % body, start)
            else:
                stack.pop()
        elif RE_HELPER.match(body):
            m = RE_HELPER.match(body)
            push({"t": "var", "name": m.group(2), "helper": m.group(1), "ftype": "string", "line": tag_line})
        elif RE_ALT.match(body):
            m = RE_ALT.match(body)
            push({"t": "var", "name": m.group(1), "helper": "alt", "ftype": "media", "line": tag_line})
        elif RE_ASSET.match(body):
            path = RE_ASSET.match(body).group(1)
            if not ASSET_PATH.match(path) or ".." in path or "//" in path:
                err("template_asset_path", '{{asset}} takes a path in assets/ of the package, like "assets/logo.svg" (a-z, 0-9, . _ / -).', start)
            else:
                push({"t": "asset", "path": path, "line": tag_line})
        elif RE_NAME.match(body):
            push({"t": "var", "name": body, "helper": "text", "ftype": "string", "line": tag_line})
        else:
            err("template_syntax", '"{{%s}}" is not part of the template language.' % body[:40], start)
    if len(stack) > 1 and len(errors) < 30:
        f = stack[-1]
        errors.append({"code": "template_unbalanced", "message": "{{#%s}} from line %d is never closed." % (f["kind"], f["open"]), "line": f["open"]})
    return root["list"], errors


def _match_if_eq(body: str):
    m = RE_IF_EQ.match(body)
    # the engine counts UTF-16 units: 64 of them at most (an astral character is two)
    if m and m.group(2) is not None and _utf16_len(m.group(2)) > 64:
        return None
    return m


# ---------------------------------------------------------------- checker (fields)

PLAIN_TYPES = ("string", "text", "markdown", "number", "select", "anchor", "anchorRef")
MD_TYPES = ("markdown", "text", "string")


def _find(fields: List[dict], name: str) -> Optional[dict]:
    for f in fields:
        if f.get("name") == name:
            return f
    return None


def _check_fields(nodes: List[dict], fields: List[dict], in_each: bool, has_file: Optional[Callable[[str], bool]], container: bool, out: dict) -> None:
    errors = out["errors"]
    for node in nodes:
        t = node["t"]
        if t == "var":
            f = _find(fields, node["name"])
            if f is None:
                errors.append({"code": "unknown_field", "message": 'The block has no field "%s".' % node["name"], "line": node["line"]})
                continue
            node["ftype"] = f.get("type")
            helper = node["helper"]
            if helper == "text":
                allowed: Tuple[str, ...] = PLAIN_TYPES
            elif helper == "md":
                allowed = MD_TYPES
            elif helper in ("link", "button"):
                allowed = ("link",)
            else:
                allowed = ("media",)
            if f.get("type") not in allowed:
                errors.append({"code": "wrong_field_type", "message": "{{%s}} needs a field of type %s, but %s is %s." % (node["name"], ", ".join(allowed), node["name"], f.get("type")), "line": node["line"]})
        elif t == "asset":
            out["assets"].add(node["path"])
            if has_file is not None and not has_file(node["path"]):
                errors.append({"code": "missing_file", "message": "The package has no file %s." % node["path"], "line": node["line"]})
        elif t == "children":
            out["children"] += 1
            if out["children"] > 1:
                errors.append({"code": "children_repeated", "message": "{{children}} can be used once in a template.", "line": node["line"]})
            if in_each:
                errors.append({"code": "children_in_each", "message": "{{children}} cannot be used inside {{#each}}.", "line": node["line"]})
            elif not container:
                errors.append({"code": "children_not_allowed", "message": 'The block is not a container: set "container": true to use {{children}}.', "line": node["line"]})
        elif t == "index":
            if not in_each:
                errors.append({"code": "index_outside_each", "message": "{{@index}} only exists inside {{#each}}.", "line": node["line"]})
        elif t == "if":
            f = _find(fields, node["name"])
            if f is None:
                errors.append({"code": "unknown_field", "message": 'The block has no field "%s".' % node["name"], "line": node["line"]})
            else:
                node["ftype"] = f.get("type")
                if node["has_eq"]:
                    ft = f.get("type")
                    textual = ft in ("select", "string", "text")
                    if not (textual or ft == "number"):
                        errors.append({"code": "wrong_field_type", "message": "(eq %s ...) compares a field of type select, string, text or number." % node["name"], "line": node["line"]})
                    elif isinstance(node["eq"], float) and not (ft == "number" or ft == "select"):
                        errors.append({"code": "wrong_field_type", "message": "(eq %s n) compares a number with a %s field: write the value in quotes." % (node["name"], ft), "line": node["line"]})
                    elif isinstance(node["eq"], str) and ft == "number":
                        errors.append({"code": "wrong_field_type", "message": "(eq %s \"text\") compares text with a number field: write the number without quotes." % node["name"], "line": node["line"]})
            _check_fields(node["then"], fields, in_each, has_file, container, out)
            _check_fields(node["else"], fields, in_each, has_file, container, out)
        elif t == "each":
            f = _find(fields, node["name"])
            if f is None:
                errors.append({"code": "unknown_field", "message": 'The block has no field "%s".' % node["name"], "line": node["line"]})
                _check_fields(node["body"], [], True, has_file, container, out)
            elif f.get("type") != "list":
                errors.append({"code": "wrong_field_type", "message": "{{#each %s}} needs a field of type list, but %s is %s." % (node["name"], node["name"], f.get("type")), "line": node["line"]})
            else:
                _check_fields(node["body"], f.get("itemFields") or [], True, has_file, container, out)


# ---------------------------------------------------------------- HTML rules

FORBIDDEN_ELEMENTS = frozenset([
    "script", "style", "iframe", "object", "embed", "base", "meta", "link", "form",
    "frame", "frameset", "applet", "param", "noscript", "noembed", "noframes", "xmp", "plaintext", "listing", "template", "portal", "fencedframe",
    "math", "animate", "animatemotion", "animatetransform", "set", "foreignobject", "html", "head", "body",
    "svg",
])
VOID_ELEMENTS = frozenset(["area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"])
OPTIONAL_END = frozenset(["p", "li", "dt", "dd", "tr", "td", "th", "thead", "tbody", "tfoot", "option", "optgroup", "colgroup", "caption", "rt", "rp"])
RCDATA = frozenset(["textarea", "title"])
URL_ATTRIBUTES = frozenset(["href", "src", "srcset", "action", "formaction", "poster", "data", "cite", "background", "longdesc", "ping", "manifest", "codebase", "usemap", "icon", "dynsrc", "lowsrc", "xlink:href", "attributionsrc", "imagesrcset", "profile", "archive", "classid"])
GLOBAL_ATTRIBUTES = frozenset(["class", "id", "title", "lang", "dir", "role", "tabindex", "hidden", "translate", "inert", "itemscope", "itemprop", "itemtype", "itemid", "itemref"])
ELEMENT_ATTRIBUTES: Dict[str, frozenset] = {
    "a": frozenset(["href", "target", "rel", "hreflang", "download", "type", "referrerpolicy"]),
    "area": frozenset(["href", "alt", "shape", "coords", "target", "rel", "download", "referrerpolicy"]),
    "map": frozenset(["name"]),
    "img": frozenset(["src", "srcset", "sizes", "alt", "width", "height", "loading", "decoding", "fetchpriority", "crossorigin", "referrerpolicy", "usemap", "ismap"]),
    "source": frozenset(["src", "srcset", "sizes", "media", "type", "width", "height"]),
    "video": frozenset(["src", "poster", "controls", "autoplay", "loop", "muted", "playsinline", "preload", "width", "height", "crossorigin"]),
    "audio": frozenset(["src", "controls", "autoplay", "loop", "muted", "preload", "crossorigin"]),
    "track": frozenset(["src", "kind", "srclang", "label", "default"]),
    "canvas": frozenset(["width", "height"]),
    "col": frozenset(["span"]),
    "colgroup": frozenset(["span"]),
    "td": frozenset(["colspan", "rowspan", "headers"]),
    "th": frozenset(["colspan", "rowspan", "headers", "scope", "abbr"]),
    "ol": frozenset(["start", "reversed", "type"]),
    "li": frozenset(["value"]),
    "blockquote": frozenset(["cite"]),
    "q": frozenset(["cite"]),
    "del": frozenset(["cite", "datetime"]),
    "ins": frozenset(["cite", "datetime"]),
    "time": frozenset(["datetime"]),
    "data": frozenset(["value"]),
    "details": frozenset(["open", "name"]),
    "dialog": frozenset(["open"]),
    "button": frozenset(["type", "disabled", "name", "value"]),
    "input": frozenset(["type", "name", "value", "placeholder", "required", "disabled", "checked", "min", "max", "step", "maxlength", "minlength", "pattern", "readonly", "autocomplete", "size", "multiple", "accept", "list"]),
    "label": frozenset(["for"]),
    "select": frozenset(["name", "multiple", "disabled", "required", "size"]),
    "option": frozenset(["value", "selected", "disabled", "label"]),
    "optgroup": frozenset(["label", "disabled"]),
    "textarea": frozenset(["name", "rows", "cols", "placeholder", "required", "disabled", "readonly", "maxlength", "minlength", "wrap"]),
    "fieldset": frozenset(["disabled", "name"]),
    "output": frozenset(["for", "name"]),
    "meter": frozenset(["value", "min", "max", "low", "high", "optimum"]),
    "progress": frozenset(["value", "max"]),
}
RESERVED_DOM_NAMES = frozenset(
    x.lower()
    for x in [
        "getElementById", "getElementsByClassName", "getElementsByName", "getElementsByTagName", "querySelector", "querySelectorAll", "createElement", "createTextNode", "createEvent", "cookie", "body", "head",
        "forms", "images", "links", "scripts", "all", "anchors", "embeds", "plugins", "applets", "documentElement", "defaultView", "currentScript", "readyState", "title", "URL", "domain", "referrer", "implementation",
        "activeElement", "styleSheets", "fonts", "write", "writeln", "open", "close", "addEventListener", "removeEventListener", "dispatchEvent", "designMode", "compatMode", "characterSet",
        "window", "self", "top", "parent", "frames", "opener", "location", "name", "document", "history", "navigator", "fetch", "localStorage", "sessionStorage", "postMessage", "setTimeout", "setInterval",
        "clearTimeout", "clearInterval", "XMLHttpRequest", "dataLayer", "matchMedia", "getComputedStyle", "requestAnimationFrame", "IntersectionObserver", "MutationObserver", "customElements", "crypto", "performance",
        "origin", "length", "status", "event", "console", "screen", "alert", "confirm", "prompt",
        "qs", "qd", "qodalis", "__qs", "__qd",
    ]
)
RESERVED_DOM_PREFIX = re.compile(r"(?:(?:qs|qd)[-_]|__)")
REFERRER_POLICIES = frozenset(["no-referrer", "same-origin", "strict-origin", "strict-origin-when-cross-origin"])
FORBIDDEN_ATTRIBUTES = frozenset(["style", "srcdoc", "formaction", "form", "formtarget", "formmethod", "formenctype", "formnovalidate", "enctype", "ping"])
DENIED_SCHEMES = frozenset(["javascript", "vbscript", "livescript", "mocha", "data", "blob", "file", "filesystem"])
LINK_SCHEMES = frozenset(["http", "https", "mailto", "tel"])
MAX_ELEMENT_DEPTH = 64
CHILDREN_PARENTS = frozenset(["div", "section", "article", "li", "td", "figure", "main", "aside", "header", "footer", "nav", "form", "fieldset", "details", "blockquote"])
BUTTON_BAD_ANCESTORS = frozenset(["a", "button", "label", "form"])
BUTTON_BAD_PARENTS = frozenset(["a", "label", "form", "dt", "figcaption", "legend", "address"])
MARKDOWN_BAD_PARENTS = frozenset(["p", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "menu", "dl", "table", "thead", "tbody", "tfoot", "tr", "colgroup", "select", "optgroup", "datalist", "option", "button", "summary", "caption"])
ROOT_NEEDS_PARENT = frozenset(["li", "dt", "dd", "tr", "td", "th", "thead", "tbody", "tfoot", "colgroup", "col", "caption", "option", "optgroup", "rt", "rp"])
ENTITIES = {
    "amp": "&", "AMP": "&", "lt": "<", "LT": "<", "gt": ">", "GT": ">", "quot": '"', "QUOT": '"', "apos": "'", "colon": ":", "Tab": "\t", "NewLine": "\n", "nbsp": "\u00a0", "lpar": "(", "rpar": ")", "sol": "/", "bsol": "\\", "num": "#",
    "semi": ";", "comma": ",", "period": ".", "excl": "!", "quest": "?", "equals": "=", "plus": "+", "percnt": "%", "lsqb": "[", "rsqb": "]", "lbrack": "[", "rbrack": "]", "lcub": "{", "rcub": "}", "lbrace": "{", "rbrace": "}",
}
ID_REFERENCES = frozenset(["for", "list", "headers", "itemref", "usemap", "aria-labelledby", "aria-describedby", "aria-controls", "aria-owns", "aria-activedescendant", "aria-details", "aria-errormessage", "aria-flowto"])

# the HTML parser model of script-forms.ts used by the content model checks
CLOSES_P = frozenset([
    "address", "article", "aside", "blockquote", "center", "details", "dialog", "dir", "div", "dl", "fieldset", "figcaption", "figure", "footer", "header", "hgroup", "main", "menu", "nav", "ol",
    "p", "search", "section", "summary", "ul", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "listing", "form", "plaintext", "table", "xmp", "hr", "li", "dd", "dt",
])
SCOPE_BOUNDARY = frozenset(["applet", "caption", "html", "table", "td", "th", "marquee", "object", "template", "button"])
SPECIAL = frozenset([
    "address", "applet", "area", "article", "aside", "base", "basefont", "bgsound", "blockquote", "body", "br", "button", "caption", "center", "col", "colgroup", "dd", "details", "dir", "div", "dl", "dt",
    "embed", "fieldset", "figcaption", "figure", "footer", "form", "frame", "frameset", "h1", "h2", "h3", "h4", "h5", "h6", "head", "header", "hgroup", "hr", "html", "iframe", "img", "input", "keygen",
    "li", "link", "listing", "main", "marquee", "menu", "meta", "nav", "noembed", "noframes", "noscript", "object", "ol", "p", "param", "plaintext", "pre", "script", "search", "section", "select",
    "source", "style", "summary", "table", "tbody", "td", "template", "textarea", "tfoot", "th", "thead", "title", "tr", "track", "ul", "wbr", "xmp",
])
TABLE_CONTEXT: Dict[str, frozenset] = {
    "table": frozenset(["caption", "colgroup", "thead", "tbody", "tfoot"]),
    "thead": frozenset(["tr"]),
    "tbody": frozenset(["tr"]),
    "tfoot": frozenset(["tr"]),
    "tr": frozenset(["td", "th"]),
    "colgroup": frozenset(["col"]),
}
NEEDS_PARENT: Dict[str, Tuple[str, ...]] = {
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
PARSER_SPECIAL = frozenset(["html", "head", "body", "frame", "frameset", "image", "isindex", "keygen", "math", "noscript", "template", "plaintext", "xmp", "noembed", "noframes", "style", "rb", "rtc"])
BREAKOUT = frozenset([
    "b", "big", "blockquote", "body", "br", "center", "code", "dd", "div", "dl", "dt", "em", "embed", "h1", "h2", "h3", "h4", "h5", "h6", "head", "hr", "i", "img", "li", "listing", "menu", "meta", "nobr",
    "ol", "p", "pre", "ruby", "s", "small", "span", "strong", "strike", "sub", "sup", "table", "tt", "u", "ul", "var", "font",
])
INTEGRATION_POINTS = frozenset(["foreignobject", "desc", "title"])
_HEADING = re.compile(r"h[1-6]\Z")


def parser_problem(name: str, stack: List[str], svg_open: int) -> Optional[str]:
    """The problem with a start tag at this place of the stack (the HTML parser would close, move, ignore or rename something)."""
    if svg_open > 0:
        if name in BREAKOUT or name in INTEGRATION_POINTS:
            return "<%s> inside <svg> leaves the svg for a browser" % name
        return None
    top = stack[-1] if stack else ""
    if name in PARSER_SPECIAL:
        return "<%s> is rewritten or dropped by the HTML parser" % name
    allowed = TABLE_CONTEXT.get(top)
    if allowed is not None and name not in allowed:
        return "<%s> inside <%s> is moved out of the table by the HTML parser" % (name, top)
    needs = NEEDS_PARENT.get(name)
    if needs is not None and top not in needs:
        return "<%s> needs %s as its parent, not <%s>" % (name, " or ".join("<%s>" % x for x in needs), top or "div")
    if top == "select" or top == "optgroup":
        if name != "option" and not (name == "optgroup" and top == "select"):
            return "<%s> inside <%s> is dropped by the HTML parser" % (name, top)
    elif top == "option" and name != "option":
        return "<%s> inside <option> is dropped by the HTML parser" % name
    if name in CLOSES_P:
        for s in range(len(stack) - 1, -1, -1):
            if stack[s] == "p":
                return "<%s> closes the <p> it is in" % name
            if stack[s] in SCOPE_BOUNDARY:
                break
    if name in ("li", "dd", "dt"):
        for s in range(len(stack) - 1, -1, -1):
            e = stack[s]
            if (e == "li") if name == "li" else (e == "dd" or e == "dt"):
                return "<%s> closes the open <%s> the HTML parser finds above it" % (name, e)
            if e in SPECIAL and e != "address" and e != "div" and e != "p":
                break
    if name in ("button", "a", "form", "nobr") and name in stack:
        return "<%s> inside <%s>: the HTML parser closes the first one" % (name, name)
    if _HEADING.match(name) and _HEADING.match(top):
        return "<%s> inside <%s>: the HTML parser closes the first heading" % (name, top)
    return None


# ---------------------------------------------------------------- addresses

_REFERENCE = re.compile(r"&#[xX]([0-9a-fA-F]+);?|&#([0-9]+);?|&([A-Za-z][A-Za-z0-9]*);?")
_PATH_CHAR = re.compile(r"[/?#]")


def decode_references(raw: str) -> dict:
    """Character references decoded as a browser does; ``unknown`` / ``unknownBeforePath`` as in the engine."""
    state = {"unknown": False, "before": False, "path": False, "scanned": 0}

    def repl(m: "re.Match[str]") -> str:
        at = m.start()
        if not state["path"]:
            state["path"] = _PATH_CHAR.search(raw, state["scanned"], at) is not None
            state["scanned"] = at
        hexd, dec, named = m.group(1), m.group(2), m.group(3)
        if hexd is not None or dec is not None:
            digits = (hexd if hexd is not None else dec).lstrip("0") or "0"
            if len(digits) > 8:
                cp = 0x110000
            else:
                cp = int(digits, 16 if hexd is not None else 10)
            if cp == 0 or cp > 0x10FFFF or 0xD800 <= cp <= 0xDFFF:
                return "\ufffd"
            return chr(cp)
        v = ENTITIES.get(named)
        if v is not None:
            return v
        state["unknown"] = True
        if not state["path"]:
            state["before"] = True
        return m.group(0)

    value = _REFERENCE.sub(repl, raw)
    return {"value": value, "unknown": state["unknown"], "unknownBeforePath": state["before"]}


_STRIP_INNER = re.compile(r"[\t\n\r]")
_STRIP_LEAD = re.compile(r"[\u0000-\u0020]+")


def strip_url(decoded: str) -> str:
    s = _STRIP_INNER.sub("", decoded)
    m = _STRIP_LEAD.match(s)
    return s[m.end():] if m else s


def normalize_url(raw: str) -> Tuple[str, bool]:
    d = decode_references(raw)
    return strip_url(d["value"]), d["unknownBeforePath"]


_SRC_WS = frozenset([" ", "\t", "\n", "\f", "\r"])


def srcset_urls(value: str) -> List[str]:
    urls: List[str] = []
    n = len(value)
    i = 0
    while i < n:
        while i < n and (value[i] in _SRC_WS or value[i] == ","):
            i += 1
        if i >= n:
            break
        start = i
        while i < n and value[i] not in _SRC_WS:
            i += 1
        url = value[start:i]
        if url.endswith(","):
            urls.append(url.rstrip(","))
            continue
        urls.append(url)
        depth = 0
        while i < n:
            c = value[i]
            i += 1
            if c == "(":
                depth += 1
            elif c == ")" and depth > 0:
                depth -= 1
            elif c == "," and depth == 0:
                break
    return urls


_DOUBLE_SLASH = re.compile(r"[/\\]{2}")
_SCHEME = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*):")
_DATA_IMAGE = re.compile(r"data:image/[a-z0-9.+-]+[;,]", re.I | re.A)
SAFE_START = re.compile(r"(?:https?:|mailto:|tel:)", re.I | re.A)
HAS_DELIMITER_FIRST = re.compile(r"[^:]*?[/?#]")


def _check_decoded_url(tag: str, attr: str, value: str, unknown_before_path: bool) -> Optional[str]:
    if unknown_before_path:
        return "The address uses a character reference the checker cannot read before its path: write the address plainly."
    if _DOUBLE_SLASH.match(value):
        return "An address that starts with // goes to another site: use a path of this site, or https://host/... in the href of a link."
    scheme = _SCHEME.match(value)
    if not scheme:
        return None
    name = scheme.group(1).lower()
    if name == "data":
        if tag == "img" and attr == "src" and _DATA_IMAGE.match(value):
            return None
        return "A data: address is only allowed for an image (<img src>)."
    if name in DENIED_SCHEMES:
        return "The %s: address scheme is not allowed." % name
    if name not in LINK_SCHEMES:
        return "The %s: address scheme is not allowed." % name
    if tag != "a" or attr != "href":
        return "An address with %s: goes to another site and is only allowed in the href of a link (<a href>)." % name
    return None


def _check_static_url(tag: str, attr: str, raw: str) -> Optional[str]:
    value, unknown = normalize_url(raw)
    return _check_decoded_url(tag, attr, value, unknown)


# ---------------------------------------------------------------- checkHtml

_ATTR_NAME = re.compile(r"[A-Za-z_:][A-Za-z0-9_:.-]*\Z")
_DATA_ARIA = re.compile(r"(?:data|aria)-[a-z0-9_.:-]+\Z")
_ELEMENT_NAME = re.compile(r"[A-Za-z][A-Za-z0-9:_-]*\Z")
_END_NAME = re.compile(r"[a-z][a-z0-9:_-]*\Z")
_ID_PREFIX = re.compile(r"[A-Za-z][A-Za-z0-9]*[-_]")
_SPLIT_ENTITY = re.compile("&#?[A-Za-z0-9]*(?=[\ue100\ue101]|\\Z)")
_REF_SPLIT = re.compile(r"[ \t\n\f\r]+")
_URL_PREFIX = re.compile(r"[a-z]+:")
_WS_SET = frozenset([" ", "\t", "\n", "\r", "\f"])


def _is_letter(c: str) -> bool:
    return len(c) == 1 and (("a" <= c <= "z") or ("A" <= c <= "Z"))


def _check_html(text: str, phs: List[dict], line_of: Callable[[int], int], ids: dict) -> dict:
    errors: List[dict] = []
    tokens: List[dict] = []
    n = len(text)
    ph_index: Dict[int, int] = {}
    k0 = 0
    p0 = text.find(PH)
    while p0 != -1:
        ph_index[p0] = k0
        k0 += 1
        p0 = text.find(PH, p0 + 1)

    def at_(i: int) -> str:
        return text[i] if 0 <= i < n else ""

    def err(code: str, message: str, at: int) -> None:
        if len(errors) < 30:
            errors.append({"code": code, "message": message, "line": line_of(at)})

    def control_outside(at: int) -> None:
        err("control_tag_outside_content", "{{#if}}, {{#each}}, {{else}} and their ends can only stand in the content of an element, never inside a tag, an attribute, a comment or the text of <textarea> or <title>.", at)

    def value_tag_outside(name: str, at: int) -> None:
        err("html_tag_outside_content", "{{%s}} writes HTML and can only stand in the content of an element, never inside a tag, an attribute or the text of <textarea> or <title>." % name, at)

    def escaped_only(k: int) -> Tuple[bool, str]:
        node = phs[k]["node"] if 0 <= k < len(phs) else None
        if node is None:
            return True, ""
        if node["t"] == "children":
            return False, "children"
        if node["t"] == "var" and node["helper"] in ("md", "button"):
            return False, "%s %s" % (node["helper"], node["name"])
        return True, ""

    def ph_node(i: int) -> Optional[dict]:
        return phs[i]["node"] if 0 <= i < len(phs) else None

    def joined(parts: List[tuple], ph_char: str) -> str:
        return "".join(p[1] if p[0] == "s" else ph_char for p in parts)

    def check_attribute(tag: str, local: str, name: str, parts: List[tuple], at: int) -> None:
        lname = name.lower()
        if not _ATTR_NAME.match(name):
            err("invalid_attribute", '"%s" is not a valid attribute name.' % name[:30], at)
            return
        if lname.startswith("on"):
            err("event_handler_attribute", "The attribute %s is an event handler: attach behaviour with data-* attributes and a script of the theme." % name, at)
            return
        if lname in FORBIDDEN_ATTRIBUTES:
            err("style_attribute" if lname == "style" else "forbidden_attribute", "The attribute %s is not allowed." % name, at)
            return
        if lname == "data-block-id" or lname.startswith("data-qs-"):
            err("reserved_attribute", "%s is written by the engine for the editor." % name, at)
            return
        if local not in FORBIDDEN_ELEMENTS and not (
            lname in GLOBAL_ATTRIBUTES or _DATA_ARIA.match(lname) or lname in ELEMENT_ATTRIBUTES.get(local, frozenset())
        ):
            err("unknown_attribute", "The attribute %s is not one the engine allows on <%s>." % (name[:30], local), at)
            return
        if any(p[0] == "s" and "<" in p[1] for p in parts):
            err("less_than_in_attribute", 'The value of %s holds a "<": write &lt;.' % name[:30], at)
            return
        if lname == "referrerpolicy" or lname == "crossorigin":
            value = joined(parts, "\ue100").lower()
            if (value not in REFERRER_POLICIES) if lname == "referrerpolicy" else (value != "" and value != "anonymous"):
                err("unsafe_attribute_value", "%s has a value that sends more than the default does." % lname, at)
            return
        tags = [p for p in parts if p[0] == "ph"]
        for t in tags:
            ok, nm = escaped_only(t[1])
            if not ok:
                value_tag_outside(nm, at)
                return
        if lname == "id" or lname == "name":
            if tags:
                first = parts[0] if parts else None
                if first is None or first[0] != "s" or not _ID_PREFIX.match(first[1]) or RESERVED_DOM_PREFIX.match(first[1].lower()):
                    err("dom_name_needs_prefix", "An %s built from a field starts with a fixed prefix of letters and digits that ends in - or _ (DOM clobbering)." % lname, at)
            else:
                fixed = "".join(p[1] for p in parts if p[0] == "s").lower()
                if fixed in RESERVED_DOM_NAMES or (RESERVED_DOM_PREFIX.match(fixed) and fixed != ""):
                    err("reserved_dom_name", 'The %s "%s" is the name of something that scripts read or starts with qs-, qd-, __.' % (lname, fixed[:30]), at)

        def key(lst: List[tuple]) -> str:
            out = []
            for p in lst:
                if p[0] == "s":
                    out.append(p[1])
                else:
                    nd = ph_node(p[1]) or {}
                    out.append("\ue100%s:%s\ue100" % (nd.get("helper", ""), nd.get("name", "")))
            return "".join(out)

        if lname == "id" or (lname == "name" and local == "map"):
            ids["defs"].add(key(parts))
        elif lname in ID_REFERENCES or (lname == "name" and local == "details"):
            k = key(parts)
            names = [x for x in _REF_SPLIT.split(k) if x != ""] if not tags else [k]
            for nm in names:
                ids["refs"].append({"key": re.sub(r"^#", "", nm, count=1) if lname == "usemap" else nm, "attr": lname, "line": line_of(at)})
        if lname == "target":
            value = joined(parts, "\ue100")
            if value != "_blank" and value != "_self":
                err("invalid_target", 'target is "_blank" or "_self", written out.', at)
            return
        if lname not in URL_ATTRIBUTES and _URL_PREFIX.sub("", lname, count=1) not in URL_ATTRIBUTES:
            return
        is_srcset = lname == "srcset"
        if not tags:
            value = "".join(p[1] for p in parts if p[0] == "s")
            if is_srcset:
                decoded = decode_references(value)
                if decoded["unknown"]:
                    err("unsafe_url", "A srcset uses a character reference the checker cannot read: write the value plainly.", at)
                    return
                for url in srcset_urls(decoded["value"]):
                    bad = _check_decoded_url(local, lname, strip_url(url), False)
                    if bad:
                        err("unsafe_url", bad, at)
                        return
                return
            bad = _check_static_url(local, lname, value)
            if bad:
                err("unsafe_url", bad, at)
            return
        if is_srcset:
            err("unsafe_url_template", "A srcset cannot hold template tags.", at)
            return
        only_tag = ph_node(parts[0][1]) if len(parts) == 1 and parts[0][0] == "ph" else None
        if only_tag is not None and (
            (only_tag["t"] == "var" and (only_tag["helper"] in ("link", "media") or (only_tag["helper"] == "text" and only_tag["ftype"] == "anchorRef")))
            or only_tag["t"] == "asset"
        ):
            return
        for t in tags:
            nd = ph_node(t[1])
            if nd is not None and nd["t"] == "var" and nd["helper"] == "text" and nd["ftype"] == "anchorRef":
                err("anchor_ref_prefix", "A field of type anchorRef writes #name itself: use it alone as the whole address.", at)
                return
        first = parts[0] if parts else None
        if first is None or first[0] != "s":
            err("unsafe_url_template", "An address that starts with a value of a field could say javascript:. Start it with a fixed part or use {{link field}}.", at)
            return
        value, unknown = normalize_url(first[1])
        if unknown or not (SAFE_START.match(value) or HAS_DELIMITER_FIRST.match(value)):
            err("unsafe_url_template", "An address that mixes fixed text and a field needs a fixed start that settles where it goes.", at)
            return
        bad = _check_static_url(local, lname, first[1])
        if bad:
            err("unsafe_url", bad, at)

    def read_start_tag(i: int) -> int:
        j = i + 1
        while j < n and text[j] not in _WS_SET and text[j] != "/" and text[j] != ">":
            if text[j] == CTRL:
                control_outside(j)
                return n
            if text[j] == PH:
                err("template_tag_in_markup", "A template tag cannot be part of an element name.", j)
                return n
            j += 1
        name = text[i + 1:j]
        if not _ELEMENT_NAME.match(name):
            err("invalid_element", '"%s" is not a valid element name.' % name[:30], i)
            return n
        lower = name.lower()
        local = lower[lower.rfind(":") + 1:]
        if lower in FORBIDDEN_ELEMENTS or local in FORBIDDEN_ELEMENTS:
            err("forbidden_element", "The element <%s> is not allowed in a template." % lower, i)
        if local == "constructor":
            # the engine looks element names up in plain objects, where this one is a function: it fails there; refuse it here
            err("forbidden_element", "The element <%s> is not allowed in a template." % lower, i)
        while True:
            while j < n and text[j] in _WS_SET:
                j += 1
            if j >= n:
                err("unterminated_tag", "The tag <%s is never closed." % lower, i)
                return n
            c = text[j]
            if c == ">":
                break
            if c == "/":
                if at_(j + 1) == ">":
                    j += 1
                    break
                j += 1
                continue
            if c == CTRL:
                control_outside(j)
                return n
            if c == PH:
                err("template_tag_in_markup", "A template tag can only be used in text and inside a quoted attribute value.", j)
                return n
            name_start = j
            j += 1
            while j < n and text[j] not in _WS_SET and text[j] != "/" and text[j] != ">" and text[j] != "=":
                if text[j] == CTRL:
                    control_outside(j)
                    return n
                if text[j] == PH:
                    err("template_tag_in_markup", "A template tag cannot be part of an attribute name.", j)
                    return n
                j += 1
            attr_name = text[name_start:j]
            k = j
            while k < n and text[k] in _WS_SET:
                k += 1
            parts: List[tuple] = []
            if at_(k) == "=":
                k += 1
                while k < n and text[k] in _WS_SET:
                    k += 1
                q = at_(k)
                if q == '"' or q == "'":
                    m = k + 1
                    buf: List[str] = []
                    while m < n and text[m] != q:
                        if text[m] == CTRL:
                            control_outside(m)
                            return n
                        if text[m] == PH:
                            if buf:
                                parts.append(("s", "".join(buf)))
                                buf = []
                            parts.append(("ph", ph_index.get(m, 0)))
                        else:
                            buf.append(text[m])
                        m += 1
                    if m >= n:
                        err("unterminated_tag", "The attribute %s of <%s> is never closed." % (attr_name[:30], lower), i)
                        return n
                    if buf:
                        parts.append(("s", "".join(buf)))
                    j = m + 1
                else:
                    m = k
                    buf = []
                    while m < n and text[m] not in _WS_SET and text[m] != ">":
                        if text[m] == CTRL:
                            control_outside(m)
                            return n
                        if text[m] == PH:
                            err("template_tag_in_markup", "A template tag in an attribute value needs quotes around the value.", m)
                            return n
                        buf.append(text[m])
                        m += 1
                    parts.append(("s", "".join(buf)))
                    j = m
            else:
                parts.append(("s", ""))
            check_attribute(lower, local, attr_name, parts, i)
        tokens.append({"kind": "open", "name": lower, "start": i, "end": j + 1, "gt": j})
        nxt = j + 1
        if lower in RCDATA:
            close_re = re.compile("</" + re.escape(lower) + "(?=" + _S + "|[/>])", re.I | re.A)
            close = close_re.search(text, nxt)
            if not close:
                err("unclosed_element", "<%s> is never closed: everything after it would become its text." % lower, i)
                return n
            markup = False
            for p in range(nxt, close.start()):
                ch = text[p]
                if ch == "<" and not markup:
                    markup = True
                    err("rcdata_markup", 'The text of <%s> holds no "<": write &lt;.' % lower, p)
                elif ch == CTRL:
                    control_outside(p)
                elif ch == PH:
                    ok, nm = escaped_only(ph_index.get(p, -1))
                    if not ok:
                        value_tag_outside(nm, p)
            nxt = close.start()
        return nxt

    i = 0
    while i < n and len(errors) < 30:
        if text[i] != "<":
            i += 1
            continue
        c = at_(i + 1)
        if _is_letter(c):
            i = read_start_tag(i)
        elif c == "/":
            d = at_(i + 2)
            if not _is_letter(d):
                err("template_markup_declaration", 'A "</" must be followed by an element name.', i)
                i += 2
                continue
            j = i + 2
            while j < n and text[j] not in _WS_SET and text[j] != ">" and text[j] != "/":
                if text[j] == PH or text[j] == CTRL:
                    if text[j] == CTRL:
                        control_outside(j)
                    else:
                        err("template_tag_in_markup", "A template tag cannot be part of an element name.", j)
                    return {"errors": errors, "tokens": tokens}
                j += 1
            name = text[i + 2:j].lower()
            k = j
            while k < n and text[k] in _WS_SET:
                k += 1
            if at_(k) != ">" or not _END_NAME.match(name):
                err("invalid_end_tag", "The end tag </%s is malformed." % name[:30], i)
                i = j
                continue
            tokens.append({"kind": "close", "name": name, "start": i, "end": k + 1, "gt": k})
            i = k + 1
        elif c == "!" or c == "?":
            err("template_markup_declaration", "Comments, <!doctype>, <![CDATA[ and <? are not allowed in a template.", i)
            i += 2
        elif c == PH or c == CTRL:
            if c == CTRL:
                control_outside(i + 1)
            else:
                err("template_tag_in_markup", "A template tag cannot directly follow a < : it could make an element out of a value.", i)
            i += 1
        else:
            err("bare_less_than", "A < in text must start a complete tag or end tag inside the same part of the template: write &lt; for a literal less-than sign.", i)
            i += 1
    split = _SPLIT_ENTITY.search(text)
    if split:
        err("entity_split", "A character reference must be complete, with its ; , inside the same part of the template.", split.start())

    stack: List[dict] = []
    for t in tokens:
        if t["kind"] == "open":
            if t["name"] in VOID_ELEMENTS:
                continue
            if len(stack) >= MAX_ELEMENT_DEPTH:
                err("template_too_deep", "Elements nest at most %d levels." % MAX_ELEMENT_DEPTH, t["start"])
                break
            stack.append(t)
        elif t["name"] in VOID_ELEMENTS:
            err("unbalanced_element", "</%s> closes nothing: <%s> has no end tag." % (t["name"], t["name"]), t["start"])
        else:
            at = -1
            for s in range(len(stack) - 1, -1, -1):
                if stack[s]["name"] == t["name"]:
                    at = s
                    break
            if at == -1:
                err("unbalanced_element", "</%s> closes nothing that was opened in the same part of the template." % t["name"], t["start"])
            else:
                removed = stack[at:]
                del stack[at:]
                for skipped in removed[1:]:
                    if skipped["name"] not in OPTIONAL_END:
                        err("unbalanced_element", "<%s> is not closed before </%s>." % (skipped["name"], t["name"]), skipped["start"])
    for left in stack:
        if left["name"] not in OPTIONAL_END:
            err("unbalanced_element", "<%s> is never closed in the same part of the template." % left["name"], left["start"])
    return {"errors": errors, "tokens": tokens}


# ---------------------------------------------------------------- compile

_NON_WS_BETWEEN = re.compile(r"[^ \t\n\f\r\u0001]")


def compile_template(
    source: Any,
    fields: List[dict],
    container: bool = False,
    has_file: Optional[Callable[[str], bool]] = None,
) -> Dict[str, Any]:
    """Parses and checks a block template the way the site engine does. ``template`` is None when there are errors."""
    if not isinstance(source, str):
        return {"template": None, "errors": [{"code": "template_syntax", "message": "The template is not text.", "line": 1}], "warnings": []}
    if len(source.encode("utf-8", "surrogatepass")) > MAX_TEMPLATE_BYTES:
        return {"template": None, "errors": [{"code": "template_too_large", "message": "A template has at most %d KB." % (MAX_TEMPLATE_BYTES // 1024), "line": 1}], "warnings": []}
    bad = BAD_CHARS.search(source)
    if bad:
        return {"template": None, "errors": [{"code": "invalid_character", "message": "The template holds a control character.", "line": _line_at(source, bad.start())}], "warnings": []}
    fields = fields or []
    nodes, parse_errors = parse_template(source)
    errors: List[dict] = list(parse_errors)
    warnings: List[dict] = []
    out = {"errors": errors, "assets": set(), "children": 0}
    _check_fields(nodes, fields, False, has_file, container, out)

    ids: dict = {"defs": set(), "refs": []}

    def check_run(run: List[dict], in_each: bool, where: dict) -> None:
        base = where["stack"]
        offsets: Dict[int, int] = {}
        text_parts: List[str] = []
        length = 0
        phs: List[dict] = []
        seg_starts: List[int] = []
        segs: List[dict] = []
        for node in run:
            offsets[id(node)] = length
            if node["t"] == "text":
                segs.append({"start": length, "text": node["text"], "line": node["line"]})
                seg_starts.append(length)
                text_parts.append(node["text"])
                length += len(node["text"])
            else:
                segs.append({"start": length, "text": None, "line": node["line"]})
                seg_starts.append(length)
                if node["t"] == "if" or node["t"] == "each":
                    text_parts.append(CTRL)
                else:
                    phs.append({"node": node})
                    text_parts.append(PH)
                length += 1
        text = "".join(text_parts)

        def line_of(offset: int) -> int:
            if not segs:
                return 1
            idx = max(0, bisect_right(seg_starts, offset) - 1)
            seg = segs[idx]
            if seg["text"] is not None:
                return seg["line"] + text.count("\n", seg["start"], min(offset, seg["start"] + len(seg["text"])))
            return seg["line"]

        html = _check_html(text, phs, line_of, ids)
        errors.extend(html["errors"])
        parent_of: Dict[int, dict] = {}
        if not html["errors"]:
            probes = [nd for nd in run if nd["t"] in ("children", "if", "each") or (nd["t"] == "var" and nd["helper"] in ("md", "button"))]
            stack: List[str] = list(base)
            root = len(base)
            toks = html["tokens"]
            state = {"ti": 0, "prev": 0}

            def top() -> str:
                return stack[-1] if stack else ""

            def sweep(up_to: float) -> None:
                while state["ti"] < len(toks) and toks[state["ti"]]["start"] < up_to:
                    t = toks[state["ti"]]
                    state["ti"] += 1
                    between = text[state["prev"]:t["start"]]
                    state["prev"] = t["end"]
                    if top() in TABLE_CONTEXT and _NON_WS_BETWEEN.search(between.replace(CTRL, "", 1)):
                        errors.append({"code": "html_content_model", "message": "Text or a value inside <%s> is moved out of the table by the HTML parser: only rows and cells stand there." % top(), "line": line_of(t["start"])})
                    if t["kind"] == "open":
                        if len(stack) == root and where["atRoot"] and t["name"] in ROOT_NEEDS_PARENT:
                            errors.append({"code": "root_needs_parent", "message": "<%s> cannot be the outermost element of a block: it needs a parent of its own." % t["name"], "line": line_of(t["start"])})
                        else:
                            problem = parser_problem(t["name"], stack, 0)
                            if problem is not None:
                                errors.append({"code": "html_content_model", "message": "%s. Write the markup the way the HTML parser keeps it." % problem, "line": line_of(t["start"])})
                        if t["name"] not in VOID_ELEMENTS:
                            stack.append(t["name"])
                    else:
                        at = -1
                        for s in range(len(stack) - 1, -1, -1):
                            if stack[s] == t["name"]:
                                at = s
                                break
                        if at >= root:
                            del stack[at:]

            for nd in probes:
                sweep(offsets.get(id(nd), 0))
                at_root = where["atRoot"] and len(stack) == root
                parent = None if at_root else top()
                parent_of[id(nd)] = {"stack": list(stack), "atRoot": at_root}
                is_button = nd["t"] == "var" and nd["helper"] == "button"
                is_md = nd["t"] == "var" and nd["helper"] == "md"
                if nd["t"] == "children" and parent is not None and parent not in CHILDREN_PARENTS:
                    errors.append({"code": "children_in_restricted_element", "message": "{{children}} cannot stand directly inside <%s>." % parent, "line": nd["line"]})
                elif is_button and parent is not None and (parent in MARKDOWN_BAD_PARENTS or parent in BUTTON_BAD_PARENTS):
                    errors.append({"code": "button_in_restricted_element", "message": "{{button %s}} writes a small form, which cannot stand inside <%s>." % (nd["name"], parent), "line": nd["line"]})
                elif is_button and any(e in BUTTON_BAD_ANCESTORS for e in stack):
                    errors.append({"code": "button_in_restricted_element", "message": "{{button %s}} writes a small form, which cannot stand inside a link, button, label or form at any depth." % nd["name"], "line": nd["line"]})
                elif is_md and parent is not None and parent in MARKDOWN_BAD_PARENTS:
                    errors.append({"code": "markdown_in_restricted_element", "message": "{{md %s}} writes paragraphs, lists and headings, which cannot stand directly inside <%s>." % (nd["name"], parent), "line": nd["line"]})
                elif nd["t"] == "children" or is_button or is_md:
                    problem = parser_problem("form" if is_button else "p" if is_md else "div", stack, 0)
                    if problem is not None:
                        errors.append({"code": "html_content_model", "message": "The slot stands where %s. Put it where its output may stand." % problem, "line": nd["line"]})
            sweep(float("inf"))
        for node in run:
            if node["t"] == "if":
                w = parent_of.get(id(node), where)
                check_run(node["then"], in_each, w)
                check_run(node["else"], in_each, w)
            elif node["t"] == "each":
                check_run(node["body"], True, parent_of.get(id(node), where))

    if all(e["code"] not in ("template_syntax", "template_unbalanced", "template_raw_output") for e in errors):
        check_run(nodes, False, {"stack": ["div"], "atRoot": True})
        for ref in ids["refs"]:
            if ref["key"] not in ids["defs"] and len(errors) < 100:
                errors.append({
                    "code": "id_reference_undefined",
                    "message": '%s points at "%s", which no id of this template defines.' % (ref["attr"], ref["key"].replace("\ue100", "")[:30]),
                    "line": ref["line"],
                })
    if container and out["children"] == 0 and not errors:
        warnings.append({"code": "children_unused", "message": "The block is a container but the template has no {{children}}: its child blocks are never shown.", "line": 1})
    errors.sort(key=lambda e: e["line"])
    if errors:
        return {"template": None, "errors": errors[:50], "warnings": warnings}
    return {"template": {"usesChildren": out["children"] > 0, "assets": sorted(out["assets"])}, "errors": errors, "warnings": warnings}
