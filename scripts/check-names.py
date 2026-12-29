"""Fails when an old name is left: ``qcli``, ``cli-server``, ``Qodalis.Cli`` or ``qodalis_cli`` (case-insensitive), in any tracked text file or path, outside
the places ``scripts/check-names.allow`` lists (one glob per line, ``#`` comments; every entry says why).  Run from anywhere: ``python scripts/check-names.py``."""

from __future__ import annotations

import fnmatch
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PATTERN = re.compile(r"qcli|cli-server|qodalis\.cli|qodalis_cli", re.IGNORECASE)


def allowed(path: str, globs: list[str]) -> bool:
    return any(fnmatch.fnmatchcase(path, g) or path.startswith(g.rstrip("*")) and g.endswith("/**") for g in globs)


def main() -> int:
    globs = [line.split("#", 1)[0].strip() for line in (ROOT / "scripts" / "check-names.allow").read_text(encoding="utf-8").splitlines()]
    globs = [g for g in globs if g]
    files = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True).stdout.decode().split("\0")
    found = 0
    for rel in filter(None, files):
        if allowed(rel, globs):
            continue
        if PATTERN.search(rel):
            print(f"{rel}: the path holds an old name")
            found += 1
        path = ROOT / rel
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for number, line in enumerate(text.splitlines(), 1):
            if PATTERN.search(line):
                print(f"{rel}:{number}: {line.strip()[:140]}")
                found += 1
    if found:
        print(f"\n{found} place(s) hold an old name; rename them or, when the old name must stay, list the file in scripts/check-names.allow with the reason.")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
