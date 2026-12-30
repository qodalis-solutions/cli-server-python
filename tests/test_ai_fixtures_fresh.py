"""Drift check: the shared test vectors this repository copies from web-cli must be what web-cli has now.  Skipped when the sibling ``web-cli``
folder is absent (a standalone clone, CI of this repository alone).  Ported from the Node ``ai-fixtures-fresh.test.ts``."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

WEB_CLI = Path(__file__).resolve().parents[2] / "web-cli"
VECTORS = "2026-12-30-ai-assistant-vectors.json"
SOURCE = WEB_CLI / "docs" / "superpowers" / "specs" / VECTORS

# A web-cli on another branch may lack the file: that is skipped too, not an error

@pytest.mark.skipif(not SOURCE.is_file(), reason="the sibling web-cli folder (or its vectors file) is absent")
def test_the_vectors_file_is_a_byte_for_byte_copy() -> None:
    copy = Path(__file__).parent / "fixtures" / VECTORS
    assert copy.read_bytes() == SOURCE.read_bytes()


GUIDE_TOOL = WEB_CLI / "tools" / "build-assistant-guide.js"
GUIDE_SOURCES = WEB_CLI / "docs" / "assistant"


@pytest.mark.skipif(not (GUIDE_TOOL.is_file() and GUIDE_SOURCES.is_dir() and shutil.which("node")), reason="the web-cli guide builder (or node) is absent")
def test_the_operator_guide_is_what_the_build_tool_makes_of_docs_assistant(tmp_path: Path) -> None:
    out = tmp_path / "guide.json"
    subprocess.run(["node", str(GUIDE_TOOL), "--out", str(out)], check=True, capture_output=True, timeout=120)
    shipped = Path(__file__).resolve().parents[1] / "plugins" / "ai" / "qodalis_server_ai" / "assistant-guide.json"
    assert shipped.read_bytes() == out.read_bytes()
