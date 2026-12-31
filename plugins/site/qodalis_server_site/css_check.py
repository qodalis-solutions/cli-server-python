"""The stylesheet of a theme or a block pack: checked and rewritten in one pass over a real tokenizer.

A port of the site engine's ``css-check.ts`` (a security control: the same refusals, the same codes, never looser).
Refused: ``@import``, a ``url()`` that is not a file of the package, a ``data:`` image that is not a plain image or a
``#fragment`` that is malformed; ``expression()``, ``behavior``, ``-moz-binding``, ``progid``; the functions that load an address
without ``url()`` (``image-set``, ``src``, ``image``, ``cross-fade``); ``attr()`` used as an address; a ``<`` outside a string.
The output is written token by token from what the tokenizer read, so it never holds ``<``.
"""

from __future__ import annotations

import re
from typing import Callable, Dict, List, Optional, Tuple

MAX_ERRORS = 50
FORBIDDEN_FUNCTIONS = frozenset(["expression", "image-set", "src", "image", "cross-fade"])
FORBIDDEN_PROPERTIES = frozenset(["behavior", "-ms-behavior", "-moz-binding", "progid"])
_DATA_IMAGE = re.compile(r"data:image/(?:png|jpe?g|gif|webp|avif|svg\+xml)[;,]", re.I | re.A)
_DATA = re.compile(r"data:", re.I | re.A)
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]*:", re.A)
_FRAGMENT_ID = re.compile(r"#[A-Za-z][A-Za-z0-9_\-]*", re.A)
_FRAGMENT = re.compile(r"#[A-Za-z0-9_\-]{1,64}", re.A)
_PACKAGE_FILE = re.compile(r"(?:assets/[a-z0-9._/\-]+|fonts/[a-z0-9._\-]+)", re.A)
_VENDOR = re.compile(r"^-(?:webkit|moz|ms|o|khtml)-")
_URL_SAFE = re.compile(r"[A-Za-z0-9\-._~/?#\[\]@!$&*+,;=:%]", re.A)
_WS = " \t\r\n\f"
_OPENER = {")": "(", "]": "[", "}": "{"}
_URL_TRIM = "".join(chr(c) for c in range(0x21))


def _is_ws(c: str) -> bool:
    return c != "" and c in _WS


def _is_digit(c: str) -> bool:
    return c != "" and "0" <= c <= "9"


def _is_hex(c: str) -> bool:
    return c != "" and (("0" <= c <= "9") or ("a" <= c <= "f") or ("A" <= c <= "F"))


def _is_name_start(c: str) -> bool:
    return c != "" and (("a" <= c <= "z") or ("A" <= c <= "Z") or c == "_" or ord(c) >= 0x80)


def _is_name_char(c: str) -> bool:
    return _is_name_start(c) or _is_digit(c) or c == "-"


def _is_newline(c: str) -> bool:
    return c in ("\n", "\r", "\f") and c != ""


def _unprefix(name: str) -> str:
    return _VENDOR.sub("", name, count=1)


def _hex(code: int) -> str:
    return format(code, "x")


def _escape_ident(value: str, hash_: bool = False) -> str:
    out: List[str] = []
    n = len(value)
    for i, ch in enumerate(value):
        if _is_name_start(ch) or (i > 0 and _is_name_char(ch)) or (hash_ and _is_name_char(ch)):
            out.append(ch)
        elif (not hash_) and ch == "-" and i == 0 and n > 1 and not _is_digit(value[1]):
            out.append(ch)
        else:
            out.append("\\" + _hex(ord(ch)) + " ")
    return "".join(out)


def css_quote(value: str) -> str:
    """A CSS string literal for ``value`` (no ``<``, so it can sit in a ``<style>`` element)."""
    out = ['"']
    for ch in value:
        code = ord(ch)
        if ch == '"' or ch == "\\":
            out.append("\\" + ch)
        elif ch == "<" or code < 0x20 or code == 0x7F:
            out.append("\\" + _hex(code) + " ")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


cssQuote = css_quote


def css_url(url: str) -> str:
    """An address percent-encoded (as UTF-8 bytes) so nothing can leave the string, the rule or the style element."""
    out: List[str] = []
    for ch in url:
        if _URL_SAFE.fullmatch(ch):
            out.append(ch)
            continue
        code = ord(ch)
        if 0xD800 <= code <= 0xDFFF:
            out.append("%EF%BF%BD")
            continue
        for b in ch.encode("utf-8"):
            out.append("%" + format(b, "02X"))
    return "".join(out)


def _skip_ws(s: str, p: int, n: int) -> int:
    while p < n and _is_ws(s[p]):
        p += 1
    return p


def process_css(
    css: str,
    base_dir: Optional[str],
    resolve: Callable[[str], Optional[str]],
) -> Tuple[str, List[Dict[str, object]]]:
    """Checks a stylesheet and rewrites it: ``(css, errors)``; ``css`` is only usable when ``errors`` is empty.

    ``base_dir`` is the package folder the stylesheet lives in (``css``; None means ``css``); ``resolve`` gives the built
    address of a package file (``assets/x.svg``) or None. Each error is ``{"code", "message", "line"}``.
    """
    errors: List[Dict[str, object]] = []
    out: List[str] = []
    s = css[1:] if css[:1] == "\ufeff" else css
    n = len(s)

    def at_(p: int) -> str:
        return s[p] if 0 <= p < n else ""

    line_starts = [0]
    for k in range(n):
        if s[k] == "\n":
            line_starts.append(k + 1)

    def line_of(pos: int) -> int:
        lo, hi = 0, len(line_starts) - 1
        while lo < hi:
            mid = (lo + hi + 1) >> 1
            if line_starts[mid] <= pos:
                lo = mid
            else:
                hi = mid - 1
        return lo + 1

    def fail(pos: int, code: str, message: str) -> None:
        if len(errors) < MAX_ERRORS:
            errors.append({"code": code, "message": message, "line": line_of(pos)})

    bd = "css" if base_dir is None else base_dir
    bd = bd.strip("/")

    for k in range(n):
        c = ord(s[k])
        if (c < 0x20 and c not in (9, 10, 12, 13)) or c == 0x7F:
            fail(k, "css_invalid_character", "The stylesheet holds a control character.")
            return "", errors

    def escape_at(p: int) -> Optional[Tuple[str, int]]:
        if at_(p) != "\\" or p + 1 >= n or _is_newline(at_(p + 1)):
            return None
        if _is_hex(at_(p + 1)):
            q = p + 1
            hx = ""
            while q < n and len(hx) < 6 and _is_hex(s[q]):
                hx += s[q]
                q += 1
            if q < n and _is_ws(s[q]):
                q += 2 if (s[q] == "\r" and at_(q + 1) == "\n") else 1
            cp = int(hx, 16)
            ch = "\ufffd" if (cp == 0 or cp > 0x10FFFF or 0xD800 <= cp <= 0xDFFF) else chr(cp)
            return ch, q
        return s[p + 1], p + 2

    def starts_ident(p: int) -> bool:
        c = at_(p)
        if _is_name_start(c):
            return True
        if c == "\\":
            return escape_at(p) is not None
        if c == "-":
            d = at_(p + 1)
            return _is_name_start(d) or d == "-" or (d == "\\" and escape_at(p + 1) is not None)
        return False

    def read_name(p: int) -> Tuple[str, int]:
        value: List[str] = []
        while p < n:
            ch = s[p]
            if _is_name_char(ch):
                value.append(ch)
                p += 1
            elif ch == "\\":
                e = escape_at(p)
                if e is None:
                    break
                value.append(e[0])
                p = e[1]
            else:
                break
        return "".join(value), p

    def skip_trivia(p: int) -> int:
        while p < n:
            if _is_ws(s[p]):
                p += 1
            elif s[p] == "/" and at_(p + 1) == "*":
                end = s.find("*/", p + 2)
                if end == -1:
                    return n
                p = end + 2
            else:
                break
        return p

    def read_string(p: int) -> Tuple[str, int, bool]:
        quote = s[p]
        q = p + 1
        value: List[str] = []
        while q < n:
            ch = s[q]
            if ch == quote:
                return "".join(value), q + 1, True
            if _is_newline(ch):
                return "".join(value), q, False
            if ch == "\\":
                if q + 1 >= n:
                    return "".join(value), n, False
                if _is_newline(s[q + 1]):
                    q += 3 if (s[q + 1] == "\r" and at_(q + 2) == "\n") else 2
                    continue
                e = escape_at(q)
                assert e is not None
                value.append(e[0])
                q = e[1]
                continue
            value.append(ch)
            q += 1
        return "".join(value), n, False

    def check_url(raw: str, at: int) -> Optional[str]:
        value = raw.strip(_URL_TRIM)
        value = value.replace("\t", "").replace("\n", "").replace("\r", "")
        if value.startswith("#") and _FRAGMENT_ID.fullmatch(value):
            return value
        if _DATA.match(value):
            if _DATA_IMAGE.match(value):
                return value
            fail(at, "css_url_external", "A data: address in a stylesheet must be a png, jpeg, gif, webp, avif or svg image.")
            return None
        if value == "" or _SCHEME.match(value) or value[0] in "/\\?#":
            fail(at, "css_url_external", "A url() may only name a file of the package (like ../assets/x.svg), a data: image or a #fragment.")
            return None
        cut = -1
        for idx, chx in enumerate(value):
            if chx in "?#":
                cut = idx
                break
        if cut != -1 and value[cut] == "?":
            fail(at, "css_url_external", "A package address has no query string.")
            return None
        path_part = value if cut == -1 else value[:cut]
        fragment = "" if cut == -1 else value[cut:]
        if fragment != "" and not _FRAGMENT.fullmatch(fragment):
            fail(at, "css_url_external", "A package address may end in a #fragment only.")
            return None
        parts: List[str] = [] if bd == "" else bd.split("/")
        for seg in path_part.split("/"):
            if seg == "" or seg == ".":
                continue
            if seg == "..":
                if len(parts) == 0:
                    fail(at, "css_url_external", "A url() cannot leave the package.")
                    return None
                parts.pop()
            else:
                parts.append(seg)
        full = "/".join(parts)
        if not _PACKAGE_FILE.fullmatch(full) or "//" in full:
            fail(at, "css_url_external", 'The address "' + path_part + '" is not a file in assets/ or fonts/ of the package.')
            return None
        built = resolve(full)
        if built is None:
            fail(at, "css_url_missing", "The package has no file " + full + ".")
            return None
        return built + fragment

    def write_url(address: str) -> None:
        out.append("url(" + css_quote(css_url(address)) + ")")

    # open brackets: [char, is attr(, position]
    open_: List[List[object]] = []
    attr_depth = 0
    stmt = "start"
    imbalance: List[Optional[Tuple[int, str]]] = [None]

    def close_bracket(c: str, at: int) -> None:
        nonlocal attr_depth
        top = open_[-1] if open_ else None
        if top is None or top[0] != _OPENER[c]:
            if imbalance[0] is None:
                imbalance[0] = (at, "A " + c + " closes nothing that this stylesheet opened: every {, [ and ( is closed in the same file.")
            return
        open_.pop()
        if top[1]:
            attr_depth -= 1

    i = 0
    while i < n and len(errors) < MAX_ERRORS:
        ch = s[i]
        if stmt == "start" and len(open_) == 0 and not _is_ws(ch) and not (ch == "/" and at_(i + 1) == "*"):
            stmt = "at" if ch == "@" else "rule"
        if _is_ws(ch):
            j = i
            while j < n and _is_ws(s[j]):
                j += 1
            out.append(s[i:j])
            i = j
        elif ch == "/" and at_(i + 1) == "*":
            end = s.find("*/", i + 2)
            if end == -1:
                fail(i, "css_unterminated_comment", "A comment is never closed.")
                break
            out.append("/**/")
            i = end + 2
        elif ch == '"' or ch == "'":
            sv, snext, sok = read_string(i)
            if not sok:
                fail(i, "css_unterminated_string", "A string is never closed.")
                i = snext
                continue
            out.append(css_quote(sv))
            i = snext
        elif ch == "@":
            if starts_ident(i + 1):
                nm, nxt = read_name(i + 1)
                if _unprefix(nm.lower()) == "import":
                    fail(i, "css_import", "@import is not allowed: put everything in the package's own stylesheets.")
                out.append("@" + _escape_ident(nm))
                i = nxt
            else:
                out.append("@")
                i += 1
        elif ch == "#":
            nm, nxt = read_name(i + 1)
            out.append("#" + ("" if nm == "" else _escape_ident(nm, True)))
            i = i + 1 if nm == "" else nxt
        elif starts_ident(i):
            nm, nxt = read_name(i)
            lower = nm.lower()
            bare = _unprefix(lower)
            if at_(nxt) == "(":
                if bare == "url":
                    p = nxt + 1
                    q = p
                    while p < n and _is_ws(s[p]):
                        p += 1
                    if at_(p) == '"' or at_(p) == "'":
                        sv, snext, sok = read_string(p)
                        r = skip_trivia(snext)
                        if not sok:
                            fail(i, "css_unterminated_string", "A string is never closed.")
                            i = snext
                            continue
                        if at_(r) != ")":
                            fail(i, "css_bad_url", "A url() holds one string and nothing else.")
                            close = s.find(")", r)
                            i = n if close == -1 else close + 1
                            continue
                        built = check_url(sv, i)
                        if built is not None:
                            write_url(built)
                        i = r + 1
                    else:
                        vparts: List[str] = []
                        bad = False
                        r = q
                        closed = False
                        while r < n:
                            d = s[r]
                            if d == ")":
                                closed = True
                                r += 1
                                break
                            if _is_ws(d):
                                after = _skip_ws(s, r, n)
                                if at_(after) == ")":
                                    r = after
                                    continue
                                bad = True
                                r = after
                                continue
                            if d == '"' or d == "'" or d == "(":
                                bad = True
                                r += 1
                                continue
                            if d == "\\":
                                e = escape_at(r)
                                if e is None:
                                    bad = True
                                    r += 1
                                    continue
                                vparts.append(e[0])
                                r = e[1]
                                continue
                            vparts.append(d)
                            r += 1
                        if (not closed) or bad:
                            fail(i, "css_bad_url", "A url() is malformed: write the address in quotes, with nothing else inside the parentheses.")
                        else:
                            built = check_url("".join(vparts), i)
                            if built is not None:
                                write_url(built)
                        i = r
                    continue
                if bare in FORBIDDEN_FUNCTIONS:
                    fail(i, "css_expression" if bare == "expression" else "css_forbidden_function", bare + "() is not allowed.")
                open_.append(["(", bare == "attr", i])
                if bare == "attr":
                    attr_depth += 1
                out.append(_escape_ident(nm) + "(")
                i = nxt + 1
            else:
                if attr_depth > 0 and bare == "url":
                    fail(i, "css_forbidden_function", "attr() cannot be used as an address.")
                if (lower in FORBIDDEN_PROPERTIES or bare in FORBIDDEN_PROPERTIES) and at_(skip_trivia(nxt)) == ":":
                    fail(i, "css_behavior", lower + " is not allowed.")
                elif bare == "progid" or bare == "expression":
                    fail(i, "css_expression" if bare == "expression" else "css_behavior", bare + " is not allowed.")
                out.append(_escape_ident(nm))
                i = nxt
        elif ch in "([{":
            open_.append([ch, False, i])
            out.append(ch)
            i += 1
        elif ch in ")]}":
            close_bracket(ch, i)
            if ch == "}" and len(open_) == 0:
                stmt = "start"
            out.append(ch)
            i += 1
        elif ch == ";":
            if len(open_) == 0 and stmt == "at":
                stmt = "start"
            out.append(ch)
            i += 1
        elif _is_digit(ch):
            j = i
            while j < n and (_is_digit(s[j]) or s[j] == "."):
                j += 1
            out.append(s[i:j])
            i = j
        elif ch == "<":
            fail(i, "css_invalid_character", "A < can only be written inside a string.")
            i += 1
        elif ch == "\\":
            fail(i, "css_invalid_character", "A backslash that escapes nothing.")
            i += 1
        else:
            out.append(ch)
            i += 1

    if len(errors) == 0 and imbalance[0] is not None:
        fail(imbalance[0][0], "css_unbalanced", imbalance[0][1])
    elif len(errors) == 0 and len(open_) > 0:
        top = open_[-1]
        fail(int(top[2]), "css_unbalanced", "A " + str(top[0]) + " is never closed: every {, [ and ( is closed in the same file, so one stylesheet cannot change the next one.")
    if len(errors) == 0 and stmt != "start":
        fail(max(0, n - 1), "css_unfinished", "A stylesheet ends after a rule ({...}) or an at-rule statement (@layer a;): this one ends inside a selector, an at-rule or a lone ;, which would swallow the first rule of the next stylesheet.")
    return ("".join(out) if len(errors) == 0 else ""), errors
