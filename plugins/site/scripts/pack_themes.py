"""Packs the ten themes of Qodalis Solutions as ``<id>-<version>.zip`` into ``qodalis_server_site/bundled_themes`` (git-ignored, shipped with the package).

The server installs them on its first start (see "Themes rules" of the Node plugin's CHOICES.md).  The source is the engine repository's own command line:
``node <site-engine>/dist/bin.js theme pack <folder> --out <dir>``.  The engine checkout is found at ``--engine <dir>``, ``$QD_SITE_ENGINE``, or the
sibling ``site-engine`` of the workspace.  When the themes cannot be packed the script exits with 1 (``--allow-missing`` warns and leaves the folder out, for local development).
The engine's npm package ``@qodalis/site-engine`` has the same layout (``dist/bin.js``, ``themes/<id>``), so ``--engine node_modules/@qodalis/site-engine`` works.

Usage: ``python plugins/site/scripts/pack_themes.py [--engine DIR] [--allow-missing]``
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


def missing_themes(engine: Path) -> list[str]:
    return [i for i in IDS if not (engine / "themes" / i / "theme.json").is_file()]


def main() -> int:
    parser = argparse.ArgumentParser(description="Packs the bundled themes of the site plugin")
    parser.add_argument("--engine", help="the site-engine checkout or the installed npm package @qodalis/site-engine (default: $QD_SITE_ENGINE, then the sibling of the workspace)")
    parser.add_argument("--out", help="the folder to pack into (default: qodalis_server_site/bundled_themes of this plugin)")
    parser.add_argument("--allow-missing", action="store_true", help="local development: warn and leave the folder out instead of failing when the themes cannot be packed")
    args = parser.parse_args()

    def fail(message: str) -> int:
        if args.allow_missing:
            shutil.rmtree(dest, ignore_errors=True)
            print(f"Warning: {message}; the server starts without bundled themes", file=sys.stderr)
            return 0
        print(f"Error: {message}", file=sys.stderr)
        return 1

    # The engine is checked before node: a directory without the themes fails the same way on a machine with and without node
    dest = Path(args.out) if args.out else DEST
    cands = [Path(args.engine)] if args.engine else candidates(None)  # an explicit --engine is the only candidate
    engine = next((c for c in cands if (c / "dist" / "bin.js").is_file() and not missing_themes(c)), None)
    if engine is None:
        details = "; ".join(f"{c}: " + ("no dist/bin.js" if not (c / "dist" / "bin.js").is_file() else "no themes/" + ", themes/".join(missing_themes(c))) for c in cands if c.is_dir())
        return fail("no site-engine with dist/bin.js and themes/<id>/theme.json for all ten themes was found (" + (details or "no candidate directory exists") + "); pass --engine <dir>")
    node = shutil.which("node")
    if node is None:
        return fail("node is not installed (the theme packs are made by the engine's command line)")
    shutil.rmtree(dest, ignore_errors=True)  # an empty start, so a package of an older version is not kept
    dest.mkdir(parents=True)
    try:
        for theme in IDS:
            subprocess.run([node, str(engine / "dist" / "bin.js"), "theme", "pack", str(engine / "themes" / theme), "--out", str(dest)], check=True, stdout=subprocess.DEVNULL)
    except subprocess.CalledProcessError as err:
        shutil.rmtree(dest, ignore_errors=True)
        return fail(f"packing a theme failed ({err})")
    packed = sorted(p.name for p in dest.glob("*.zip"))
    if len(packed) != len(IDS):
        shutil.rmtree(dest, ignore_errors=True)
        return fail(f"expected {len(IDS)} theme packs, made {len(packed)}")
    print(f"Themes packed from {engine} ({len(IDS)}) into {dest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
