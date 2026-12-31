"""The site store on REAL PostgreSQL, MySQL and SQL Server (Node: site-real-databases.test.ts).  Opt in with the connection strings; without them
every case here is skipped and a normal run is unchanged:

    QD_TEST_POSTGRES='postgres://postgres:pw@127.0.0.1:56432/site'
    QD_TEST_MYSQL='mysql://root:pw@127.0.0.1:56306/site'
    QD_TEST_MSSQL='Server=127.0.0.1,56433;Database=site;User Id=sa;Password=Verify_Pass1;TrustServerCertificate=true;Encrypt=false'

Each case gets its own table prefix and drops its tables.  Cases: migrations (from nothing, step by step, every step run twice), a database of
step 1 holding rows upgraded to steps 2 and 3, the store from an empty database, boundary values at every validated limit in emoji, kanji and accented
text, case sensitivity (slugs, path prefixes, redirect sources, version file paths), index key lengths, step 3 on SQL Server compared before and after
(``sys.columns``), and the 16e race (two item pages under one parent) on the real engine.  Run the file alone and serially against SQL Server in a
container that is emulated: ``pytest tests/test_site_real_databases.py -p no:xdist``.  Set ``QD_TEST_REPORT`` to a file to get the step 3 before/after list."""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest

from qodalis_server_databases.lazy_connection import LazySqlConnection
from qodalis_server_databases.plugin import open_connection
from qodalis_server_site.migrations import SPECS, STEP2_COLUMNS, site_migrations, table_names
from qodalis_server_site.model import SiteError
from qodalis_server_site.service_base import SYSTEM_CALLER

from .site_helpers import PUBLIC, Api, publish_on_client, start_site, upload, PNG

ENV = {"postgres": "QD_TEST_POSTGRES", "mysql": "QD_TEST_MYSQL", "mssql": "QD_TEST_MSSQL"}
KINDS = [pytest.param(k, marks=pytest.mark.skipif(not os.environ.get(v), reason=f"{v} is not set")) for k, v in ENV.items()]

EMOJI = "\U0001F600"  # 2 UTF-16 units, 4 bytes in UTF-8, one code point
KANJI = "\u65e5"  # 1 UTF-16 unit, 3 bytes


def _q(kind: str, name: str) -> str:
    return f"`{name}`" if kind == "mysql" else f"[{name}]" if kind == "mssql" else f'"{name}"'


class Real:
    """One database for one case: a table prefix of its own, raw sessions, and the drop of its tables."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.url = os.environ[ENV[kind]]
        self.prefix = "v" + uuid.uuid4().hex[:8]
        self.names = table_names(self.prefix)

    def t(self, base: str) -> str:
        return _q(self.kind, self.names[base])

    def q(self, name: str) -> str:
        return _q(self.kind, name)

    def lazy(self) -> LazySqlConnection:
        """A connection that opens at its first session, in the loop of whoever uses it (the server's)."""
        return LazySqlConnection(self.kind, lambda: open_connection(self.kind, self.url, ""), None)

    def run(self, fn):
        """``fn(db)`` on a session of its own connection, in a loop of its own (the cases that do not start a server use ``await real.sql``)."""
        return asyncio.run(self.sql(fn))

    async def sql(self, fn):
        conn, close = await open_connection(self.kind, self.url, "")
        try:
            async with conn.session() as db:
                return await fn(db)
        finally:
            result = close()
            if asyncio.iscoroutine(result):
                await result

    async def steps(self):
        return await site_migrations(self.names).load()

    async def up(self, which, times: int = 1) -> None:
        steps = await self.steps()
        for index in which:
            for _ in range(times):
                await self.sql(lambda db, s=steps[index]: s.up(db))

    async def tables(self, db) -> list[str]:
        if self.kind == "mssql":
            rows = await db.query("SELECT name AS t FROM sys.tables WHERE name LIKE ?", [self.prefix + "%"])
        elif self.kind == "mysql":
            rows = await db.query("SELECT table_name AS t FROM information_schema.tables WHERE table_schema = DATABASE() AND table_name LIKE ?", [self.prefix + "%"])
        else:
            rows = await db.query("SELECT table_name AS t FROM information_schema.tables WHERE table_schema = current_schema() AND table_name LIKE ?", [self.prefix + "%"])
        return [r["t"] for r in rows]

    async def drop(self) -> None:
        async def run(db):
            for table in await self.tables(db):
                await db.exec(f"DROP TABLE {_q(self.kind, table)}")

        await self.sql(run)

    async def columns(self, db) -> dict[str, dict]:
        """``table.column -> {type, length, collation, nullable}`` of this case's tables, from the catalog."""
        out: dict[str, dict] = {}
        if self.kind == "mssql":
            rows = await db.query(
                "SELECT t.name AS t, c.name AS c, ty.name AS ty, c.max_length AS len, c.collation_name AS coll, c.is_nullable AS n FROM sys.columns c "
                "JOIN sys.tables t ON t.object_id = c.object_id JOIN sys.types ty ON ty.user_type_id = c.user_type_id WHERE t.name LIKE ?", [self.prefix + "%"])
            for r in rows:
                length = "max" if r["len"] == -1 else r["len"] // 2 if r["ty"].startswith("n") else r["len"]
                out[f"{r['t']}.{r['c']}"] = {"type": r["ty"], "length": length, "collation": r["coll"], "nullable": bool(r["n"])}
        elif self.kind == "mysql":
            rows = await db.query(
                "SELECT table_name AS t, column_name AS c, data_type AS ty, character_maximum_length AS len, collation_name AS coll, is_nullable AS n "
                "FROM information_schema.columns WHERE table_schema = DATABASE() AND table_name LIKE ?", [self.prefix + "%"])
            for r in rows:
                out[f"{r['t']}.{r['c']}"] = {"type": r["ty"], "length": int(r["len"]) if r["len"] is not None else None, "collation": r["coll"], "nullable": r["n"] == "YES"}
        else:
            rows = await db.query(
                "SELECT table_name AS t, column_name AS c, data_type AS ty, character_maximum_length AS len, is_nullable AS n "
                "FROM information_schema.columns WHERE table_schema = current_schema() AND table_name LIKE ?", [self.prefix + "%"])
            for r in rows:
                out[f"{r['t']}.{r['c']}"] = {"type": r["ty"], "length": r["len"], "collation": None, "nullable": r["n"] == "YES"}
        return out


@pytest.fixture(params=KINDS)
def real(request):
    r = Real(request.param)
    try:
        yield r
    finally:
        asyncio.run(r.drop())


def _stripped(prefix: str, columns: dict) -> dict:
    return {k.replace(prefix, "", 1): v for k, v in columns.items()}


# ---------------------------------------------------------------------------------------------------------------------------------------------
# migrations
# ---------------------------------------------------------------------------------------------------------------------------------------------


async def test_migrations_from_nothing_and_step_by_step_each_step_run_twice_leave_the_same_tables(real):
    steps = await real.steps()
    assert [s.id for s in steps] == ["1", "2", "3", "4", "5", "6", "7"]
    other = Real(real.kind)
    try:
        await real.up([0, 1, 2, 3], times=1)
        await other.up([0, 1, 2, 3], times=2)
        first = _stripped(real.prefix, await real.sql(real.columns))
        second = _stripped(other.prefix, await other.sql(other.columns))
        assert len(first) > 100
        assert first == second
        assert "SiteSites.DataCollections" in first and "SiteDatasets.Id" in first
        # the step "down" of step 2 and up again works too
        await real.sql(lambda db: steps[1].down(db))
        assert "SiteDatasets.Id" not in _stripped(real.prefix, await real.sql(real.columns))
        await real.sql(lambda db: steps[1].up(db))
        assert _stripped(real.prefix, await real.sql(real.columns)) == first
        # step 4 down and up again
        assert "SiteParts.Id" in first and "SiteVersions.Warnings" in first
        await real.sql(lambda db: steps[3].down(db))
        after_down = _stripped(real.prefix, await real.sql(real.columns))
        assert "SiteParts.Id" not in after_down and "SiteVersions.Warnings" not in after_down and "SiteSites.Header" not in after_down
        await real.sql(lambda db: steps[3].up(db))
        assert _stripped(real.prefix, await real.sql(real.columns)) == first
    finally:
        await other.drop()


async def test_a_database_of_step_1_holding_rows_is_upgraded_to_2_and_3_twice_and_the_rows_read_back(real):
    await real.up([0])
    columns = ["Id", "Name", "PathPrefix", "Hosts", "BaseUrl", "Language", "Title", "Description", "FooterText", "Indexable", "Theme", "HomePageId", "Revision", "CreatedAt", "UpdatedAt"]
    values = ["s" * 32, f"Old{EMOJI}", "/old", "[]", "", "en", "T", "D", "", 1, "{}", "p" * 32, 1, "2026-01-01T00:00:00.000Z", "2026-01-01T00:00:00.000Z"]
    marks = ", ".join("?" for _ in columns)
    await real.sql(lambda db: db.query(f"INSERT INTO {real.t('SiteSites')} ({', '.join(real.q(c) for c in columns)}) VALUES ({marks})", values))
    await real.up([1, 2], times=2)
    rows = await real.sql(lambda db: db.query(f"SELECT {real.q('Name')} AS n FROM {real.t('SiteSites')}"))
    assert rows[0]["n"] == f"Old{EMOJI}"


# ---------------------------------------------------------------------------------------------------------------------------------------------
# the store from an empty database (the whole server on it)
# ---------------------------------------------------------------------------------------------------------------------------------------------


def _start(real: Real):
    lazy = real.lazy()
    h = start_site("memory", configure=lambda b: b.use_connection(lazy, table_prefix=real.prefix))
    return h, lazy


def _stop(h, lazy) -> None:
    try:
        h.client.portal.call(lazy.close)
    finally:
        h.dispose()


async def test_step_7_down_and_up_again_twice_and_fresh_steps_1_to_7_equal_steps_1_to_6_then_7(real):
    steps = await real.steps()
    fresh = Real(real.kind)
    try:
        await fresh.up(range(7))
        expected = _stripped(fresh.prefix, await fresh.sql(fresh.columns))
        await real.up(range(6))
        released = _stripped(real.prefix, await real.sql(real.columns))  # the schema of 3.3.0
        assert "SiteSites.SourceRevision" not in released and "SiteThemes.Id" not in released
        await real.up([6], times=2)
        upgraded = _stripped(real.prefix, await real.sql(real.columns))
        assert {"SiteSites.SourceRevision", "SiteVersions.SourceRevision", "SiteSites.IsolateHost", "SiteThemes.Id"} <= set(upgraded)
        assert upgraded == expected
        for _ in range(2):
            await real.sql(lambda db: steps[6].down(db))
            assert _stripped(real.prefix, await real.sql(real.columns)) == released
            await real.sql(lambda db: steps[6].down(db))  # down twice leaves the same
            await real.sql(lambda db: steps[6].up(db))
            await real.sql(lambda db: steps[6].up(db))
            assert _stripped(real.prefix, await real.sql(real.columns)) == expected
    finally:
        await fresh.drop()


def _insert(real: Real, table: str, columns: list[str], values: list) -> None:
    real.run(lambda db: db.query(f"INSERT INTO {real.t(table)} ({', '.join(real.q(c) for c in columns)}) VALUES ({', '.join('?' for _ in columns)})", values))


def test_upgrade_from_the_released_schema_to_step_7_rows_read_back_source_revision_starts_at_0_and_a_feeding_change_raises_it(real):
    asyncio.run(real.up(range(6)))  # 3.3.0: steps 1 to 6
    at = "2026-01-01T00:00:00.000Z"
    _insert(real, "SiteSites", ["Id", "Name", "PathPrefix", "Hosts", "BaseUrl", "Language", "Title", "Description", "FooterText", "Indexable", "Theme", "HomePageId", "Revision", "CreatedAt", "UpdatedAt"],
            ["s1", f"Old{EMOJI}", "/old", "[]", "", "en", "T", "D", "", 1, "{}", "p1", 1, at, at])
    _insert(real, "SiteVersions", ["Id", "SiteId", "Number", "CreatedAt", "EngineVersion", "Routes", "FileCount", "Note", "Warnings"], ["v1", "s1", 1, at, "1.0.0", "[]", 0, "", "[]"])
    real.run(lambda db: db.query(f"UPDATE {real.t('SiteSites')} SET {real.q('ActiveVersionId')} = ? WHERE {real.q('Id')} = ?", ["v1", "s1"]))
    for start in range(2):  # the plugin's own migration run brings the database to step 7; the second start finds nothing to do
        h, lazy = _start(real)
        try:
            a = Api(h)
            store = h.plugin.service.store
            site = a.get("/sites/s1").json()
            assert [site["name"], site["pathPrefix"], site["activeVersionId"], site["isolateHost"], site["rebuildNeeded"]] == [f"Old{EMOJI}", "/old", "v1", False, start == 1]
            site_record = h.client.portal.call(lambda: store.get_site("s1"))
            version = h.client.portal.call(lambda: store.get_version("v1"))
            assert site_record["sourceRevision"] == (0 if start == 0 else 1)
            assert (version.get("sourceRevision") or 0) == 0 and version["number"] == 1
            assert "siteRevision" not in a.get("/versions/v1").json()
            if start == 0:
                # a change that feeds the pages raises the counter in its own transaction
                assert a.put("/sites/s1", {"title": "Changed"}).status_code == 200
                assert h.client.portal.call(lambda: store.get_site("s1"))["sourceRevision"] == 1
                assert a.get("/sites/s1").json()["rebuildNeeded"] is True
                # a change that feeds nothing leaves it
                assert a.post("/sites/s1/maintenance", {"on": True, "message": "m"}).status_code == 200
                assert h.client.portal.call(lambda: store.get_site("s1"))["sourceRevision"] == 1
        finally:
            _stop(h, lazy)


def test_a_version_of_before_has_no_site_revision_or_source_revision_and_rebuild_needed_reads_null_as_0(real):
    h, lazy = _start(real)
    try:
        a = Api(h)
        site = a.site()
        version = publish_on_client(a, site["id"], [site["homePageId"]]).json()
        assert "siteRevision" in a.get(f"/versions/{version['id']}").json()
        real.run(lambda db: db.query(f"UPDATE {real.t('SiteVersions')} SET {real.q('SiteRevision')} = NULL, {real.q('SourceRevision')} = NULL"))
        one = a.get(f"/versions/{version['id']}").json()
        assert "siteRevision" not in one
        assert "siteRevision" not in a.get(f"/sites/{site['id']}/versions").json()["items"][0]
        assert a.get(f"/sites/{site['id']}").json()["rebuildNeeded"] is False
        assert a.put(f"/sites/{site['id']}", {"title": "Changed"}).status_code == 200
        assert a.get(f"/sites/{site['id']}").json()["rebuildNeeded"] is True
    finally:
        _stop(h, lazy)


def test_the_store_works_from_an_empty_database_a_site_pages_a_publish_forms_submissions_redirects_and_paging_round_trip(real):
    h, lazy = _start(real)
    try:
        a = Api(h)
        site = a.site()
        for i in range(5):
            a.page(site["id"], title=f"P{i}", slug=f"p{i}")
        listing = a.get(f"/sites/{site['id']}/pages").json()
        assert len(listing["items"]) >= 5
        published = publish_on_client(a, site["id"], [site["homePageId"]], note=f"n{EMOJI}")
        assert published.status_code == 201
        assert a.post(f"/sites/{site['id']}/redirects", {"fromPath": "/a", "toPath": "/b"}).status_code == 201
        form = a.post(f"/sites/{site['id']}/forms", {"name": "F", "fields": [{"name": "a", "label": "A", "type": "text"}]}).json()
        for i in range(3):
            res = h.client.post(f"{PUBLIC}/forms/{form['id']}", data={"a": f"v{i}{EMOJI}"}, follow_redirects=False)
            assert res.status_code < 400
        subs = a.get(f"/forms/{form['id']}/submissions?page=1&size=2").json()
        assert subs["total"] == 3 and len(subs["items"]) == 2
        assert a.post(f"/sites/{site['id']}/pages", {"title": "dup", "slug": "p1"}).status_code == 409
    finally:
        _stop(h, lazy)


@pytest.mark.parametrize("ch", [EMOJI, KANJI, "\u00e9"], ids=["emoji", "kanji", "accented"])
def test_free_text_limits_take_their_full_length_in_multi_byte_and_astral_characters_and_read_back_unchanged(real, ch):
    h, lazy = _start(real)
    try:
        a = Api(h)

        def rep(n: int) -> str:
            return ch * n

        site = a.site(name=rep(200), pathPrefix=f"/s{ord(ch):x}", title=rep(200), description=rep(500))
        back = a.get(f"/sites/{site['id']}").json()
        assert [back["name"], back["title"], back["description"]] == [rep(200), rep(200), rep(500)]
        put = a.put(f"/sites/{site['id']}", {"name": rep(200), "baseUrl": "https://example.com/" + "a" * (500 - 20)})
        assert put.status_code == 200, put.text
        page = a.page(site["id"], title=rep(200), seo={"title": rep(200), "description": rep(500), "canonicalUrl": "https://example.com/" + "b" * (700 - 20)})
        page_back = a.get(f"/pages/{page['id']}").json()
        assert [page_back["title"], page_back["seo"]["title"], page_back["seo"]["description"]] == [rep(200), rep(200), rep(500)]
        assert a.post(f"/sites/{site['id']}/menus", {"name": rep(100), "items": []}).status_code == 201
        form = a.post(f"/sites/{site['id']}/forms", {"name": rep(100), "fields": [{"name": "a", "label": "A", "type": "text"}], "submitLabel": rep(60),
                                                      "successMessage": rep(500), "errorMessage": rep(500), "consentLabel": rep(300)})
        body = form.json()
        assert [form.status_code, body["name"], body["submitLabel"], body["successMessage"], body["consentLabel"]] == [201, rep(100), rep(60), rep(500), rep(300)]
        assert a.post(f"/sites/{site['id']}/redirects", {"fromPath": "/r", "toPath": "https://example.com/" + "c" * (700 - 20)}).status_code == 201
        pub = publish_on_client(a, site["id"], [site["homePageId"]], note=rep(500))
        assert [pub.status_code, pub.json()["note"]] == [201, rep(500)]
        media = upload(a, site["id"], __import__("base64").b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="), "a.png", {"alt": rep(500)})
        assert [media.status_code, media.json()["alt"]] == [201, rep(500)]
    finally:
        _stop(h, lazy)


# ---------------------------------------------------------------------------------------------------------------------------------------------
# case sensitivity and index keys
# ---------------------------------------------------------------------------------------------------------------------------------------------


def test_redirect_sources_and_version_file_paths_differing_only_in_case_are_different_on_every_engine(real):
    h, lazy = _start(real)
    try:
        a = Api(h)
        lower = a.site(name="a", pathPrefix="/blog")
        # a path prefix is lower case by validation, so two sites never differ only in case
        assert a.client.post("/api/v1/qd/site/sites", json={"name": "b", "pathPrefix": "/Blog"}).status_code == 400
        assert a.post(f"/sites/{lower['id']}/redirects", {"fromPath": "/Old", "toPath": "/x"}).status_code == 201
        assert a.post(f"/sites/{lower['id']}/redirects", {"fromPath": "/old", "toPath": "/y"}).status_code == 201
        assert a.post(f"/sites/{lower['id']}/redirects", {"fromPath": "/old", "toPath": "/z"}).status_code == 409
        assert a.post(f"/sites/{lower['id']}/redirects", {"fromPath": "/OLD", "toPath": "/z"}).status_code == 201
        assert a.client.post("/api/v1/qd/site/sites", json={"name": "c", "pathPrefix": "/blog"}).status_code == 409
    finally:
        _stop(h, lazy)


async def test_version_file_paths_differing_only_in_case_coexist_and_a_real_duplicate_is_refused(real):
    await real.up([0, 1, 2])
    columns = ["VersionId", "Path", "ContentType", "Status", "Content", "ETag"]

    async def insert(path: str) -> None:
        await real.sql(lambda db: db.query(f"INSERT INTO {real.t('SiteVersionFiles')} ({', '.join(real.q(c) for c in columns)}) VALUES (?, ?, ?, ?, ?, ?)",
                                           ["v1", path, "text/plain", 200, "x", "e"]))

    await insert("/Readme.txt")
    await insert("/readme.txt")
    with pytest.raises(Exception):
        await insert("/readme.txt")
    rows = await real.sql(lambda db: db.query(f"SELECT 1 AS x FROM {real.t('SiteVersionFiles')} WHERE {real.q('Path')} = ?", ["/README.TXT"]))
    assert rows == []


async def test_index_key_lengths_the_longest_path_400_and_the_longest_slug_100_go_into_every_unique_index_and_primary_key(real):
    await real.up([0, 1, 2])
    long = "/" + "a" * 399

    def ident(n: str) -> str:
        return n.ljust(32, "x")

    async def insert(table: str, columns: list[str], values: list) -> None:
        await real.sql(lambda db: db.query(f"INSERT INTO {real.t(table)} ({', '.join(real.q(c) for c in columns)}) VALUES ({', '.join('?' for _ in columns)})", values))

    await insert("SiteVersionFiles", ["VersionId", "Path", "ContentType", "Status", "Content", "ETag"], [ident("v"), long, "text/plain", 200, "x", "e"])
    await insert("SiteRedirects", ["Id", "SiteId", "FromPath", "ToPath", "Auto", "CreatedAt"], [ident("r"), ident("s"), long, "/x", 0, "x"])
    page_columns = ["Id", "SiteId", "ParentId", "Slug", "Title", "Position", "Layout", "Document", "SeoTitle", "SeoDescription", "SeoCanonicalUrl", "SeoNoindex", "InSitemap",
                    "Status", "Revision", "CreatedAt", "UpdatedAt"]

    def page(n: str, slug: str) -> list:
        return [ident(n), ident("s"), ident("p"), slug, "t", 0, "default", "{}", "", "", "", 0, 1, "draft", 1, "x", "x"]

    await insert("SitePages", page_columns, page("p1", "a" * 100))
    await insert("SitePages", page_columns, page("p2", "b" * 100))
    with pytest.raises(Exception):
        await insert("SitePages", page_columns, page("p3", "a" * 100))
    if real.kind == "mssql":
        keys = await real.sql(lambda db: db.query(
            "SELECT i.name AS n, i.is_primary_key AS pk, i.type AS ty, SUM(CASE WHEN c.max_length = -1 THEN 9999 ELSE c.max_length END) AS bytes FROM sys.indexes i "
            "JOIN sys.index_columns ic ON ic.object_id = i.object_id AND ic.index_id = i.index_id AND ic.is_included_column = 0 "
            "JOIN sys.columns c ON c.object_id = ic.object_id AND c.column_id = ic.column_id JOIN sys.tables t ON t.object_id = i.object_id "
            "WHERE t.name LIKE ? AND i.index_id > 0 GROUP BY i.name, i.object_id, i.index_id, i.is_primary_key, i.type", [real.prefix + "%"]))
        assert len(keys) > 5
        # a clustered key may hold 900 bytes, a nonclustered one 1700
        assert all(int(k["bytes"]) <= (900 if k["ty"] == 1 else 1700) for k in keys), keys


# ---------------------------------------------------------------------------------------------------------------------------------------------
# step 3 on SQL Server, before and after
# ---------------------------------------------------------------------------------------------------------------------------------------------

DOUBLED = ("short", "title", "url")
OLD_TYPE = {"short": "nvarchar(200)", "title": "nvarchar(500)", "url": "nvarchar(700)"}


async def test_step_3_on_sql_server_the_widths_double_collation_and_nullability_stay_an_indexed_column_is_altered_and_the_long_text_then_fits(real):
    if real.kind != "mssql":
        pytest.skip("step 3 does something on SQL Server only")
    await real.up([0, 1])
    now = await real.sql(real.columns)
    doubled = [(base, col) for base in SPECS for col in SPECS[base]["cols"]] + list(STEP2_COLUMNS)
    doubled = [(base, col) for base, col in doubled if col[1] in DOUBLED]
    assert len(doubled) > 25
    # age the tables to the widths of before step 3 (200, 500, 700), and give one column an index of its own
    for base, (name, kind, nullable, cs) in doubled:
        key = f"{real.names[base]}.{name}"
        if key not in now:
            continue
        collation = f" COLLATE {now[key]['collation']}" if cs else ""
        await real.sql(lambda db, b=base, n=name, k=kind, nl=nullable, c=collation:
                       db.exec(f"ALTER TABLE {real.t(b)} ALTER COLUMN {real.q(n)} {OLD_TYPE[k]}{c} {'NULL' if nl else 'NOT NULL'}"))
    await real.sql(lambda db: db.exec(f"CREATE INDEX IX_name ON {real.t('SiteSites')} ({real.q('Name')})"))
    old = await real.sql(real.columns)
    assert old[f"{real.names['SiteSites']}.Name"]["length"] == 200
    await real.up([2], times=2)
    after = await real.sql(real.columns)
    report: list[str] = []
    doubled_keys = {f"{real.names[b]}.{c[0]}" for b, c in doubled}
    for key, o in old.items():
        n = after[key]
        short = key.replace(real.prefix, "", 1)
        if o["type"] != "nvarchar":
            assert n == o, key
            continue
        report.append(f"{short}: {o['type']}({o['length']}) {o['collation']} {'NULL' if o['nullable'] else 'NOT NULL'} -> {n['type']}({n['length']}) {n['collation']} {'NULL' if n['nullable'] else 'NOT NULL'}")
        assert (n["collation"], n["nullable"]) == (o["collation"], o["nullable"]), key
        if key in doubled_keys:
            assert n["length"] == 2 * o["length"], key
        else:
            assert n == o, key  # ids, content types, language tags, slugs and paths keep their width
    names = real.names
    assert after[f"{names['SiteSites']}.Name"]["length"] == 400
    assert after[f"{names['SiteSites']}.Description"]["length"] == 1000
    assert after[f"{names['SiteRedirects']}.ToPath"]["length"] == 1400
    assert after[f"{names['SitePages']}.Slug"]["length"] == 200
    assert after[f"{names['SitePages']}.Slug"]["collation"] == "Latin1_General_100_BIN2_UTF8"
    assert after[f"{names['SiteVersionFiles']}.Path"]["length"] == 400
    assert after[f"{names['SiteRedirects']}.FromPath"]["length"] == 400
    if os.environ.get("QD_TEST_REPORT"):
        with open(os.environ["QD_TEST_REPORT"], "w", encoding="utf-8") as f:
            f.write("\n".join(report) + "\n")
    columns = ["Id", "Name", "PathPrefix", "Hosts", "BaseUrl", "Language", "Title", "Description", "FooterText", "Indexable", "Theme", "HomePageId", "Revision", "CreatedAt", "UpdatedAt"]
    values = ["s" * 32, EMOJI * 200, "/new", "[]", "", "en", "T", EMOJI * 500, "", 1, "{}", "p" * 32, 1, "2026-01-01T00:00:00.000Z", "2026-01-01T00:00:00.000Z"]
    await real.sql(lambda db: db.query(f"INSERT INTO {real.t('SiteSites')} ({', '.join(real.q(c) for c in columns)}) VALUES ({', '.join('?' for _ in columns)})", values))
    back = await real.sql(lambda db: db.query(f"SELECT {real.q('Name')} AS n, {real.q('Description')} AS d FROM {real.t('SiteSites')}"))
    # 200 and 500 emoji (400 and 1000 UTF-16 units) came back whole: the column is 2x wide
    assert (back[0]["n"], back[0]["d"]) == (EMOJI * 200, EMOJI * 500)


# ---------------------------------------------------------------------------------------------------------------------------------------------
# the 16e race on the real engine
# ---------------------------------------------------------------------------------------------------------------------------------------------


def test_16e_two_creates_of_an_item_page_under_one_parent_at_the_same_moment_give_one_201_and_the_rest_409_on_the_real_engine(real):
    h, lazy = _start(real)
    try:
        a = Api(h)
        site = a.site()
        parent = a.page(site["id"], title="P", slug="p")
        form = a.post(f"/sites/{site['id']}/forms", {"name": "G", "fields": [{"name": "who", "label": "Who", "type": "text"}], "publicFields": ["who"]}).json()
        collection = f"forms/{form['id'].lower()}"
        service = h.plugin.service
        original_save = service.store.save_page

        async def slow_save(*args, **kwargs):
            await asyncio.sleep(0.05)  # yield between the check and the write, so that the race is real
            return await original_save(*args, **kwargs)

        service.store.save_page = slow_save

        async def make(slug: str):
            try:
                await service.create_page(site["id"], {"title": slug, "slug": slug, "parentId": parent["id"], "kind": "item", "itemCollection": collection}, SYSTEM_CALLER)
                return 201
            except SiteError as err:
                return [err.status, err.code]

        async def three():
            return await asyncio.gather(make("one"), make("two"), make("three"))

        results = h.client.portal.call(three)
        assert sorted(results, key=str) == sorted([201, [409, "item_page_exists"], [409, "item_page_exists"]], key=str)
        pages = h.client.portal.call(lambda: service.store.list_pages(site["id"]))
        assert len([p for p in pages if p["kind"] == "item" and p["parentId"] == parent["id"]]) == 1
    finally:
        _stop(h, lazy)
