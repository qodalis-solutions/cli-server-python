"""Compressed static files: the Console's files, a module's ``extension.js`` and the portal's assets."""

from __future__ import annotations

import gzip
import os
import threading
import time

import pytest
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.testclient import TestClient

from qodalis_server_abstractions.console_modules import console_module_page
from qodalis_server_abstractions.static_compression import (
    QdCompressedStaticFiles,
    QdStaticCompression,
    qd_accepted_encoding,
    qd_static_file_response,
)
from qodalis_server_admin.spa_static_files import SPAStaticFiles

BIG_JS = ("function hello(){return 'Qodalis Console';}\n" * 400).encode()
IMMUTABLE = "public, max-age=31536000, immutable"


class FakeBrotli:
    @staticmethod
    def compress(data: bytes, quality: int = 11) -> bytes:
        return b"BR" + gzip.compress(data, mtime=0)


@pytest.fixture
def site(tmp_path):
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "app-abc123.js").write_bytes(BIG_JS)
    (tmp_path / "assets" / "tiny.js").write_bytes(b"x=1")
    (tmp_path / "assets" / "logo.png").write_bytes(os.urandom(4096))
    (tmp_path / "index.html").write_bytes(b"<html>" + b"<p>Console</p>" * 200 + b"</html>")
    return tmp_path


def client(site, compression=None, spa=True):
    files = (
        SPAStaticFiles(directory=str(site), html=True, compression=compression)
        if spa
        else QdCompressedStaticFiles(directory=str(site), html=True, compression=compression)
    )
    return TestClient(Starlette(routes=[Mount("/", files)]))


def fresh(**kw):
    return QdStaticCompression(brotli=kw.pop("brotli", None), **kw)


def test_gzip_is_negotiated_and_the_body_decompresses_to_the_file(site):
    r = client(site, fresh()).get("/assets/app-abc123.js", headers={"Accept-Encoding": "gzip, deflate"})
    assert r.headers["content-encoding"] == "gzip"
    assert r.headers["vary"] == "Accept-Encoding"
    assert r.headers["cache-control"] == IMMUTABLE
    assert r.content == BIG_JS  # httpx decodes
    assert int(r.headers["content-length"]) < len(BIG_JS) / 5


def test_the_wire_bytes_are_the_compressed_bytes_with_their_length(site):
    r = client(site, fresh()).get("/assets/app-abc123.js", headers={"Accept-Encoding": "gzip"})
    assert len(r.content) == len(BIG_JS)
    assert r.headers["content-length"] != str(len(BIG_JS))


def test_no_accept_encoding_and_identity_and_q0_are_sent_as_is(site):
    c = client(site, fresh())
    for accept in (None, "identity", "gzip;q=0", "gzip;q=0, br;q=0", "deflate"):
        r = c.get("/assets/app-abc123.js", headers={"Accept-Encoding": accept} if accept else {"Accept-Encoding": "identity"})
        assert "content-encoding" not in r.headers, accept
        assert r.headers["vary"] == "Accept-Encoding"
        assert r.headers["content-length"] == str(len(BIG_JS))
        assert r.content == BIG_JS


def test_br_is_not_offered_without_the_module_and_wins_with_it(site):
    assert client(site, fresh()).get("/assets/app-abc123.js", headers={"Accept-Encoding": "br, gzip"}).headers["content-encoding"] == "gzip"
    r = client(site, fresh(brotli=FakeBrotli)).get("/assets/app-abc123.js", headers={"Accept-Encoding": "br, gzip"}, )
    assert r.headers["content-encoding"] == "br"
    raw = client(site, fresh(brotli=FakeBrotli)).get("/assets/app-abc123.js", headers={"Accept-Encoding": "gzip;q=0, br"})
    assert raw.headers["content-encoding"] == "br"
    assert client(site, fresh(brotli=FakeBrotli)).get("/assets/app-abc123.js", headers={"Accept-Encoding": "br;q=0, gzip"}).headers["content-encoding"] == "gzip"


def test_accept_encoding_parsing():
    assert qd_accepted_encoding("gzip") == "gzip"
    assert qd_accepted_encoding("*") == "gzip"
    assert qd_accepted_encoding("*;q=0") is None
    assert qd_accepted_encoding("gzip;q=0, *") is None or qd_accepted_encoding("gzip;q=0, *") is None
    assert qd_accepted_encoding("br, gzip", True) == "br"
    assert qd_accepted_encoding("br, gzip", False) == "gzip"
    assert qd_accepted_encoding("GZIP;Q=0.5") == "gzip"
    assert qd_accepted_encoding("gzip;q=abc") is None
    assert qd_accepted_encoding(None) is None


def test_etag_differs_per_encoding_and_answers_304(site):
    c = client(site, fresh(brotli=FakeBrotli))
    path = "/assets/app-abc123.js"
    plain = c.get(path, headers={"Accept-Encoding": "identity"})
    gz = c.get(path, headers={"Accept-Encoding": "gzip"})
    br = c.get(path, headers={"Accept-Encoding": "br"})
    tags = {plain.headers["etag"], gz.headers["etag"], br.headers["etag"]}
    assert len(tags) == 3
    assert gz.headers["etag"] == plain.headers["etag"][:-1] + '-gz"'
    assert br.headers["etag"] == plain.headers["etag"][:-1] + '-br"'
    for accept, resp in (("gzip", gz), ("br", br), ("identity", plain)):
        r = c.get(path, headers={"Accept-Encoding": accept, "If-None-Match": resp.headers["etag"]})
        assert r.status_code == 304
        assert r.headers["vary"] == "Accept-Encoding"
        assert r.headers["etag"] == resp.headers["etag"]
    # the identity ETag does not validate a compressed representation
    assert c.get(path, headers={"Accept-Encoding": "gzip", "If-None-Match": plain.headers["etag"]}).status_code == 200


def test_range_is_served_uncompressed_as_before(site):
    r = client(site, fresh()).get("/assets/app-abc123.js", headers={"Accept-Encoding": "gzip", "Range": "bytes=0-9"})
    assert r.status_code == 206
    assert "content-encoding" not in r.headers
    assert r.headers["vary"] == "Accept-Encoding"
    assert r.content == BIG_JS[:10]


def test_small_and_non_compressible_files_are_untouched(site):
    c = client(site, fresh())
    for path in ("/assets/tiny.js", "/assets/logo.png"):
        r = c.get(path, headers={"Accept-Encoding": "gzip"})
        assert r.status_code == 200
        assert "content-encoding" not in r.headers
        assert "vary" not in r.headers


def test_a_file_above_the_size_limit_is_not_compressed(site):
    big = site / "assets" / "big.js"
    big.write_bytes(b"a" * (8 * 1024 * 1024 + 1))
    r = client(site, fresh()).get("/assets/big.js", headers={"Accept-Encoding": "gzip"})
    assert "content-encoding" not in r.headers
    assert r.headers["vary"] == "Accept-Encoding"


def test_head_has_the_same_headers_and_no_body(site):
    c = client(site, fresh())
    get = c.get("/assets/app-abc123.js", headers={"Accept-Encoding": "gzip"})
    head = c.head("/assets/app-abc123.js", headers={"Accept-Encoding": "gzip"})
    assert head.status_code == 200
    assert head.content == b""
    for name in ("content-encoding", "content-length", "etag", "vary", "cache-control", "content-type"):
        assert head.headers[name] == get.headers[name], name


def test_the_index_and_the_spa_fallback_keep_no_cache_and_are_compressed(site):
    c = client(site, fresh())
    for path in ("/", "/index.html", "/some/route"):
        r = c.get(path, headers={"Accept-Encoding": "gzip"})
        assert r.status_code == 200
        assert r.headers["cache-control"] == "no-cache"
        assert r.headers["content-encoding"] == "gzip"
        assert r.headers["vary"] == "Accept-Encoding"
        assert r.headers["content-type"].startswith("text/html")
        assert r.content == (site / "index.html").read_bytes()


def test_path_traversal_and_missing_files_behave_as_before(tmp_path):
    (tmp_path / "pub").mkdir()
    (tmp_path / "secret.js").write_bytes(BIG_JS)
    c = client(tmp_path / "pub", fresh(), spa=False)
    assert c.get("/..%2fsecret.js", headers={"Accept-Encoding": "gzip"}).status_code == 404
    assert c.get("/../secret.js", headers={"Accept-Encoding": "gzip"}).status_code == 404
    assert c.get("/missing.js", headers={"Accept-Encoding": "gzip"}).status_code == 404


def test_a_module_extension_js_is_compressed_with_its_cache_rules(tmp_path):
    (tmp_path / "extension.js").write_bytes(b"/*! @qodalis/console-module-x 1.0.0 */\n" + BIG_JS)
    (tmp_path / "extension.css").write_bytes(b"a{color:red}\n" * 200)
    page = console_module_page(str(tmp_path), "/qd/modules/x", {"id": "x", "title": "X"})
    page.app.compression = fresh()
    version = page.extension["entry"].split("?v=")[1]
    c = TestClient(page.app)
    r = c.get(f"/extension.js?v={version}", headers={"Accept-Encoding": "gzip"})
    assert r.headers["content-encoding"] == "gzip"
    assert r.headers["cache-control"] == IMMUTABLE
    assert r.content == (tmp_path / "extension.js").read_bytes()
    assert c.get("/extension.js?v=0123456789ab", headers={"Accept-Encoding": "gzip"}).headers["cache-control"] == "no-cache"
    css = c.get("/extension.css", headers={"Accept-Encoding": "gzip"})
    assert css.headers["content-encoding"] == "gzip"
    assert css.content == (tmp_path / "extension.css").read_bytes()
    assert c.get("/extension.js", headers={"Accept-Encoding": "identity"}).headers["vary"] == "Accept-Encoding"


def test_the_cache_is_reused_and_invalidated_when_the_file_changes(site):
    comp = fresh()
    c = client(site, comp)
    path = "/assets/app-abc123.js"
    first = c.get(path, headers={"Accept-Encoding": "gzip"})
    second = c.get(path, headers={"Accept-Encoding": "gzip"})
    assert comp.compressions == 1
    assert first.headers["etag"] == second.headers["etag"]
    changed = BIG_JS + b"// more\n" * 100
    file = site / "assets" / "app-abc123.js"
    file.write_bytes(changed)
    later = time.time() + 5
    os.utime(file, (later, later))
    third = c.get(path, headers={"Accept-Encoding": "gzip"})
    assert comp.compressions == 2
    assert third.content == changed
    assert third.headers["etag"] != first.headers["etag"]
    # another encoding is its own entry
    c2 = client(site, comp)
    c2.get(path, headers={"Accept-Encoding": "identity"})
    assert comp.compressions == 2


def test_concurrent_requests_compress_a_file_once(site):
    comp = fresh()
    calls = []
    real = gzip.compress

    def slow(data, *a, **k):
        calls.append(1)
        time.sleep(0.2)
        return real(data, *a, **k)

    import qodalis_server_abstractions.static_compression as module

    module.gzip.compress = slow
    try:
        c = client(site, comp)
        results = []

        def fetch():
            results.append(c.get("/assets/app-abc123.js", headers={"Accept-Encoding": "gzip"}).content)

        threads = [threading.Thread(target=fetch) for _ in range(6)]
        [t.start() for t in threads]
        [t.join() for t in threads]
    finally:
        module.gzip.compress = real
    assert len(calls) == 1
    assert results == [BIG_JS] * 6


def test_the_cache_is_bounded_and_evicts_the_least_recently_used(tmp_path):
    files = []
    for i in range(5):
        f = tmp_path / f"f{i}.js"
        f.write_bytes(os.urandom(3000).hex().encode() + bytes([i]))  # incompressible-ish
        files.append(f)
    one = len(gzip.compress(files[0].read_bytes(), compresslevel=6, mtime=0))
    comp = fresh(max_bytes=one * 2 + 10)
    stats = [os.stat(f) for f in files]
    for f, s in zip(files[:3], stats):
        comp.get(str(f), "gzip", s.st_size, s.st_mtime_ns)
    assert comp.cached_bytes <= comp.max_bytes
    assert comp.compressions == 3
    # f0 was evicted (least recently used), f2 is still there
    comp.get(str(files[2]), "gzip", stats[2].st_size, stats[2].st_mtime_ns)
    assert comp.compressions == 3
    comp.get(str(files[0]), "gzip", stats[0].st_size, stats[0].st_mtime_ns)
    assert comp.compressions == 4
    assert comp.cached_bytes <= comp.max_bytes


def test_a_route_can_answer_with_the_helper(site):
    from starlette.requests import Request
    from starlette.responses import Response as R

    comp = fresh()

    async def app(scope, receive, send):
        request = Request(scope)
        response = qd_static_file_response(site / "assets" / "app-abc123.js", request.headers, request.method, headers={"Cache-Control": IMMUTABLE}, compression=comp)
        await response(scope, receive, send)

    r = TestClient(app).get("/", headers={"Accept-Encoding": "gzip"})
    assert r.headers["content-encoding"] == "gzip"
    assert r.headers["cache-control"] == IMMUTABLE
    assert r.content == BIG_JS
    assert R is not None


def test_the_portal_assets_are_compressed(tmp_path):
    import shutil
    from pathlib import Path

    from qodalis_server_portal import QdPortalBuilder
    from tests.test_portal_plugin import SITE
    from tests.test_users_host_tokens import _make as make_users

    site = tmp_path / "site"
    shutil.copytree(SITE, site)
    (site / "assets" / "app.js").write_bytes(BIG_JS)
    result, _users = make_users()
    result.mount_plugin(QdPortalBuilder().set_site_dir(str(site)).build())
    with TestClient(result.app) as c:
        r = c.get("/qd/portal/assets/app.js", headers={"Accept-Encoding": "gzip"})
        assert r.headers["content-encoding"] == "gzip"
        assert r.headers["vary"] == "Accept-Encoding"
        assert r.headers["cache-control"] == IMMUTABLE
        assert r.content == BIG_JS
        plain = c.get("/qd/portal/assets/app.js", headers={"Accept-Encoding": "identity"})
        assert "content-encoding" not in plain.headers and plain.content == BIG_JS
        assert c.get("/qd/portal/assets/app.js", headers={"Accept-Encoding": "gzip", "If-None-Match": r.headers["etag"]}).status_code == 304
        assert Path(site / "favicon.svg").exists()
