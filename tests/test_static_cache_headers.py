"""Console files: hashed assets and a module file asked for with its current hash are immutable; anything else is looked at every time."""

from __future__ import annotations

import os

from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.testclient import TestClient

from qodalis_cli_admin.spa_static_files import SPAStaticFiles
from qodalis_cli_server_abstractions.console_modules import console_module_page


def test_the_console_serves_hashed_assets_immutable_and_the_page_that_names_them_no_cache(tmp_path):
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "app-abc123.js").write_text("x")
    (tmp_path / "index.html").write_text("<html></html>")
    app = Starlette(routes=[Mount("/", SPAStaticFiles(directory=str(tmp_path), html=True))])
    c = TestClient(app)
    assert c.get("/assets/app-abc123.js").headers["cache-control"] == "public, max-age=31536000, immutable"
    assert c.get("/index.html").headers["cache-control"] == "no-cache"
    assert c.get("/some/route").headers["cache-control"] == "no-cache"


def test_a_module_file_is_immutable_only_when_v_is_the_hash_of_the_file_this_copy_serves(tmp_path):
    (tmp_path / "extension.js").write_text("console.log(1)")
    page = console_module_page(str(tmp_path), "/qcli/modules/x", {"id": "x", "title": "X"})
    version = page.extension["entry"].split("?v=")[1]
    c = TestClient(page.app)
    assert c.get(f"/extension.js?v={version}").headers["cache-control"] == "public, max-age=31536000, immutable"
    assert c.get("/extension.js?v=0123456789ab").headers["cache-control"] == "no-cache"
    assert c.get("/extension.js").headers["cache-control"] == "no-cache"
    assert os.path.exists(tmp_path / "extension.js")
