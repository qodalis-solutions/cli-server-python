"""Cutting a long text in the middle (spec section 4.3: 20000 characters to the model, 1 MiB stored, 4000 in an event)."""

from __future__ import annotations


def _cut_line(cut: int) -> str:
    return f"\n[... {cut} characters cut ...]\n"


def truncate_middle(text: str, limit: int) -> tuple[str, bool]:
    """A text of at most ``limit`` characters is returned as it is.  A longer one keeps its first and last parts with a line between them that says how
    many characters were cut; the result is exactly ``limit`` long (the first part is one longer than the last when the room is odd).  Characters are
    code points (Node counts UTF-16 units: the two differ only for text outside the basic plane).  Returns ``(text, truncated)``."""
    if len(text) <= limit:
        return text, False
    # The line holds the number it reports, so its size is found by settling the number
    cut = len(text) - limit
    for _ in range(4):
        cut = len(text) - max(0, limit - len(_cut_line(cut)))
    kept = max(0, limit - len(_cut_line(cut)))
    head = -(-kept // 2)
    tail = kept - head
    return text[:head] + _cut_line(len(text) - kept) + (text[len(text) - tail:] if tail > 0 else ""), True
