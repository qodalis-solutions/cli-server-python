"""The words of a ``todo`` command line, read the way the commands mean them.  The server's own parser stores one value per flag and takes the
word after ``-l`` for it, so ``edit RB-1 "New title" -l +ui -bug`` would lose ``-bug`` and, with two values, leave ``+x`` in the positionals.  The
commands read the line itself with this: shell words, flags by name or short form, a flag that holds a list (``-l``, ``-a``) and signs.

A ``LineSpec`` is a dict ``{"values": [...], "lists": [...], "bools": [...], "short": {"l": "label"}}`` (missing keys are empty); a ``ParsedLine`` is
a dict ``{"positionals": [...], "values": {...}, "lists": {...}, "bools": set, "unknown": [...]}``; ``signed`` answers ``{"add": [...], "remove": [...]}``."""

from __future__ import annotations

import re
from typing import Any, Mapping, Optional, Sequence

from qodalis_cli_server_abstractions import split_shell_words

__all__ = ["parse_line", "signed", "split_list", "words_after"]

_LONG = re.compile(r"^--([A-Za-z][\w-]*)(?:=([\s\S]*))?$", re.ASCII)
_SHORT = re.compile(r"^-([A-Za-z])$")
#: A word that is a signed list value (``+ui``, ``-bug``, ``-@ann``), as opposed to a flag.
_SIGNED = re.compile(r"^[+-][^\s-]")


def words_after(raw_command: Optional[str], names: Sequence[str]) -> list[str]:
    """The words after the sub-command in the raw line: the first word that is the sub-command (or one of its names) after the command word.
    Without a raw line (a caller that sent only ``args``) there are none."""
    words = split_shell_words(raw_command or "")
    lowered = [n.lower() for n in names]
    at = next((i for i, w in enumerate(words) if i > 0 and w.lower() in lowered), -1)
    return [] if at < 0 else words[at + 1 :]


def parse_line(words: Sequence[str], spec: Mapping[str, Any]) -> dict[str, Any]:
    values_names = list(spec.get("values") or [])
    list_names = list(spec.get("lists") or [])
    bool_names = list(spec.get("bools") or [])
    short = dict(spec.get("short") or {})
    out: dict[str, Any] = {"positionals": [], "values": {}, "lists": {}, "bools": set(), "unknown": []}

    def is_short_flag(w: str) -> bool:
        m = _SHORT.match(w)
        return bool(m) and m.group(1) in short

    def stops(w: str) -> bool:
        return w == "--" or bool(_LONG.match(w)) or is_short_flag(w)

    def flag_of(word: str) -> Optional[tuple[str, Optional[str]]]:
        m = _LONG.match(word)
        if m:
            return m.group(1).lower(), m.group(2)
        s = _SHORT.match(word)
        return (short[s.group(1)], None) if s and s.group(1) in short else None

    n = len(words)
    i = 0
    while i < n:
        word = words[i]
        if word == "--":
            out["positionals"].extend(words[i + 1 :])
            break
        flag = flag_of(word)
        if flag is None:
            # A word, or a short flag that is not ours (``-x``: a title may start with a dash)
            out["positionals"].append(word)
            i += 1
            continue
        name, inline = flag
        if name in bool_names:
            out["bools"].add(name)
        elif name in list_names:
            items = out["lists"].setdefault(name, [])
            if inline is not None:
                items.append(inline)
            elif i + 1 < n and not stops(words[i + 1]):
                i += 1
                items.append(words[i])
                # More values only when they are signed: ``-l +ui -bug``
                while i + 1 < n and _SIGNED.match(words[i + 1]) and not stops(words[i + 1]):
                    i += 1
                    items.append(words[i])
        elif name in values_names:
            if inline is not None:
                out["values"][name] = inline
            elif i + 1 < n and not stops(words[i + 1]):
                i += 1
                out["values"][name] = words[i]
            else:
                out["values"][name] = ""
        else:
            # ``--name=value`` is reported by its name
            out["unknown"].append(f"--{name}")
        i += 1
    return out


def split_list(items: Optional[Sequence[str]]) -> list[str]:
    """The values of a list flag split at commas and cleaned."""
    return [p for p in (part.strip() for v in (items or []) for part in v.split(",")) if p]


def signed(items: Optional[Sequence[str]], person: bool = False) -> dict[str, list[str]]:
    """Splits signed values into what to add and what to remove: ``['+ui', '-bug', 'x']`` -> add ``ui``, ``x``; remove ``bug``.  The ``@`` of a
    person is dropped."""
    out: dict[str, list[str]] = {"add": [], "remove": []}
    for raw in split_list(items):
        sign = "-" if raw[0] == "-" else "+"
        name = raw[1:] if raw[0] in "+-" else raw
        if person:
            name = re.sub(r"^@", "", name)
        if not name:
            continue
        out["remove" if sign == "-" else "add"].append(name)
    return out
