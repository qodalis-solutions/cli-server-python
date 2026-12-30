"""``diff_block(before, after, language)``: the diff output block of two texts, for the dry run (preview) of a tool that saves something.  The same text as
the Node ``diffBlock`` for the same input."""

from __future__ import annotations

from typing import Any

from .secrets import redact_secret_values

#: Lines of unchanged text kept around a change.
CONTEXT = 3
#: Above this many lines on each side the texts are shown as replaced as a whole (the line comparison is quadratic).
MAX_LINES = 2000


def _lines_of(text: str) -> list[str]:
    if text == "":
        return []
    lines = text.replace("\r\n", "\n").split("\n")
    if lines[-1] == "":
        lines.pop()
    return lines


def _edits(a: list[str], b: list[str]) -> list[tuple[str, str]]:
    """The line edits turning ``a`` into ``b`` (longest common subsequence): ``(op, line)`` with ``op`` ``" "``, ``"-"`` or ``"+"``."""
    if len(a) > MAX_LINES or len(b) > MAX_LINES:
        return [*(("-", line) for line in a), *(("+", line) for line in b)]
    table = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in range(len(a) - 1, -1, -1):
        for j in range(len(b) - 1, -1, -1):
            table[i][j] = table[i + 1][j + 1] + 1 if a[i] == b[j] else max(table[i + 1][j], table[i][j + 1])
    out: list[tuple[str, str]] = []
    i = j = 0
    while i < len(a) and j < len(b):
        if a[i] == b[j]:
            out.append((" ", a[i]))
            i += 1
            j += 1
        elif table[i + 1][j] >= table[i][j + 1]:
            out.append(("-", a[i]))
            i += 1
        else:
            out.append(("+", b[j]))
            j += 1
    out += [("-", line) for line in a[i:]]
    out += [("+", line) for line in b[j:]]
    return out


def diff_block(before: str, after: str, language: str) -> dict[str, Any]:
    """A diff block of ``before`` against ``after``: unified text (``" "`` kept, ``-`` removed, ``+`` added, ``@@`` between far-apart changes, three lines of
    context).  A value the server must never print (a registered secret) is masked on both sides, so a diff of text that holds ``secret://`` references shows
    the references and one that holds a resolved value shows the mask.  ``language`` names what the texts are (``yaml``, ``json``); it is the block's title.
    Equal texts give ``(no changes)``."""
    everything = _edits(_lines_of(redact_secret_values(before)), _lines_of(redact_secret_values(after)))
    changed = [i for i, (op, _) in enumerate(everything) if op != " "]
    if not changed:
        return {"type": "diff", "value": "(no changes)", "title": language}
    keep: set[int] = set()
    for i in changed:
        keep.update(range(max(0, i - CONTEXT), min(len(everything) - 1, i + CONTEXT) + 1))
    out: list[str] = []
    previous = -2
    for i, (op, line) in enumerate(everything):
        if i not in keep:
            continue
        if i != previous + 1 and previous != -2:
            out.append("@@")
        out.append(f"{op}{line}")
        previous = i
    return {"type": "diff", "value": "\n".join(out), "title": language}


__all__ = ["diff_block"]
