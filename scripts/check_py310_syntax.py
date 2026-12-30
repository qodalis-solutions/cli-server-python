"""Flags syntax that only parses on Python 3.12+ (the packages declare ``>=3.10``): an f-string that reuses its own quote inside a replacement field,
a backslash in a replacement field, and PEP 695 (``type X = ...``, ``def f[T]``, ``class C[T]``).  CI also compiles every file with 3.10 (``compileall``);
this check does the same where only a newer interpreter is at hand.  Usage: ``python scripts/check_py310_syntax.py [paths...]`` (default: src plugins packages)."""

from __future__ import annotations

import ast
import io
import sys
import tokenize
from pathlib import Path

FSTRING_START = getattr(tokenize, "FSTRING_START", None)
FSTRING_END = getattr(tokenize, "FSTRING_END", None)


def quote_of(text: str) -> str:
    body = text.lstrip("rRbBfFuU")
    return body[:3] if body[:3] in ('"""', "'''") else body[:1]


def check(path: Path) -> list[str]:
    source = path.read_text(encoding="utf-8")
    problems: list[str] = []
    try:
        tree = ast.parse(source)
    except SyntaxError as err:
        return [f"{path}:{err.lineno}: {err.msg}"]
    for node in ast.walk(tree):
        if type(node).__name__ == "TypeAlias" or getattr(node, "type_params", None):
            problems.append(f"{path}:{node.lineno}: PEP 695 syntax needs Python 3.12")
    if FSTRING_START is None:  # an interpreter older than 3.12 already refuses these at parse time
        return problems
    stack: list[str] = []
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type == FSTRING_START:
            q = quote_of(tok.string)
            if stack and any(q.startswith(o) for o in stack):
                problems.append(f"{path}:{tok.start[0]}: an f-string inside an f-string reuses the quote {q}")
            stack.append(quote_of(tok.string))
        elif tok.type == FSTRING_END:
            stack.pop()
        elif stack and tok.type == tokenize.STRING:
            q = quote_of(tok.string)
            if any(q.startswith(o) for o in stack):
                problems.append(f"{path}:{tok.start[0]}: a string inside an f-string reuses the quote {q}")
        elif stack and tok.type == tokenize.OP and "\\" in tok.string:
            problems.append(f"{path}:{tok.start[0]}: a backslash in an f-string field")
    return problems


def main(argv: list[str]) -> int:
    roots = [Path(p) for p in argv] or [Path("src"), Path("plugins"), Path("packages")]
    problems: list[str] = []
    for root in roots:
        for path in ([root] if root.is_file() else sorted(root.rglob("*.py"))):
            if any(part in (".venv", "node_modules", "__pycache__") for part in path.parts):
                continue
            problems.extend(check(path))
    for p in problems:
        print(p)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
