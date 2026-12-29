#!/usr/bin/env python3
"""Maps every public identifier of 3.0.0 (``identifiers-3.0.0.txt``) through the rename rules and checks it exists in 3.1.0
(``identifiers-3.1.0.txt``, written by ``export_identifiers.py``).  A 3.0.0 name that is gone must be listed in ``removed-identifiers.txt``
(the dashboard aliases the release removes); a 3.1.0 name that no 3.0.0 name maps to must be listed in ``added-identifiers.txt``.
Exit 0 when both lists are exact.  Run: ``python scripts/rename-qd/check_identifiers.py`` (after ``export_identifiers.py > identifiers-3.1.0.txt``)."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

spec = importlib.util.spec_from_file_location("codemod", HERE / "codemod.py")
codemod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
sys.argv = sys.argv[:1]
spec.loader.exec_module(codemod)  # type: ignore[union-attr]


def read(name: str) -> list[str]:
    p = HERE / name
    return [l.strip() for l in p.read_text(encoding="utf-8").splitlines() if l.strip() and not l.startswith("#")] if p.exists() else []


def main() -> int:
    old = read("identifiers-3.0.0.txt")
    new = set(read("identifiers-3.1.0.txt"))
    removed = set(read("removed-identifiers.txt"))
    added = set(read("added-identifiers.txt"))
    snake = set(read("renamed-snake-names.txt"))
    mapped = {}
    for line in old:
        mapped[line] = codemod.transform(line, "src/x.py", snake, set())
    expected = set(mapped.values())
    missing = sorted(o for o, n in mapped.items() if n not in new and o not in removed)
    extra = sorted(n for n in new if n not in expected and n not in added)
    stale_removed = sorted(o for o in removed if mapped.get(o) in new)
    for title, items in (("missing in 3.1.0 (not listed as removed)", missing), ("new in 3.1.0 (not listed as added)", extra), ("listed as removed but present", stale_removed)):
        if items:
            print(f"{title}: {len(items)}")
            for i in items:
                print("  ", i)
    return 1 if (missing or extra or stale_removed) else 0


if __name__ == "__main__":
    raise SystemExit(main())
