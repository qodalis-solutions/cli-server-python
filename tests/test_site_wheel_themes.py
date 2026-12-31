"""The wheel of the site plugin carries the ten bundled themes (``scripts/pack_themes.py`` makes them; it fails when it cannot)."""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1] / "plugins" / "site"
SCRIPT = PLUGIN / "scripts" / "pack_themes.py"
THEMES = ["harbor", "lumen", "quill", "atlas", "ember", "folio", "manual", "market", "summit", "verde"]


def _load_script():
    spec = importlib.util.spec_from_file_location("pack_themes_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_pack_themes_fails_with_a_message_on_an_empty_engine_directory(tmp_path):
    out = tmp_path / "out"
    done = subprocess.run([sys.executable, "-I", str(SCRIPT), "--engine", str(tmp_path), "--out", str(out)], capture_output=True, text=True, timeout=60)
    assert done.returncode != 0
    assert "Error:" in done.stderr and "dist/bin.js" in done.stderr
    assert not out.exists()


def test_pack_themes_fails_on_a_missing_engine_directory_and_allow_missing_only_warns(tmp_path):
    missing = tmp_path / "nope"
    args = [sys.executable, "-I", str(SCRIPT), "--engine", str(missing), "--out", str(tmp_path / "out")]
    assert subprocess.run(args, capture_output=True, text=True, timeout=60).returncode != 0
    lenient = subprocess.run([*args, "--allow-missing"], capture_output=True, text=True, timeout=60)
    assert lenient.returncode == 0 and "Warning:" in lenient.stderr


def test_the_wheel_lists_the_ten_theme_packages(tmp_path):
    if shutil.which("node") is None:
        pytest.skip("node is not installed (the themes are packed by the engine's command line)")
    if importlib.util.find_spec("hatchling") is None:
        pytest.skip("the build backend hatchling is not installed (the wheel is built without network and without build isolation)")
    script = _load_script()
    engine = next((c for c in script.candidates(None) if (c / "dist" / "bin.js").is_file()), None)
    if engine is None:
        pytest.skip("no sibling site-engine checkout with dist/bin.js (set QD_SITE_ENGINE)")

    src = tmp_path / "site"  # a copy: the build never writes into the repository
    shutil.copytree(PLUGIN, src, ignore=shutil.ignore_patterns("__pycache__", "bundled_themes", "dist", "*.egg-info"))
    packed = subprocess.run([sys.executable, "-I", str(SCRIPT), "--engine", str(engine), "--out", str(src / "qodalis_server_site" / "bundled_themes")],
                            capture_output=True, text=True, timeout=300)
    assert packed.returncode == 0, packed.stderr

    dist = tmp_path / "dist"
    built = subprocess.run([sys.executable, "-m", "hatchling", "build", "-t", "wheel", "-d", str(dist)], cwd=src, capture_output=True, text=True, timeout=300)
    assert built.returncode == 0, built.stderr + built.stdout
    (wheel,) = dist.glob("*.whl")
    with zipfile.ZipFile(wheel) as z:
        names = z.namelist()
    for theme in THEMES:
        assert any(n.startswith(f"qodalis_server_site/bundled_themes/{theme}-") and n.endswith(".zip") for n in names), f"{theme} is missing from the wheel"
    # The Console page is copied by copy_console.py: whatever the source has is what the wheel has (unchanged by the themes)
    has_console = (PLUGIN / "qodalis_server_site" / "console" / "extension.js").is_file()
    assert ("qodalis_server_site/console/extension.js" in names) == has_console
