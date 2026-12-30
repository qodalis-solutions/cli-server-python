"""Markdown-lite: the small Markdown dialect for the values of collections, and plain text as paragraphs.

A port of the engine's ``mdlite.ts`` and ``plainTextHtml`` (vectors: ``tests/fixtures/site/markdown-lite.json``).  It
emits only its own tags and escapes everything else; every function is one forward scan (no backtracking over the rest
of the text).  Blank is U+0020 and U+0009 only; letters and digits are ASCII.
"""

from __future__ import annotations

import re
from typing import Callable

from .dynamic import esc, scrub

_FOLD = {c: c + 32 for c in range(0x41, 0x5B)}
_BAD_URL_CHAR = re.compile(r"[\x00-\x20\x7f\\]")
_ESCAPABLE = "\\`*[]()!#_>~"
_SPECIAL = re.compile(r"[\\`*!\[]")
_LABEL_STOP = re.compile(r"[\]\n]")
_URL_STOP = re.compile(r"[)\x00-\x20\x7f]")
_HEADING = re.compile(r"(#{1,6}) +([^ \t].*)\Z", re.S)
_RULE = re.compile(r"(?:-{3,}|\*{3,}|_{3,})[ \t]*\Z")
_ORDERED = re.compile(r"[0-9]{1,9}\. ")


def _starts_ascii(u: str, prefix: str) -> bool:
    """True when ``u`` starts with ``prefix`` (lower case), comparing ASCII letters without case."""
    return len(u) >= len(prefix) and u[:len(prefix)].translate(_FOLD) == prefix


def is_lite_url(u: str, mail: bool) -> bool:
    """http(s) and root-relative addresses (not ``//``), and mailto when ``mail``; no space, control character or backslash."""
    if _BAD_URL_CHAR.search(u):
        return False
    if u[:1] == "/":
        return u[1:2] != "/"
    for prefix in (("http://", "https://", "mailto:") if mail else ("http://", "https://")):
        if _starts_ascii(u, prefix):
            return len(u) > len(prefix)
    return False


def _stopper(s: str, pattern: re.Pattern) -> Callable[[int], int]:
    """The index of the first stop character at or after ``p`` (or the length), remembering the last answer."""
    state = [-1, -1]  # from, stop

    def stop(p: int) -> int:
        if state[0] != -1 and state[0] <= p <= state[1]:
            return state[1]
        m = pattern.search(s, p)
        i = m.start() if m else len(s)
        state[0], state[1] = p, i
        return i

    return stop


def _inline(s: str, depth: int, links: bool) -> str:
    out: list[str] = []
    n = len(s)
    i = 0
    label_stop = _stopper(s, _LABEL_STOP)
    url_stop = _stopper(s, _URL_STOP)

    def span(open_: int) -> tuple[int, int] | None:
        le = label_stop(open_ + 1)
        if le >= n or s[le] != "]" or s[le + 1:le + 2] != "(":
            return None
        ue = url_stop(le + 2)
        return (le, ue) if ue < n and s[ue] == ")" else None

    while i < n:
        c = s[i]
        nxt = s[i + 1:i + 2]
        if c == "\\" and i + 1 < n and nxt in _ESCAPABLE:
            out.append(esc(nxt))
            i += 2
        elif c == "`":
            j = s.find("`", i + 1)
            if j > i + 1:
                out.append(f"<code>{esc(s[i + 1:j])}</code>")
                i = j + 1
            else:
                out.append("`")
                i += 1
        elif c == "*" and nxt == "*":
            j = s.find("**", i + 2)
            if depth < 3 and j > i + 2 and s[i + 2] != " " and s[j - 1] != " ":
                out.append(f"<strong>{_inline(s[i + 2:j], depth + 1, links)}</strong>")
                i = j + 2
            else:
                out.append("**")
                i += 2
        elif c == "*":
            j = s.find("*", i + 1)
            if depth < 3 and j > i + 1 and nxt != " " and s[j - 1] != " ":
                out.append(f"<em>{_inline(s[i + 1:j], depth + 1, links)}</em>")
                i = j + 1
            else:
                out.append("*")
                i += 1
        elif c == "!" and nxt == "[":
            m = span(i + 1)
            if m and is_lite_url(s[m[0] + 2:m[1]], False):
                out.append(f'<img src="{esc(s[m[0] + 2:m[1]])}" alt="{esc(s[i + 2:m[0]])}" loading="lazy" decoding="async">')
                i = m[1] + 1
            elif m:
                out.append(esc(s[i:m[1] + 1]))
                i = m[1] + 1
            else:
                out.append("!")
                i += 1
        elif c == "[" and links:
            m = span(i)
            url = s[m[0] + 2:m[1]] if m else ""
            if m and m[0] > i + 1 and is_lite_url(url, True):
                external = _starts_ascii(url, "http:") or _starts_ascii(url, "https:")
                rel = ' rel="noopener"' if external else ""
                out.append(f'<a href="{esc(url)}"{rel}>{_inline(s[i + 1:m[0]], depth + 1, False)}</a>')
                i = m[1] + 1
            elif m:
                out.append(esc(s[i:m[1] + 1]))
                i = m[1] + 1
            else:
                out.append("[")
                i += 1
        else:
            # A run of characters that start nothing, escaped at once.
            m2 = _SPECIAL.search(s, i + 1)
            j = m2.start() if m2 else n
            out.append(esc(s[i:j]))
            i = j
    return "".join(out)


def _trim(s: str) -> str:
    return s.strip(" \t")


def _all_blank(s: str) -> bool:
    return not s.strip(" \t")


def _is_fence(l: str) -> bool:
    return l.startswith("```")


def _is_fence_end(l: str) -> bool:
    return _is_fence(l) and _all_blank(l[3:])


def _heading_of(l: str) -> tuple[int, str] | None:
    m = _HEADING.match(l)
    return (len(m.group(1)), m.group(2)) if m else None


def _is_rule(l: str) -> bool:
    return _RULE.match(l) is not None


def _bullet_of(l: str) -> str | None:
    return l[2:] if l[:1] in ("-", "*", "+") and l[1:2] == " " else None


def _ordered_of(l: str) -> str | None:
    m = _ORDERED.match(l)
    return l[m.end():] if m else None


def _starts_block(l: str) -> bool:
    return (_is_fence(l) or _heading_of(l) is not None or _is_rule(l) or l[:1] == ">"
            or _bullet_of(l) is not None or _ordered_of(l) is not None)


def render_markdown_lite(text: str) -> str:
    """Markdown-lite to HTML.  Blocks: paragraphs, headings ``#``..``######`` (as h2..h6), rules, ``>`` quotes, bullet
    and numbered lists (one-line items), fenced code.  Inline: code, strong, em, links, images and backslash escapes.
    Anything else, raw HTML included, is escaped text; a link or image with a refused address stays escaped text."""
    lines = scrub(text if isinstance(text, str) else "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    i = 0
    count = len(lines)
    while i < count:
        line = lines[i]
        head = _heading_of(line)
        if _all_blank(line):
            i += 1
        elif _is_fence(line):
            body: list[str] = []
            i += 1
            while i < count and not _is_fence_end(lines[i]):
                body.append(lines[i])
                i += 1
            i += 1
            out.append(f"<pre><code>{esc(chr(10).join(body))}</code></pre>")
        elif head:
            level = min(head[0] + 1, 6)
            out.append(f"<h{level}>{_inline(_trim(head[1]), 0, True)}</h{level}>")
            i += 1
        elif _is_rule(line):
            out.append("<hr>")
            i += 1
        elif line[:1] == ">":
            paras: list[list[str]] = [[]]
            while i < count and lines[i][:1] == ">":
                inner = lines[i][2:] if lines[i][1:2] == " " else lines[i][1:]
                if _all_blank(inner):
                    paras.append([])
                else:
                    paras[-1].append(_trim(inner))
                i += 1
            body_html = "".join(f"<p>{_inline(chr(10).join(p), 0, True)}</p>" for p in paras if p)
            out.append(f"<blockquote>{body_html}</blockquote>")
        elif _bullet_of(line) is not None or _ordered_of(line) is not None:
            of = _bullet_of if _bullet_of(line) is not None else _ordered_of
            tag = "ul" if of is _bullet_of else "ol"
            items: list[str] = []
            item = of(lines[i])
            while i < count and item is not None:
                items.append(f"<li>{_inline(_trim(item), 0, True)}</li>")
                i += 1
                item = of(lines[i]) if i < count else None
            out.append(f"<{tag}>{''.join(items)}</{tag}>")
        else:
            para: list[str] = []
            while i < count and not _all_blank(lines[i]) and (not para or not _starts_block(lines[i])):
                para.append(_trim(lines[i]))
                i += 1
            out.append(f"<p>{_inline(chr(10).join(para), 0, True)}</p>")
    return "".join(out)


def plain_text_html(s: str) -> str:
    """Paragraphs and line breaks of plain text, escaped: runs of two or more line feeds separate paragraphs, a single
    one is ``<br>``; each paragraph loses spaces, tabs and line feeds at both ends and empty ones are dropped."""
    text = scrub(s if isinstance(s, str) else "").replace("\r\n", "\n").replace("\r", "\n")
    out: list[str] = []
    n = len(text)
    i = 0
    while i < n:
        j = text.find("\n\n", i)
        if j == -1:
            j = n
        part = text[i:j].strip(" \t\n")
        if part:
            out.append("<p>" + esc(part).replace("\n", "<br>") + "</p>")
        while j < n and text[j] == "\n":
            j += 1
        i = j
    return "".join(out)
