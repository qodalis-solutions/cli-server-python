"""Filesystem API contract, read side (roots, ls, stat and etag, cat, download, search), case by case on every storage.
The case ids are those of the Node server's ``plugins/filesystem/CONTRACT.md``; this file ports ``fs-contract.test.ts``."""

from __future__ import annotations

import re
from urllib.parse import quote

import pytest
import pytest_asyncio

from qodalis_server.filesystem.filesystem_options import FileSystemApiOptions
from tests.fs_contract_harness import ALL_BYTES, ALL_KINDS, app_for, make_harness

ETAG_RE = re.compile(r"^[0-9A-Za-z._-]+$")
QUOTED_ETAG_RE = re.compile(r'^"[0-9A-Za-z._-]+"$')


class Ctx:
    def __init__(self, kind, h):
        self.kind = kind
        self.h = h
        self.writable = kind != "read-only"
        self._clients = []

    def client(self, **options):
        c = app_for(self.h, FileSystemApiOptions(**options) if options else None).client()
        self._clients.append(c)
        return c

    async def close(self):
        for c in self._clients:
            await c.aclose()


@pytest_asyncio.fixture(params=ALL_KINDS)
async def ctx(request):
    h = await make_harness(request.param)
    c = Ctx(request.param, h)
    yield c
    await c.close()
    h.cleanup()


def names(items):
    return [e["name"] for e in items]


# ------------------------------------------------------------------ roots
async def test_roots_1_lists_top_level_folders_with_writable(ctx):
    res = await ctx.client().get("/fs/roots")
    assert res.status_code == 200
    items = res.json()["items"]
    assert len(items) == 1
    assert items[0] == {"path": ctx.h.p(), "name": "root" if ctx.kind == "os" else "/", "writable": ctx.writable}


# ------------------------------------------------------------------ ls
@pytest_asyncio.fixture
async def ls_ctx(ctx):
    h = ctx.h
    await h.put("Zeta.txt", "zz")
    await h.put("alpha.PNG", bytes([1, 2, 3, 4, 5]))
    await h.put("beta.md", "beta!")
    await h.put(".hidden", "h")
    await h.put("clip.mp4", "video")
    await h.put("doc.pdf", "pdf")
    await h.put("font.woff2", "font")
    await h.put("song.mp3", "a")
    await h.put("noext", "n")
    await h.put("unknown.zzz", "u")
    await h.put("Dir B/inner.txt", "i")
    await h.put("dir a/inner.txt", "i")
    return ctx


async def test_ls_1_unpaged_entries_with_etag_and_mime(ls_ctx):
    h = ls_ctx.h
    res = await ls_ctx.client().get("/fs/ls", params={"path": h.p()})
    assert res.status_code == 200
    body = res.json()
    ns = names(body["entries"])
    assert ".hidden" in ns
    assert "Zeta.txt" in ns
    by = {e["name"]: e for e in body["entries"]}
    assert by["alpha.PNG"]["mime"] == "image/png"
    assert by["beta.md"]["mime"] == "text/markdown"
    assert by["unknown.zzz"]["mime"] == "application/octet-stream"
    assert by["noext"]["mime"] == "application/octet-stream"
    assert by[".hidden"]["mime"] == "application/octet-stream"
    assert ETAG_RE.match(by["alpha.PNG"]["etag"])
    assert "etag" not in by["dir a"] or by["dir a"]["etag"] is None
    assert "mime" not in by["dir a"] or by["dir a"]["mime"] is None
    assert "items" not in body


async def test_ls_2_paged_items_total_folders_first_then_name(ls_ctx):
    h = ls_ctx.h
    res = await ls_ctx.client().get("/fs/ls", params={"path": h.p(), "page": 1, "size": 100})
    assert res.status_code == 200
    body = res.json()
    assert body["total"] == 11
    assert names(body["items"]) == [
        "dir a", "Dir B", "alpha.PNG", "beta.md", "clip.mp4", "doc.pdf", "font.woff2", "noext", "song.mp3", "unknown.zzz", "Zeta.txt",
    ]


async def test_ls_3_page_and_size_slice_the_ordered_list(ls_ctx):
    res = await ls_ctx.client().get("/fs/ls", params={"path": ls_ctx.h.p(), "page": 2, "size": 3})
    assert res.status_code == 200
    body = res.json()
    assert body["total"] == 11
    assert names(body["items"]) == ["beta.md", "clip.mp4", "doc.pdf"]


async def test_ls_4_sort_size_modified_type_keeps_folders_first(ls_ctx):
    h = ls_ctx.h
    c = ls_ctx.client()
    by_size = await c.get("/fs/ls", params={"path": h.p(), "page": 1, "size": 100, "sort": "size", "dir": "desc"})
    assert by_size.status_code == 200
    items = by_size.json()["items"]
    assert sorted(names(items)[:2]) == ["Dir B", "dir a"]
    sizes = [e["size"] for e in items if e["type"] == "file"]
    assert sizes == sorted(sizes, reverse=True)
    by_type = await c.get("/fs/ls", params={"path": h.p(), "page": 1, "size": 100, "sort": "type"})
    assert by_type.status_code == 200
    exts = [
        e["name"][e["name"].rfind(".") + 1:].lower() if e["name"].rfind(".") > 0 else ""
        for e in by_type.json()["items"] if e["type"] == "file"
    ]
    assert exts == sorted(exts)
    by_mod = await c.get("/fs/ls", params={"path": h.p(), "page": 1, "size": 100, "sort": "modified", "dir": "asc"})
    assert by_mod.status_code == 200
    assert by_mod.json()["items"][0]["type"] == "directory"


async def test_ls_5_kind_filters(ls_ctx):
    h = ls_ctx.h
    c = ls_ctx.client()

    async def get(kind):
        res = await c.get("/fs/ls", params={"path": h.p(), "page": 1, "size": 100, "kind": kind})
        assert res.status_code == 200
        return names(res.json()["items"])

    assert await get("image") == ["dir a", "Dir B", "alpha.PNG"]
    assert await get("video") == ["dir a", "Dir B", "clip.mp4"]
    assert await get("audio") == ["dir a", "Dir B", "song.mp3"]
    assert await get("font") == ["dir a", "Dir B", "font.woff2"]
    assert await get("document") == ["dir a", "Dir B", "beta.md", "doc.pdf", "Zeta.txt"]
    assert await get("directory") == ["dir a", "Dir B"]
    assert await get("file") == ["alpha.PNG", "beta.md", "clip.mp4", "doc.pdf", "font.woff2", "noext", "song.mp3", "unknown.zzz", "Zeta.txt"]
    assert len(await get("all")) == 11


async def test_ls_6_hidden_names(ls_ctx):
    h = ls_ctx.h
    c = ls_ctx.client()
    plain = await c.get("/fs/ls", params={"path": h.p(), "page": 1, "size": 100})
    assert ".hidden" not in names(plain.json()["items"])
    shown = await c.get("/fs/ls", params={"path": h.p(), "page": 1, "size": 100, "hidden": 1})
    assert shown.json()["total"] == 12
    assert ".hidden" in names(shown.json()["items"])
    # unpaged: kind, sort and hidden apply only when given
    unpaged = await c.get("/fs/ls", params={"path": h.p(), "hidden": 0, "kind": "file"})
    assert unpaged.status_code == 200
    assert ".hidden" not in names(unpaged.json()["entries"])


async def test_ls_7_q_is_case_insensitive_part_of_name(ls_ctx):
    h = ls_ctx.h
    c = ls_ctx.client()
    unpaged = await c.get("/fs/ls", params={"path": h.p(), "q": "ZETA"})
    assert unpaged.status_code == 200
    assert names(unpaged.json()["entries"]) == ["Zeta.txt"]
    paged = await c.get("/fs/ls", params={"path": h.p(), "q": "dir", "page": 1, "size": 10})
    assert paged.status_code == 200
    assert paged.json()["total"] == 2


async def test_ls_8_bad_parameters_and_paths(ls_ctx):
    h = ls_ctx.h
    c = ls_ctx.client()
    for query in [{"sort": "colour"}, {"dir": "up"}, {"kind": "photo"}, {"hidden": "yes"}, {"page": 0}, {"page": 1, "size": 101}, {"page": "x"}]:
        res = await c.get("/fs/ls", params={"path": h.p(), **query})
        assert res.status_code == 400, query
        assert res.json()["code"] == "invalid_request", query
    res = await c.get("/fs/ls")
    assert res.status_code == 400 and res.json()["code"] == "invalid_request"
    res = await c.get("/fs/ls", params={"path": h.p("nope")})
    assert res.status_code == 404 and res.json()["code"] == "not_found"
    res = await c.get("/fs/ls", params={"path": h.p("beta.md")})
    assert res.status_code == 400 and res.json()["code"] == "not_a_directory"


# ------------------------------------------------------------------ stat
async def test_stat_1_file_has_etag_and_mime_folder_has_none(ctx):
    h = ctx.h
    c = ctx.client()
    await h.put("a/pic.jpeg", "jpegdata")
    file = await c.get("/fs/stat", params={"path": h.p("a/pic.jpeg")})
    assert file.status_code == 200
    body = file.json()
    assert body["name"] == "pic.jpeg" and body["type"] == "file" and body["size"] == 8 and body["mime"] == "image/jpeg"
    assert ETAG_RE.match(body["etag"])
    assert file.headers["etag"] == f'"{body["etag"]}"'
    d = await c.get("/fs/stat", params={"path": h.p("a")})
    assert d.status_code == 200
    assert d.json()["type"] == "directory"
    assert d.json().get("etag") is None
    assert d.json().get("mime") is None
    assert not QUOTED_ETAG_RE.match(d.headers.get("etag", ""))


async def test_stat_2_etag_same_everywhere_stable_and_changes(ctx):
    h = ctx.h
    c = ctx.client()
    await h.put("f.txt", "one")
    first = (await c.get("/fs/stat", params={"path": h.p("f.txt")})).json()["etag"]
    again = (await c.get("/fs/stat", params={"path": h.p("f.txt")})).json()["etag"]
    assert again == first
    listed = next(e for e in (await c.get("/fs/ls", params={"path": h.p()})).json()["entries"] if e["name"] == "f.txt")
    assert listed["etag"] == first
    assert (await c.get("/fs/cat", params={"path": h.p("f.txt")})).headers["etag"] == f'"{first}"'
    assert (await c.get("/fs/download", params={"path": h.p("f.txt")})).headers["etag"] == f'"{first}"'
    if ctx.writable:
        await h.put("f.txt", "changed-longer")
        assert (await c.get("/fs/stat", params={"path": h.p("f.txt")})).json()["etag"] != first


async def test_stat_3_missing_path_404_no_path_400(ctx):
    c = ctx.client()
    res = await c.get("/fs/stat", params={"path": ctx.h.p("missing")})
    assert res.status_code == 404 and res.json()["code"] == "not_found"
    res = await c.get("/fs/stat")
    assert res.status_code == 400 and res.json()["code"] == "invalid_request"


# ------------------------------------------------------------------ cat
async def test_cat_1_text_file_with_etag_header(ctx):
    await ctx.h.put("t.txt", "héllo\nwörld")
    res = await ctx.client().get("/fs/cat", params={"path": ctx.h.p("t.txt")})
    assert res.status_code == 200
    assert res.json() == {"content": "héllo\nwörld"}
    assert QUOTED_ETAG_RE.match(res.headers["etag"])


async def test_cat_2_over_max_text_bytes_is_413(ctx):
    h = ctx.h
    await h.put("big.txt", "x" * 101)
    await h.put("edge.txt", "x" * 100)
    c = ctx.client(max_text_bytes=100)
    res = await c.get("/fs/cat", params={"path": h.p("big.txt")})
    assert res.status_code == 413
    body = res.json()
    assert body["code"] == "too_large" and body["limit"] == 100
    assert (await c.get("/fs/cat", params={"path": h.p("edge.txt")})).status_code == 200


async def test_cat_3_invalid_utf8_is_415_not_text(ctx):
    await ctx.h.put("bin.dat", bytes([0xFF, 0xFE, 0x00, 0x80, 0x81]))
    res = await ctx.client().get("/fs/cat", params={"path": ctx.h.p("bin.dat")})
    assert res.status_code == 415
    assert res.json()["code"] == "not_text"


async def test_cat_4_folder_missing_and_no_path(ctx):
    h = ctx.h
    c = ctx.client()
    await h.put("d/x.txt", "x")
    res = await c.get("/fs/cat", params={"path": h.p("d")})
    assert res.status_code == 400 and res.json()["code"] == "is_a_directory"
    res = await c.get("/fs/cat", params={"path": h.p("gone")})
    assert res.status_code == 404
    res = await c.get("/fs/cat")
    assert res.status_code == 400 and res.json()["code"] == "invalid_request"


# ------------------------------------------------------------------ download
@pytest_asyncio.fixture
async def dl_ctx(ctx):
    h = ctx.h
    await h.put("r.txt", "0123456789")
    await h.put("all.bin", ALL_BYTES)
    await h.put("page.html", "<script>1</script>")
    await h.put("vector.svg", "<svg/>")
    await h.put("data.xml", "<a/>")
    await h.put('ünï "q".txt', "u")
    return ctx


def url(h, rel):
    return f"/fs/download?path={quote(h.p(rel), safe='')}"


async def test_dl_1_bytes_and_headers(dl_ctx):
    h = dl_ctx.h
    res = await dl_ctx.client().get(url(h, "r.txt"))
    assert res.status_code == 200
    assert res.content.decode() == "0123456789"
    assert res.headers["accept-ranges"] == "bytes"
    assert res.headers["content-length"] == "10"
    assert res.headers["content-type"] == "text/plain; charset=utf-8"
    assert res.headers["content-disposition"] == 'attachment; filename="r.txt"'
    assert QUOTED_ETAG_RE.match(res.headers["etag"])
    assert "content-security-policy" not in res.headers


async def test_dl_2_binary_unchanged(dl_ctx):
    res = await dl_ctx.client().get(url(dl_ctx.h, "all.bin"))
    assert res.status_code == 200
    assert res.content == ALL_BYTES
    assert res.headers["content-type"] == "application/octet-stream"


async def test_dl_3_range(dl_ctx):
    u = url(dl_ctx.h, "r.txt")
    c = dl_ctx.client()

    async def ask(r):
        res = await c.get(u, headers={"Range": r})
        assert res.status_code == 206, r
        return res

    res = await ask("bytes=2-4")
    assert res.content == b"234"
    assert res.headers["content-range"] == "bytes 2-4/10"
    assert res.headers["content-length"] == "3"
    res = await ask("bytes=7-")
    assert res.content == b"789"
    assert res.headers["content-range"] == "bytes 7-9/10"
    assert (await ask("bytes=-4")).content == b"6789"
    res = await ask("bytes=8-999")
    assert res.content == b"89"
    assert res.headers["content-range"] == "bytes 8-9/10"
    assert (await ask("bytes=-999")).content == b"0123456789"
    assert (await ask("bytes=0-0")).content == b"0"


async def test_dl_4_range_on_binary(dl_ctx):
    res = await dl_ctx.client().get(url(dl_ctx.h, "all.bin"), headers={"Range": "bytes=250-255"})
    assert res.status_code == 206
    assert res.content == ALL_BYTES[250:]


async def test_dl_5_unsatisfiable_ranges_416_other_unit_ignored(dl_ctx):
    u = url(dl_ctx.h, "r.txt")
    c = dl_ctx.client()
    for r in ["bytes=10-", "bytes=20-30", "bytes=5-2", "bytes=-0", "bytes=0-1,3-4", "bytes=abc", "bytes=", "bytes=1-2x", "bytes= 1-2",
              "bytes=1 -2", "bytes=-", "bytes=1-2-3", "bytes=0x1-2", "bytes=99999999999999999999-", "nonsense"]:
        res = await c.get(u, headers={"Range": r})
        assert res.status_code == 416, r
        assert res.headers["content-range"] == "bytes */10", r
        assert res.json()["code"] == "range_not_satisfiable", r
    other = await c.get(u, headers={"Range": "items=1-2"})
    assert other.status_code == 200
    assert other.content == b"0123456789"


async def test_dl_6_if_none_match(dl_ctx):
    u = url(dl_ctx.h, "r.txt")
    c = dl_ctx.client()
    etag = (await c.get(u)).headers["etag"]
    same = await c.get(u, headers={"If-None-Match": etag})
    assert same.status_code == 304
    assert same.content == b""
    assert same.headers["etag"] == etag
    assert (await c.get(u, headers={"If-None-Match": f"W/{etag}"})).status_code == 304
    assert (await c.get(u, headers={"If-None-Match": "*"})).status_code == 304
    assert (await c.get(u, headers={"If-None-Match": '"other"'})).status_code == 200
    assert (await c.get(u, headers={"If-None-Match": f'"other", {etag}'})).status_code == 304


async def test_dl_7_if_range(dl_ctx):
    u = url(dl_ctx.h, "r.txt")
    c = dl_ctx.client()
    etag = (await c.get(u)).headers["etag"]
    kept = await c.get(u, headers={"Range": "bytes=0-1", "If-Range": etag})
    assert kept.status_code == 206 and kept.content == b"01"
    whole = await c.get(u, headers={"Range": "bytes=0-1", "If-Range": '"stale"'})
    assert whole.status_code == 200 and whole.content == b"0123456789"
    weak = await c.get(u, headers={"Range": "bytes=0-1", "If-Range": f"W/{etag}"})
    assert weak.status_code == 200 and weak.content == b"0123456789"


async def test_dl_8_inline_policy(dl_ctx):
    c = dl_ctx.client()
    for name in ["page.html", "vector.svg", "data.xml", "r.txt"]:
        u = url(dl_ctx.h, name)
        inline = await c.get(f"{u}&inline=1")
        assert inline.status_code == 200, name
        assert inline.headers["content-disposition"] == "inline"
        assert inline.headers["x-content-type-options"] == "nosniff"
        assert inline.headers["content-security-policy"] == "default-src 'none'; style-src 'unsafe-inline'; sandbox"
        attachment = await c.get(u)
        assert attachment.status_code == 200
        assert attachment.headers["content-disposition"].startswith('attachment; filename="')
        assert "content-security-policy" not in attachment.headers
        zero = await c.get(f"{u}&inline=0")
        assert zero.status_code == 200
        assert zero.headers["content-disposition"].startswith("attachment")


async def test_dl_8b_inline_pdf_without_sandbox_and_attachment_forces_download(dl_ctx):
    h = dl_ctx.h
    c = dl_ctx.client()
    await h.put("doc.pdf", "%PDF-1.4")
    await h.put("doc.PDF", "%PDF-1.4")
    for name in ["doc.pdf", "doc.PDF"]:
        inline = await c.get(f"{url(h, name)}&inline=1")
        assert inline.status_code == 200, name
        assert inline.headers["content-type"] == "application/pdf"
        assert inline.headers["content-disposition"] == "inline"
        assert inline.headers["x-content-type-options"] == "nosniff"
        assert inline.headers["content-security-policy"] == "default-src 'none'; style-src 'unsafe-inline'"
    forced = await c.get(f"{url(h, 'doc.pdf')}&inline=1&attachment=1")
    assert forced.status_code == 200
    assert forced.headers["content-disposition"].startswith("attachment")
    assert "content-security-policy" not in forced.headers


async def test_dl_9_non_ascii_name_folder_missing(dl_ctx):
    h = dl_ctx.h
    c = dl_ctx.client()
    res = await c.get(url(h, 'ünï "q".txt'))
    assert res.status_code == 200
    assert res.headers["content-disposition"] == "attachment; filename=\"_n_ _q_.txt\"; filename*=UTF-8''%C3%BCn%C3%AF%20%22q%22.txt"
    await h.put("dd/x", "x")
    res = await c.get("/fs/download", params={"path": h.p("dd")})
    assert res.status_code == 400 and res.json()["code"] == "is_a_directory"
    res = await c.get("/fs/download", params={"path": h.p("nope")})
    assert res.status_code == 404 and res.json()["code"] == "not_found"
    res = await c.get("/fs/download")
    assert res.status_code == 400 and res.json()["code"] == "invalid_request"


# ------------------------------------------------------------------ search
@pytest_asyncio.fixture
async def search_ctx(ctx):
    h = ctx.h
    await h.put("docs/Report.txt", "r")
    await h.put("docs/deep/er/report-final.md", "r")
    await h.put("docs/other.txt", "o")
    await h.put("REPORTS/a.txt", "a")
    await h.put("misc/x", "x")
    return ctx


async def test_search_1_finds_by_name_part_with_paths_paging_truncated(search_ctx):
    h = search_ctx.h
    c = search_ctx.client()
    res = await c.get("/fs/search", params={"path": h.p(), "q": "report"})
    assert res.status_code == 200
    body = res.json()
    assert body["truncated"] is False
    assert body["total"] == 3
    expected = sorted([h.p("docs/deep/er/report-final.md"), h.p("docs/Report.txt"), h.p("REPORTS")], key=str.lower)
    assert [e["path"] for e in body["items"]] == expected
    first = next(e for e in body["items"] if e["name"] == "Report.txt")
    assert first["type"] == "file" and first["size"] == 1 and first["mime"] == "text/plain"
    assert ETAG_RE.match(first["etag"])
    page = await c.get("/fs/search", params={"path": h.p(), "q": "report", "page": 2, "size": 2})
    assert page.status_code == 200
    assert len(page.json()["items"]) == 1
    assert page.json()["total"] == 3


async def test_search_2_max_visited_truncates(search_ctx):
    res = await search_ctx.client(max_visited=3).get("/fs/search", params={"path": search_ctx.h.p(), "q": "report"})
    assert res.status_code == 200
    assert res.json()["truncated"] is True
    assert res.json()["total"] <= 3


async def test_search_3_bad_requests(search_ctx):
    h = search_ctx.h
    c = search_ctx.client()
    res = await c.get("/fs/search", params={"path": h.p()})
    assert res.status_code == 400 and res.json()["code"] == "invalid_request"
    res = await c.get("/fs/search", params={"q": "x"})
    assert res.status_code == 400 and res.json()["code"] == "invalid_request"
    res = await c.get("/fs/search", params={"path": h.p("nope"), "q": "x"})
    assert res.status_code == 404 and res.json()["code"] == "not_found"


async def test_search_4_stays_below_the_folder(search_ctx):
    res = await search_ctx.client().get("/fs/search", params={"path": search_ctx.h.p("docs"), "q": "report"})
    assert res.status_code == 200
    assert sorted(names(res.json()["items"])) == ["Report.txt", "report-final.md"]
