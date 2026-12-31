"""The SVG files of a theme or a block pack: an allow-list, read by hand in one left-to-right pass.

A port of the site engine's ``svg-check.ts`` (a security control: the same limits, lists and refusals, never looser). No XML
library is used (they are lenient and expand entities); case folding is ASCII only.
"""

from __future__ import annotations

import re
from typing import List, Optional, Tuple

SVG_MAX_BYTES = 512 * 1024
SVG_MAX_DEPTH = 64
SVG_MAX_USE = 64
SVG_NS = "http://www.w3.org/2000/svg"
XLINK_NS = "http://www.w3.org/1999/xlink"
_VALUE_FUNCTIONS = frozenset(["rgb", "rgba", "hsl", "hsla", "matrix", "translate", "scale", "rotate", "skewx", "skewy"])

SVG_ELEMENTS = frozenset([
    "svg", "g", "defs", "symbol", "use", "title", "desc", "marker",
    "path", "rect", "circle", "ellipse", "line", "polyline", "polygon",
    "text", "tspan", "textPath",
    "linearGradient", "radialGradient", "stop", "pattern",
    "clipPath", "mask",
])

SVG_ATTRIBUTES = frozenset([
    "id", "class", "lang", "role", "xml:space", "xmlns", "xmlns:xlink", "href", "xlink:href", "version", "viewBox", "preserveAspectRatio",
    "x", "y", "width", "height", "cx", "cy", "r", "rx", "ry", "x1", "y1", "x2", "y2", "fx", "fy", "fr", "points", "d", "pathLength", "transform",
    "dx", "dy", "rotate", "textLength", "lengthAdjust", "startOffset", "method", "spacing",
    "fill", "fill-opacity", "fill-rule", "stroke", "stroke-width", "stroke-linecap", "stroke-linejoin", "stroke-miterlimit", "stroke-dasharray", "stroke-dashoffset", "stroke-opacity",
    "opacity", "color", "display", "visibility", "overflow", "clip-path", "clip-rule", "mask", "marker-start", "marker-mid", "marker-end",
    "font-family", "font-size", "font-style", "font-weight", "font-variant", "font-stretch", "text-anchor", "text-decoration", "letter-spacing", "word-spacing",
    "dominant-baseline", "alignment-baseline", "baseline-shift", "writing-mode", "direction",
    "stop-color", "stop-opacity", "offset", "gradientUnits", "gradientTransform", "spreadMethod",
    "patternUnits", "patternContentUnits", "patternTransform", "clipPathUnits", "maskUnits", "maskContentUnits",
    "markerWidth", "markerHeight", "markerUnits", "refX", "refY", "orient",
    "shape-rendering", "text-rendering", "vector-effect", "mix-blend-mode", "paint-order", "isolation", "focusable",
])

_ID = re.compile(r"[A-Za-z_][A-Za-z0-9_.:\-]{0,127}", re.A)
_DATA_ATTR = re.compile(r"data-[a-z0-9\-]{1,40}", re.A)
_ARIA_ATTR = re.compile(r"aria-[a-z]{1,30}", re.A)
# JavaScript's \s (not Python's): the engine reads the declaration with it
_JS_S = "[\\t\\n\\v\\f\\r \\u00a0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000\\ufeff]"
_ENCODING = re.compile("encoding" + _JS_S + "*=" + _JS_S + "*([\"'])([^\"']*)\\1")
_PREDEFINED = {"amp": "&", "lt": "<", "gt": ">", "quot": '"', "apos": "'"}


def _is_letter(c: str) -> bool:
    return c != "" and (("a" <= c <= "z") or ("A" <= c <= "Z"))


def _is_digit(c: str) -> bool:
    return c != "" and "0" <= c <= "9"


def _is_name_char(c: str) -> bool:
    return _is_letter(c) or _is_digit(c) or c == "_" or c == "-"


def _is_xml_space(c: str) -> bool:
    return c != "" and c in " \t\n\r"


def ascii_lower(s: str) -> str:
    """ASCII-only lower case: ``A-Z`` become ``a-z``, everything else stays."""
    return "".join(chr(ord(c) + 32) if "A" <= c <= "Z" else c for c in s)


def _utf8_length(s: str) -> int:
    return len(s.encode("utf-8", "surrogatepass"))


def _decode_references(raw: str) -> Tuple[Optional[str], Optional[str]]:
    """``(value, None)``, or ``(None, reason)`` when a reference is not allowed."""
    out: List[str] = []
    i = 0
    n = len(raw)
    while i < n:
        amp = raw.find("&", i)
        if amp == -1:
            out.append(raw[i:])
            break
        out.append(raw[i:amp])
        semi = raw.find(";", amp + 1)
        if semi == -1 or semi - amp > 12:
            return None, "a & that starts no reference (write &amp;)"
        body = raw[amp + 1:semi]
        if body[:1] == "#":
            hexa = body[1:2] == "x"
            digits = body[2:] if hexa else body[1:]
            ok = len(digits) > 0
            for c in digits:
                if not ok:
                    break
                ok = ("0" <= c <= "9") or (hexa and (("a" <= c <= "f") or ("A" <= c <= "F")))
            if not ok:
                return None, "the reference &" + body[:10] + "; is not a character an SVG can hold"
            cp = int(digits, 16 if hexa else 10)
            control = cp < 0x20 and cp not in (9, 10, 13)
            if cp == 0 or control or cp > 0x10FFFF or 0xD800 <= cp <= 0xDFFF or cp == 0xFFFE or cp == 0xFFFF:
                return None, "the reference &" + body[:10] + "; is not a character an SVG can hold"
            out.append(chr(cp))
        elif body in _PREDEFINED:
            out.append(_PREDEFINED[body])
        else:
            return None, "the entity &" + body[:10] + "; is not one of the five predefined (an SVG declares no entities)"
        i = semi + 1
    return "".join(out), None


def _function_problem(value: str) -> Optional[str]:
    if '"' in value or "'" in value:
        return "holds a function and a quote"
    k = value.find("(")
    while k != -1:
        a = k
        while a > 0 and (_is_letter(value[a - 1]) or _is_digit(value[a - 1]) or value[a - 1] == "-" or value[a - 1] == "_"):
            a -= 1
        fn = ascii_lower(value[a:k])
        if fn not in _VALUE_FUNCTIONS:
            return "calls " + ("a parenthesis" if fn == "" else fn + "(") + " (only url(#id), rgb, rgba, hsl, hsla, matrix, translate, scale, rotate, skewX and skewY are allowed)"
        k = value.find("(", k + 1)
    return None


def svg_problem(text: str) -> Optional[str]:
    """Why an SVG file cannot be used, or None."""
    if len(text) > SVG_MAX_BYTES or _utf8_length(text) > SVG_MAX_BYTES:
        return "an SVG is at most " + str(SVG_MAX_BYTES // 1024) + " KB"
    s = text[1:] if text[:1] == "\ufeff" else text
    n = len(s)

    def at_(p: int) -> str:
        return s[p] if 0 <= p < n else ""

    i = 0
    if s.startswith("<?xml") and (_is_xml_space(at_(5)) or at_(5) == "?"):
        end = s.find("?>", 5)
        if end == -1 or "<" in s[5:end]:
            return "the XML declaration is not closed"
        declaration = ascii_lower(s[5:end])
        at = declaration.find("encoding")
        if at != -1:
            m = _ENCODING.match(declaration[at:])
            if m is None or m.group(2) != "utf-8":
                return "the XML declaration may only name the encoding UTF-8 (the checks read the file as UTF-8)"
        i = end + 2
    stack: List[str] = []
    ids: List[Optional[str]] = []
    use_refs: List[Tuple[Optional[str], List[str]]] = []
    uses = 0
    root = False
    root_closed = False
    while i < n:
        lt = s.find("<", i)
        text_end = n if lt == -1 else lt
        if text_end > i:
            chunk = s[i:text_end]
            _, err = _decode_references(chunk)
            if err is not None:
                return "text with " + err
            if len(stack) == 0 and any(ch not in " \t\r\n" for ch in chunk):
                return "text outside the <svg> element"
        if lt == -1:
            break
        i = lt
        nxt = at_(i + 1)
        if nxt == "!":
            if s.startswith("<!--", i):
                end = s.find("-->", i + 4)
                if end == -1:
                    return "a comment is never closed"
                i = end + 3
                continue
            return "an SVG cannot hold CDATA" if s.startswith("<![CDATA[", i) else "an SVG cannot hold a doctype or any declaration (no entities)"
        if nxt == "?":
            return "an SVG cannot hold a processing instruction (only the XML declaration at the very start)"
        if nxt == "/":
            j = i + 2
            while j < n and _is_name_char(s[j]):
                j += 1
            name = s[i + 2:j]
            while j < n and _is_xml_space(s[j]):
                j += 1
            if at_(j) != ">":
                return "an end tag is malformed"
            if len(stack) == 0 or stack[-1] != name:
                return "</" + name[:30] + "> closes nothing"
            stack.pop()
            ids.pop()
            if len(stack) == 0:
                root_closed = True
            i = j + 1
            continue
        if not _is_letter(nxt):
            return "a < that starts no element"
        if root_closed:
            return "content after the <svg> element"
        j = i + 1
        while j < n and _is_name_char(s[j]):
            j += 1
        name = s[i + 1:j]
        if at_(j) == ":":
            return "the element <" + name[:20] + ":...> has a namespace prefix: an SVG file uses plain element names"
        if name not in SVG_ELEMENTS:
            return "the element <" + name[:30] + "> is not allowed in an SVG (shapes, gradients, patterns, clip and mask, text, title and desc only)"
        if not root and name != "svg":
            return "the root element must be <svg>"
        is_root = not root
        root = True
        seen = set()
        own_id: Optional[str] = None
        use_target: Optional[str] = None
        self_closing = False
        root_ns = False
        while True:
            while j < n and _is_xml_space(s[j]):
                j += 1
            if j >= n:
                return "a tag is never closed"
            c = s[j]
            if c == ">":
                j += 1
                break
            if c == "/":
                if at_(j + 1) != ">":
                    return "a / in a tag that does not end it"
                self_closing = True
                j += 2
                break
            name_start = j
            if not (_is_letter(c) or c == "_"):
                return "an attribute name is malformed"
            while j < n and (_is_name_char(s[j]) or s[j] == ":"):
                j += 1
            attr = s[name_start:j]
            lower = ascii_lower(attr)
            if lower.startswith("on"):
                return "the attribute " + attr[:30] + " is an event handler"
            if lower == "style":
                return "an SVG cannot hold style attributes: use presentation attributes (fill, stroke, ...)"
            if ":" in attr and attr not in ("xlink:href", "xml:space", "xmlns:xlink"):
                return "the attribute " + attr[:30] + " has a namespace prefix: only xlink:href and xml:space are allowed"
            known = attr in SVG_ATTRIBUTES or _DATA_ATTR.fullmatch(attr) is not None or _ARIA_ATTR.fullmatch(attr) is not None
            if not known:
                return "the attribute " + attr[:30] + " is not allowed in an SVG (presentation and geometry attributes only)"
            if attr in seen:
                return "the attribute " + attr + " is written twice"
            seen.add(attr)
            while j < n and _is_xml_space(s[j]):
                j += 1
            if at_(j) != "=":
                return "the attribute " + attr + " has no value"
            j += 1
            while j < n and _is_xml_space(s[j]):
                j += 1
            q = at_(j)
            if q != '"' and q != "'":
                return "the value of " + attr + " is not in quotes"
            close = s.find(q, j + 1)
            if close == -1:
                return "the value of " + attr + " is never closed"
            raw_value = s[j + 1:close]
            j = close + 1
            if "<" in raw_value:
                return "the value of " + attr + " holds a <"
            value, err = _decode_references(raw_value)
            if err is not None:
                return "the value of " + attr + " has " + err
            assert value is not None
            if "\\" in value:
                return "the value of " + attr + " holds a backslash"
            if attr == "xmlns":
                if value != SVG_NS:
                    return "xmlns must be http://www.w3.org/2000/svg"
                root_ns = True
            elif attr == "xmlns:xlink":
                if value != XLINK_NS:
                    return "xmlns:xlink must be http://www.w3.org/1999/xlink"
            elif attr == "href" or attr == "xlink:href":
                if len(value) < 2 or value[0] != "#" or _ID.fullmatch(value[1:]) is None:
                    return attr + " may only point to an element of the same file (#id)"
            if "url(" in ascii_lower(value):
                if not (value.startswith("url(#") and value.endswith(")") and _ID.fullmatch(value[5:-1]) is not None):
                    return "the value of " + attr + " holds a url( that is not url(#id)"
            elif "(" in value:
                bad = _function_problem(value)
                if bad is not None:
                    return "the value of " + attr + " " + bad
            if attr == "id":
                own_id = value
            elif (attr == "href" or attr == "xlink:href") and name == "use":
                use_target = value[1:]
        if is_root and not root_ns:
            return 'the <svg> element needs xmlns="http://www.w3.org/2000/svg"'
        if name == "use":
            uses += 1
            if uses > SVG_MAX_USE:
                return "an SVG has at most " + str(SVG_MAX_USE) + " <use> elements"
            use_refs.append((use_target, [x for x in ids if x is not None]))
        if not self_closing:
            if len(stack) >= SVG_MAX_DEPTH:
                return "elements nest at most " + str(SVG_MAX_DEPTH) + " levels"
            stack.append(name)
            ids.append(own_id)
        elif len(stack) == 0:
            root_closed = True
        i = j
    if not root:
        return "the file is not an SVG image"
    if len(stack) > 0:
        return "<" + stack[-1] + "> is never closed"
    targets = set(t for t, _ in use_refs if t is not None)
    if any(a in targets for _, ancestors in use_refs for a in ancestors):
        return "a <use> sits inside an element that another <use> points to (<use> cannot be chained)"
    return None


svgProblem = svg_problem
