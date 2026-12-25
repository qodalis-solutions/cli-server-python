"""Builds the command line of a template (contract section 22.3): the line is split into words first and each rendered value goes inside its word, so a value
never adds a word or a flag."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional, Sequence

from .shell_words import quote_shell_word

__all__ = ["COMMAND_FLAG_MESSAGE", "COMMAND_MARK", "assemble_command_line"]

#: Stands for one rendered expression in the skeleton of a command line.
COMMAND_MARK = "\u0001"

COMMAND_FLAG_MESSAGE = "a value cannot be a flag: write the flag in the line itself, and give the value as its own word"

_NUMBER = re.compile(r"-?\d+(\.\d+)?\Z")


@dataclass
class _Word:
    raw: str
    text: str


def _closing(text: str, start: int) -> int:
    """Index of the quote closing the one at ``start``, or -1 (in double quotes ``\\"`` and ``\\\\`` are escapes): the rule of ``split_shell_words``."""
    quote = text[start]
    i = start + 1
    while i < len(text):
        if quote == '"' and text[i] == "\\" and text[i + 1:i + 2] in ('"', "\\"):
            i += 2
            continue
        if text[i] == quote:
            return i
        i += 1
    return -1


def _words_of(skeleton: str) -> list[_Word]:
    """The words of a skeleton, split as ``split_shell_words`` does, each with its raw text and its unquoted text (marks kept)."""
    words: list[_Word] = []
    current = ""
    start = -1
    i = 0
    n = len(skeleton)
    while i < n:
        ch = skeleton[i]
        if ch == "\\" and i + 1 < n:
            if start < 0:
                start = i
            i += 1
            current += skeleton[i]
            i += 1
            continue
        end = _closing(skeleton, i) if ch in ('"', "'") else -1
        if end != -1:
            if start < 0:
                start = i
            inner = skeleton[i + 1:end]
            current += re.sub(r'\\(["\\])', r"\1", inner) if ch == '"' else inner
            i = end + 1
            continue
        if ch.isspace():
            if start >= 0:
                words.append(_Word(skeleton[start:i], current))
            current = ""
            start = -1
        else:
            if start < 0:
                start = i
            current += ch
        i += 1
    if start >= 0:
        words.append(_Word(skeleton[start:], current))
    return words


def assemble_command_line(skeleton: str, values: Sequence[str]) -> tuple[str, bool]:
    """``skeleton`` is the line with :data:`COMMAND_MARK` where an expression stood, ``values`` their rendered texts in order.  A word that is one expression
    alone and renders to text starting with ``-`` that is not a number is a flag the value would add: the second item is True (the step fails).  A word that is
    one expression alone and renders to nothing is left out.  Words with values are quoted so that the executor reads each back as one word; words without
    keep their text."""
    taken = 0
    out: list[str] = []
    for word in _words_of(skeleton):
        parts = word.text.split(COMMAND_MARK)
        marks = len(parts) - 1
        if marks == 0:
            out.append(word.raw)
            continue
        text = parts[0]
        given: list[str] = []
        for part in parts[1:]:
            value = values[taken] if taken < len(values) else ""
            taken += 1
            given.append(value)
            text += value + part
        sole = marks == 1 and all(p == "" for p in parts)
        if sole and given[0] == "":
            continue
        if sole and given[0].startswith("-") and not _NUMBER.match(given[0]):
            return "", True
        out.append(quote_shell_word(text) or '""')
    return " ".join(out), False
