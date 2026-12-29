"""A small safe markdown subset for text blocks: headings, bold, italic, inline code, code fences, lists, links and
paragraphs. All text is escaped first; links are never anchors (the report must hold no external URL): ``[text](url)``
shows as ``text (url)``."""

from __future__ import annotations

import re
from typing import List, Optional, Tuple

_ESC = {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}
_ESC_RE = re.compile(r"[&<>\"']")


def esc(s: str) -> str:
    return _ESC_RE.sub(lambda m: _ESC[m.group(0)], s)


def _inline(text: str) -> str:
    codes: List[str] = []

    def keep_code(m: "re.Match[str]") -> str:
        codes.append(f"<code>{m.group(1)}</code>")
        return f"\u0000{len(codes) - 1}\u0000"

    s = re.sub(r"`([^`]+)`", keep_code, esc(text))
    s = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", lambda m: f"{m.group(1)} ({m.group(2)})", s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"__([^_]+)__", r"<strong>\1</strong>", s)
    s = re.sub(r"(^|[^*\w])\*([^*\s][^*]*)\*(?!\*)", r"\1<em>\2</em>", s, flags=re.ASCII)
    s = re.sub(r"(^|[^_\w])_([^_\s][^_]*)_(?!\w)", r"\1<em>\2</em>", s, flags=re.ASCII)
    return re.sub(r"\u0000(\d+)\u0000", lambda m: codes[int(m.group(1))], s)


_HEADING = re.compile(r"(#{1,6})\s+(.*)")
_UL = re.compile(r"\s*[-*+]\s+(.*)")
_OL = re.compile(r"\s*\d+[.)]\s+(.*)", re.ASCII)


def render_markdown(markdown: str) -> str:
    lines = re.sub(r"\r\n?", "\n", markdown).split("\n")
    out: List[str] = []
    para: List[str] = []
    lst: Optional[Tuple[str, List[str]]] = None

    def flush_para() -> None:
        nonlocal para
        if para:
            out.append(f"<p>{_inline(' '.join(para))}</p>")
        para = []

    def flush_list() -> None:
        nonlocal lst
        if lst:
            tag, items = lst
            out.append(f"<{tag}>" + "".join(f"<li>{_inline(i)}</li>" for i in items) + f"</{tag}>")
        lst = None

    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("```"):
            flush_para()
            flush_list()
            code: List[str] = []
            i += 1
            while i < len(lines) and not lines[i].startswith("```"):
                code.append(lines[i])
                i += 1
            out.append(f"<pre><code>{esc(chr(10).join(code))}</code></pre>")
            i += 1
            continue
        h = _HEADING.fullmatch(line)
        ul = _UL.fullmatch(line)
        ol = _OL.fullmatch(line)
        if h:
            flush_para()
            flush_list()
            out.append(f"<h{len(h[1])}>{_inline(h[2].strip())}</h{len(h[1])}>")
        elif ul or ol:
            flush_para()
            tag = "ul" if ul else "ol"
            if lst and lst[0] != tag:
                flush_list()
            if lst is None:
                lst = (tag, [])
            lst[1].append((ul or ol)[1])  # type: ignore[index]
        elif line.strip() == "":
            flush_para()
            flush_list()
        else:
            flush_list()
            para.append(line.strip())
        i += 1
    flush_para()
    flush_list()
    return "\n".join(out)
