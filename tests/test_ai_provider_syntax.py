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
    """What an f-string does that only Python 3.12 accepts: inside a replacement field (``{...}``) a backslash, a comment, the quote of an enclosing f-string
    (anywhere in the text of the field, also in a nested string or f-string; for a triple-quoted f-string its triple quote), and a line break when the
    enclosing f-string is single-quoted."""
    found: list[str] = []
    stack: list[str] = []  # the opening quote (without the prefix) of each open f-string

    def check(tok: tokenize.TokenInfo, enclosing: list[str]) -> None:
        if not enclosing:
            return
        line = tok.start[0]
        if "\\" in tok.string:
            found.append(f"line {line}: a backslash inside an f-string expression")
        if tok.type == tokenize.COMMENT:
            found.append(f"line {line}: a comment inside an f-string expression")
        for quote in enclosing:
            if quote in tok.string:
                found.append(f"line {line}: the quote {quote} of an enclosing f-string used inside its expression")
            if len(quote) == 1 and (tok.type in (tokenize.NL, tokenize.NEWLINE) or "\n" in tok.string):
                found.append(f"line {line}: a line break inside the expression of a single-quoted f-string")

    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type == tokenize.FSTRING_END:
            check(tok, stack[:-1])
            stack.pop()
            continue
        if tok.type == tokenize.FSTRING_MIDDLE:
            check(tok, stack[:-1])  # the literal text of the innermost f-string is not its own expression
            continue
        # any other token inside an f-string is in the expression of the innermost one (and of every enclosing one)
        check(tok, list(stack))
        if tok.type == tokenize.FSTRING_START:
            stack.append(tok.string.lstrip("rRbBfF"))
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


#: (source, how many findings at least, a word of the finding): what the scanner must flag.
FLAGGED = {
    "a backslash in the expression": ("x = f\"{'\\n'.join(y)}\"\n", "backslash"),
    "the enclosing quote anywhere in the expression": ("x = f'{\"don't\"}'\n", "enclosing"),
    "a line break in the expression of a single-quoted f-string": ("x = f'{y +\n 1}'\n", "line break"),
    "triple quotes nested in an f-string": ('x = f"{f\"\"\"x\"\"\"}"\n', "enclosing"),
    "the same quote nested": ('x = f"{f\"x\"}"\n', "enclosing"),
    "a comment in the expression": ('x = f"""{y # c\n}"""\n', "comment"),
}

#: What is fine on Python 3.10: different quotes, a triple-quoted f-string with a single quote inside, a format spec with a field.
ALLOWED = {
    "plain": 'x = f"{y}"\n',
    "another quote nested": "x = f\"{f'{y}'}\"\n",
    "a string of the other quote": "x = f'{\"a\"}'\n",
    "a single quote in a triple-quoted f-string": 'x = f"""{y["k"]}"""\n',
    "a format spec with a field": 'x = f"{y:>{w}}"\n',
    "a backslash in the literal part": 'x = f"a\\n{y}"\n',
}


@pytest.mark.parametrize("name", FLAGGED)
def test_the_scanner_flags(name: str) -> None:
    source, word = FLAGGED[name]
    found = pep701_uses(source)
    assert found, f"not flagged: {source!r}"
    assert any(word in f for f in found), found


@pytest.mark.parametrize("name", ALLOWED)
def test_the_scanner_lets_pass(name: str) -> None:
    assert pep701_uses(ALLOWED[name]) == []
