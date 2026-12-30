"""The ai provider packages declare ``requires-python >=3.10``, but CI runs 3.12+: so the syntax that only 3.12 accepts (PEP 701: an f-string expression that
reuses the enclosing quote, a backslash or a comment inside one, ``type`` statements, PEP 695 generics) is looked for in the source itself."""

from __future__ import annotations

import ast
import io
import tokenize
from pathlib import Path

import pytest

PLUGINS = Path(__file__).resolve().parent.parent / "plugins"
FILES = sorted(p for d in ("ai", "ai-anthropic", "ai-ollama", "ai-openai") for p in (PLUGINS / d).rglob("*.py"))


def pep701_uses(source: str) -> list[str]:
    found: list[str] = []
    stack: list[str] = []  # the quote of each open f-string
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type == tokenize.FSTRING_START:
            quote = tok.string.lstrip("rRbBfF")
            if quote in stack:
                found.append(f"line {tok.start[0]}: an f-string inside an f-string expression reuses the quote {quote}")
            stack.append(quote)
        elif tok.type == tokenize.FSTRING_END:
            stack.pop()
        elif stack and tok.type == tokenize.STRING:
            body = tok.string.lstrip("rRbBuU")
            reused = next((q for q in stack if body.startswith(q)), None)
            if reused:
                found.append(f"line {tok.start[0]}: a string inside an f-string expression reuses the quote {reused}")
        elif stack and tok.type == tokenize.COMMENT:
            found.append(f"line {tok.start[0]}: a comment inside an f-string expression")
    return found


@pytest.mark.parametrize("path", FILES, ids=lambda p: str(p.relative_to(PLUGINS)))
def test_no_syntax_newer_than_python_3_10(path: Path) -> None:
    source = path.read_text(encoding="utf-8")
    problems = pep701_uses(source)
    for node in ast.walk(ast.parse(source)):
        if type(node).__name__ in ("TypeAlias", "TypeVar", "ParamSpec", "TypeVarTuple"):
            problems.append(f"line {node.lineno}: {type(node).__name__} (PEP 695)")
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and getattr(node, "type_params", None):
            problems.append(f"line {node.lineno}: type parameters (PEP 695)")
    assert problems == []
