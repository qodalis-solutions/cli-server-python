#!/usr/bin/env python3
"""Prints every public identifier of the server packages, one per line, sorted.

Static (ast), so it needs no imports. A line is ``<module path>:<Name>`` for a module-level public
class, function or constant, ``<module path>:<Class>.<member>`` for a public method or attribute of a
public class, and ``<module path>:__all__.<Name>`` for a name listed in ``__all__``.
The packages are the root package, the abstractions package and every plugin package, wherever they are.
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def package_roots() -> list[Path]:
    roots: list[Path] = []
    for pattern in ("src/*", "packages/abstractions/src/*", "plugins/*/*"):
        for p in sorted(ROOT.glob(pattern)):
            if p.is_dir() and (p / "__init__.py").exists():
                roots.append(p)
    return roots


def public(name: str) -> bool:
    return not name.startswith("_")


def targets(node: ast.AST) -> list[str]:
    names: list[str] = []
    if isinstance(node, ast.Assign):
        for t in node.targets:
            if isinstance(t, ast.Name):
                names.append(t.id)
    elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        names.append(node.target.id)
    return names


def members(cls: ast.ClassDef) -> list[str]:
    out: list[str] = []
    for item in cls.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out.append(item.name)
        elif isinstance(item, ast.ClassDef):
            out.append(item.name)
        else:
            out.extend(targets(item))
    return [m for m in out if public(m)]


def module_lines(path: Path, modname: str) -> list[str]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError:
        return []
    lines: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and public(node.name):
            lines.append(f"{modname}:{node.name}")
            for m in members(node):
                lines.append(f"{modname}:{node.name}.{m}")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and public(node.name):
            lines.append(f"{modname}:{node.name}")
        else:
            for n in targets(node):
                if n == "__all__" and isinstance(getattr(node, "value", None), (ast.List, ast.Tuple)):
                    for el in node.value.elts:  # type: ignore[union-attr]
                        if isinstance(el, ast.Constant) and isinstance(el.value, str):
                            lines.append(f"{modname}:__all__.{el.value}")
                elif public(n):
                    lines.append(f"{modname}:{n}")
    return lines


def main() -> int:
    lines: list[str] = []
    for root in package_roots():
        for path in sorted(root.rglob("*.py")):
            if "__pycache__" in path.parts or "tests" in path.parts:
                continue
            rel = path.relative_to(root.parent).with_suffix("")
            parts = list(rel.parts)
            if parts[-1] == "__init__":
                parts = parts[:-1]
            lines.extend(module_lines(path, ".".join(parts)))
            # the module itself is a public name
            lines.append(f"{'.'.join(parts)}:")
    sys.stdout.write("\n".join(sorted(set(lines))) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
