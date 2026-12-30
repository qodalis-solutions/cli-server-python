"""Migration steps 5 and 6 of the site schema: the site revision of a version, and media on Files (the path and etag of a link, the media
folder of a site).  The upgrade is tested from a step-5 database that holds an old media row (the bug the Node tests missed: a fresh
database cannot show it)."""

from __future__ import annotations

import sqlite3

from qodalis_server_databases import sqlite_connection
from qodalis_server_site.migrations import site_migrations, table_names
from qodalis_server_site.sql_store import SqlSiteStore

from .site_helpers import PNG  # noqa: F401


def cols(raw: sqlite3.Connection, base: str) -> list[str]:
    return [r[1] for r in raw.execute(f'PRAGMA table_info("{table_names()[base]}")')]


def indexes(raw: sqlite3.Connection, base: str) -> dict[str, int]:
    return {r[1]: r[2] for r in raw.execute(f'PRAGMA index_list("{table_names()[base]}")')}


async def step5_database():
    """A database as the release before media on Files left it: steps 1 to 5 applied, one site, one media row of the old shape."""
    raw = sqlite3.connect(":memory:", check_same_thread=False)
    conn = sqlite_connection(raw)
    steps = {m.id: m for m in await site_migrations(table_names()).load()}
    async with conn.session() as db:
        for i in "12345":
            await steps[i].up(db)
    names = table_names()
    return raw, conn, steps


async def test_step_6_adds_the_media_columns_and_indexes_and_moves_old_rows_to_the_unlinked_folder():
    raw, conn, steps = await step5_database()
    names = table_names()
    assert "Path" not in cols(raw, "SiteMedia") and "MediaFolder" not in cols(raw, "SiteSites")
    raw.execute(f'INSERT INTO "{names["SiteMedia"]}" (Id, SiteId, FileName, ContentType, Size, Width, Height, Alt, CreatedAt, CreatedBy) '
                f"VALUES ('M1','S1','photo.png','image/png',10,4,NULL,'old','2026-01-01T00:00:00Z',NULL),"
                f"('M2','S1','b.png','image/png',11,NULL,NULL,'two','2026-01-02T00:00:00Z',NULL)")
    raw.commit()
    async with conn.session() as db:
        await steps["6"].up(db)
        await steps["6"].up(db)  # can run again after a part-way failure
    assert {"Path", "Etag"} <= set(cols(raw, "SiteMedia")) and "MediaFolder" in cols(raw, "SiteSites")
    idx = indexes(raw, "SiteMedia")
    assert idx[f"UX_{names['SiteMedia']}_SiteId_Path"] == 1 and idx[f"IX_{names['SiteMedia']}_Path"] == 0
    rows = {r[0]: r[1:] for r in raw.execute(f'SELECT Id, Path, Etag FROM "{names["SiteMedia"]}"')}
    assert rows == {"M1": ("/.unlinked/M1/photo.png", ""), "M2": ("/.unlinked/M2/b.png", "")}  # distinct, so the unique index holds

    # The store on that database: the old rows are listed and read as missing, a new link works
    store = SqlSiteStore(conn)
    await store.ready()
    old = await store.get_media("M1")
    assert (old["path"], old["fileName"], old["alt"], old["etag"]) == ("/.unlinked/M1/photo.png", "photo.png", "old", "")
    fresh = {**old, "id": "M3", "path": "/files/new.png", "fileName": "new.png", "etag": "e"}
    await store.save_media(fresh, create=True)
    assert (await store.get_media_by_path("S1", "/files/new.png"))["id"] == "M3"


async def test_step_6_down_removes_what_up_added_and_goes_up_again():
    raw, conn, steps = await step5_database()
    names = table_names()
    async with conn.session() as db:
        await steps["6"].up(db)
        await steps["6"].down(db)
    assert "Path" not in cols(raw, "SiteMedia") and "Etag" not in cols(raw, "SiteMedia") and "MediaFolder" not in cols(raw, "SiteSites")
    assert not [i for i in indexes(raw, "SiteMedia") if i.endswith("_Path")]
    async with conn.session() as db:
        await steps["6"].up(db)
    assert "Path" in cols(raw, "SiteMedia")
    assert names


async def test_a_fresh_database_has_every_step_and_the_site_revision_of_a_version():
    raw = sqlite3.connect(":memory:", check_same_thread=False)
    store = SqlSiteStore(sqlite_connection(raw))
    await store.ready()
    assert "SiteRevision" in cols(raw, "SiteVersions") and "Path" in cols(raw, "SiteMedia") and "MediaFolder" in cols(raw, "SiteSites")


async def test_step_5_adds_the_site_revision_once_and_goes_down():
    raw = sqlite3.connect(":memory:", check_same_thread=False)
    conn = sqlite_connection(raw)
    steps = {m.id: m for m in await site_migrations(table_names()).load()}
    async with conn.session() as db:
        for i in "1234":
            await steps[i].up(db)
    assert "SiteRevision" not in cols(raw, "SiteVersions")
    async with conn.session() as db:
        await steps["5"].up(db)
        await steps["5"].up(db)
    assert cols(raw, "SiteVersions").count("SiteRevision") == 1
    async with conn.session() as db:
        await steps["5"].down(db)
    assert "SiteRevision" not in cols(raw, "SiteVersions")
