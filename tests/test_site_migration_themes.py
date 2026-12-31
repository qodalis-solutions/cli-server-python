"""Migration step 7 of the site schema (themes, texts, maintenance, scripts, actions, version sources): a database at step 6 reaches the
full shape without losing a row, the step runs again and goes down."""

from __future__ import annotations

import sqlite3

from qodalis_server_databases import sqlite_connection
from qodalis_server_site.migrations import SITE_TABLES, STEP7_COLUMNS, STEP7_INDEXES, site_migrations, table_names
from qodalis_server_site.sql_store import SqlSiteStore

NEW_TABLES = ("SiteThemes", "SiteThemeFiles", "SiteActionPresses", "SiteActionCounters", "SiteVersionSources")


def cols(raw: sqlite3.Connection, base: str) -> list[str]:
    return [r[1] for r in raw.execute(f'PRAGMA table_info("{table_names()[base]}")')]


def tables(raw: sqlite3.Connection) -> set[str]:
    return {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def indexes(raw: sqlite3.Connection, base: str) -> dict[str, int]:
    return {r[1]: r[2] for r in raw.execute(f'PRAGMA index_list("{table_names()[base]}")')}


async def step6_database():
    raw = sqlite3.connect(":memory:", check_same_thread=False)
    conn = sqlite_connection(raw)
    steps = {m.id: m for m in await site_migrations(table_names()).load()}
    async with conn.session() as db:
        for i in "123456":
            await steps[i].up(db)
    return raw, conn, steps


async def test_a_database_at_step_6_reaches_the_full_shape_and_keeps_its_rows():
    raw, conn, steps = await step6_database()
    names = table_names()
    assert not (set(names[b] for b in NEW_TABLES) & tables(raw))
    assert "ThemeId" not in cols(raw, "SiteSites") and "Decorative" not in cols(raw, "SiteMedia")
    raw.execute(f'INSERT INTO "{names["SiteForms"]}" (Id, SiteId, Name, Fields, SubmitLabel, SuccessMessage, ErrorMessage, ConsentLabel, Notify, RetentionDays, UpdatedAt) '
                "VALUES ('F1','S1','Contact','[]','Send','ok','no',NULL,0,0,'2026-01-01T00:00:00Z')")
    raw.commit()
    async with conn.session() as db:
        await steps["7"].up(db)
        await steps["7"].up(db)  # can run again after a part-way failure
    assert set(names[b] for b in NEW_TABLES) <= tables(raw)
    for base, col in STEP7_COLUMNS:
        assert col[0] in cols(raw, base), (base, col[0])
    for base, name, _cols, unique in STEP7_INDEXES:
        assert indexes(raw, base)[f"{'UX' if unique else 'IX'}_{names[base]}_{name}"] == (1 if unique else 0)
    assert {"Pressed", "Refused", "LastRefusedReason"} <= set(cols(raw, "SiteActionCounters"))
    # the trust of a theme's scripts (JSON text, nullable), edited into step 7 in place
    assert "Trust" in cols(raw, "SiteThemes")
    # An old form row reads as moderated (null: the behaviour before the setting)
    store = SqlSiteStore(conn)
    await store.ready()
    assert (await store.get_form("F1"))["moderation"] is True


async def test_step_7_down_removes_what_up_added_and_goes_up_again():
    raw, conn, steps = await step6_database()
    names = table_names()
    async with conn.session() as db:
        await steps["7"].up(db)
        await steps["7"].down(db)
    assert not (set(names[b] for b in NEW_TABLES) & tables(raw))
    assert "ThemeId" not in cols(raw, "SiteSites") and "Encoding" not in cols(raw, "SiteVersionFiles") and "Decorative" not in cols(raw, "SiteMedia")
    assert not [i for i in indexes(raw, "SiteSites") if i.endswith("_ThemeId")]
    async with conn.session() as db:
        await steps["7"].up(db)
    assert "Actions" in cols(raw, "SiteSites")


async def test_a_fresh_database_has_every_table_of_step_7():
    raw = sqlite3.connect(":memory:", check_same_thread=False)
    store = SqlSiteStore(sqlite_connection(raw))
    await store.ready()
    names = table_names()
    assert set(names[b] for b in SITE_TABLES) <= tables(raw)
    assert [m.id for m in await site_migrations(names).load()][-1] == "7"
