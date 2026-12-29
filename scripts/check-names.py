"""Fails when an old name is left: ``qcli``, ``cli-server``, ``Qodalis.Cli`` or ``qodalis_cli`` (case-insensitive), in any tracked text file or path, outside
the places ``scripts/check-names.allow`` lists (``<glob>`` for a whole file, ``<glob> :: <regex>`` for the lines the regex matches; ``#`` comments).  Run from anywhere: ``python scripts/check-names.py``."""

from __future__ import annotations

import fnmatch
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PATTERN = re.compile(r"qcli|cli-server|qodalis\.cli|qodalis_cli", re.IGNORECASE)


def parse_allow(text: str) -> list[tuple[str, "re.Pattern[str] | None"]]:
    """``(glob, regex or None)`` per line of the allow-list: ``None`` allows the whole file, a regex only the lines it matches."""
    entries = []
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip() if " :: " not in line else line.strip()
        if not line:
            continue
        glob, _, rx = line.partition(" :: ")
        entries.append((glob.strip(), re.compile(rx.strip()) if rx else None))
    return entries


def glob_matches(path: str, glob: str) -> bool:
    return fnmatch.fnmatchcase(path, glob) or (glob.endswith("/**") and path.startswith(glob[:-2]))


def allowed(path: str, entries: list[tuple[str, "re.Pattern[str] | None"]], line: str | None = None) -> bool:
    """True when the whole file is allowed (``line`` None: only a whole-file entry counts) or, for ``line``, when an entry of the file allows that line."""
    return any(glob_matches(path, g) and (rx is None or (line is not None and rx.search(line) is not None)) for g, rx in entries)


def main() -> int:
    entries = parse_allow((ROOT / "scripts" / "check-names.allow").read_text(encoding="utf-8"))
    files = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True).stdout.decode().split("\0")
    found = 0
    for rel in filter(None, files):
        if allowed(rel, entries):
            continue
        if PATTERN.search(rel) and not any(glob_matches(rel, g) for g, _ in entries):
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
            if PATTERN.search(line) and not allowed(rel, entries, line):
                print(f"{rel}:{number}: {line.strip()[:140]}")
                found += 1
    if found:
        print(f"\n{found} place(s) hold an old name; rename them or, when the old name must stay, list the file in scripts/check-names.allow with the reason.")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
