"""Packs the ten themes of Qodalis Solutions as ``<id>-<version>.zip`` into ``qodalis_server_site/bundled_themes`` (git-ignored, shipped with the package).

The server installs them on its first start (see "Themes rules" of the Node plugin's CHOICES.md).  The source is the engine repository's own command line:
``node <site-engine>/dist/bin.js theme pack <folder> --out <dir>``.  The engine checkout is found at ``--engine <dir>``, ``$QD_SITE_ENGINE``, or the
sibling ``site-engine`` of the workspace.  When it is not there the folder is left out and the server starts without bundled themes.

Usage: ``python plugins/site/scripts/pack_themes.py [--engine DIR]``
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

IDS = ["harbor", "lumen", "quill", "atlas", "ember", "folio", "market", "summit", "verde", "manual"]
HERE = Path(__file__).resolve().parent
DEST = HERE.parent / "qodalis_server_site" / "bundled_themes"


def candidates(explicit: str | None) -> list[Path]:
    found: list[Path] = []
    if explicit:
        found.append(Path(explicit))
    if os.environ.get("QD_SITE_ENGINE"):
        found.append(Path(os.environ["QD_SITE_ENGINE"]))
    # server-python/plugins/site/scripts -> the workspace folder that holds server-python and site-engine, and the one above it (a worktree)
    for up in (4, 5):
        found.append(HERE.parents[up - 1] / "site-engine")
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description="Packs the bundled themes of the site plugin")
    parser.add_argument("--engine", help="the site-engine checkout (default: $QD_SITE_ENGINE, then the sibling of the workspace)")
    args = parser.parse_args()
    node = shutil.which("node")
    engine = next((c for c in candidates(args.engine) if (c / "dist" / "bin.js").is_file() and all((c / "themes" / i / "theme.json").is_file() for i in IDS)), None)
    shutil.rmtree(DEST, ignore_errors=True)  # an empty start, so a package of an older version is not kept
    if node is None or engine is None:
        print("Warning: the bundled themes were not found (needs node and a site-engine checkout with dist/bin.js and themes/<id>); the server starts without them", file=sys.stderr)
        return 0
    DEST.mkdir(parents=True)
    for theme in IDS:
        subprocess.run([node, str(engine / "dist" / "bin.js"), "theme", "pack", str(engine / "themes" / theme), "--out", str(DEST)], check=True, stdout=subprocess.DEVNULL)
    print(f"Themes packed from the site-engine repo ({len(IDS)}) into {DEST}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
