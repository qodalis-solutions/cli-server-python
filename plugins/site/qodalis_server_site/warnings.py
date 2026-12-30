"""The warnings of a build as they are stored (CHOICES.md, P4-11)."""

from __future__ import annotations

MAX_WARNINGS = 100
MAX_WARNING_LENGTH = 500


def _strip_controls(text: str) -> str:
    # C0 (U+0000..U+001F), DEL and C1 (U+007F..U+009F): NUL and line breaks included
    return "".join(ch for ch in text if not (ord(ch) <= 0x1F or 0x7F <= ord(ch) <= 0x9F))


def clean_warnings(items: list) -> list:
    """No control characters, each text at most 500 code points, at most 100 lines; with more than 100 the first 99
    are kept and one last line ``… and N more`` (N = total - 99) says how many were left out."""
    cut = [_strip_controls(w)[:MAX_WARNING_LENGTH] for w in items]
    if len(cut) <= MAX_WARNINGS:
        return cut
    keep = MAX_WARNINGS - 1
    return cut[:keep] + [f"… and {len(cut) - keep} more"]
