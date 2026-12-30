"""Drift check: the shared test vectors this repository copies from web-cli must be what web-cli has now.  Skipped when the sibling ``web-cli``
folder is absent (a standalone clone, CI of this repository alone).  Ported from the Node ``ai-fixtures-fresh.test.ts``."""

from __future__ import annotations

from pathlib import Path

import pytest

WEB_CLI = Path(__file__).resolve().parents[2] / "web-cli"
VECTORS = "2026-12-30-ai-assistant-vectors.json"
SOURCE = WEB_CLI / "docs" / "superpowers" / "specs" / VECTORS

# A web-cli on another branch may lack the file: that is skipped too, not an error
pytestmark = pytest.mark.skipif(not SOURCE.is_file(), reason="the sibling web-cli folder (or its vectors file) is absent")


def test_the_vectors_file_is_a_byte_for_byte_copy() -> None:
    copy = Path(__file__).parent / "fixtures" / VECTORS
    assert copy.read_bytes() == SOURCE.read_bytes()
