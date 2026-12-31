"""The site plugin reads multipart forms with ``Request.form(max_files=, max_fields=, max_part_size=)`` (``http.py``): Starlette has that keyword from 0.44, FastAPI 0.115.7 is the
first release whose Starlette range reaches it, so the plugin's declared floors must not be lower."""

from __future__ import annotations

import re
from pathlib import Path

PYPROJECT = Path(__file__).resolve().parent.parent / "plugins" / "site" / "pyproject.toml"


def floor_of(name: str) -> tuple[int, ...]:
    text = PYPROJECT.read_text(encoding="utf-8")
    found = re.search(r'^\s*"' + name + r'>=([0-9][0-9.]*)"', text, re.M)
    assert found, f"{name} has no lower bound in {PYPROJECT}"
    return tuple(int(x) for x in found.group(1).split("."))


def test_the_site_plugin_declares_the_fastapi_and_starlette_floors_the_multipart_reader_needs():
    assert floor_of("fastapi") >= (0, 115, 7)
    assert floor_of("starlette") >= (0, 44, 0)


def test_the_installed_request_form_takes_the_keywords_http_py_passes():
    import inspect

    from starlette.requests import Request

    assert {"max_files", "max_fields", "max_part_size"} <= set(inspect.signature(Request.form).parameters)
