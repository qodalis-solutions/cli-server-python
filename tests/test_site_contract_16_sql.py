"""THE CONTRACT, 16b (Node: the describe '16b' of site-contract-16.test.ts): SQL Server text columns are 2x the validated length (nvarchar counts UTF-16
units), the third migration step alters existing tables, only on SQL Server, and can run again."""

from __future__ import annotations

import re

from qodalis_server_site.migrations import site_migrations, table_names


class _Session:
    def __init__(self, dialect, exists):
        self.dialect = dialect
        self.exists = exists
        self.sql = []

    async def query(self, *_a, **_k):
        return [{"x": 1}] if self.exists else []

    async def exec(self, sql, *_a, **_k):
        self.sql.append(sql)


async def test_16b_every_free_text_column_is_2x_its_limit_wide_on_sql_server_and_step_3_alters_existing_tables_only_there_and_can_run_again():
    names = table_names()
    steps = await site_migrations(names).load()
    assert [s.id for s in steps] == ["1", "2", "3", "4", "5", "6", "7"]
    assert steps[2].name == "sql server text columns hold the validated length in UTF-16 units"
    db = _Session("mssql", False)
    for step in steps:
        await step.up(db)
    ddl = "\n".join(db.sql)

    def width(table: str, column: str):
        create = next(s for s in db.sql if s.startswith("CREATE TABLE") and names[table] in s.split("(")[0])
        m = re.search(r'\[' + column + r'\] nvarchar\((\d+|max)\)', create) or re.search(r'"' + column + r'" nvarchar\((\d+|max)\)', create)
        assert m, (table, column)
        return float("inf") if m.group(1) == "max" else int(m.group(1))

    limits = [
        ("SiteSites", "Name", 200), ("SiteSites", "Title", 200), ("SiteSites", "Description", 500), ("SiteSites", "BaseUrl", 500), ("SiteSites", "Language", 35),
        ("SitePages", "Title", 200), ("SitePages", "Slug", 100), ("SitePages", "SeoTitle", 200), ("SitePages", "SeoDescription", 500), ("SitePages", "SeoCanonicalUrl", 700),
        ("SitePages", "CreatedBy", 200), ("SitePages", "UpdatedBy", 200), ("SiteRevisions", "CreatedBy", 200), ("SiteMenus", "Name", 100),
        ("SiteForms", "Name", 100), ("SiteForms", "SubmitLabel", 60), ("SiteForms", "SuccessMessage", 500), ("SiteForms", "ErrorMessage", 500), ("SiteForms", "ConsentLabel", 300),
        ("SiteMedia", "Alt", 500), ("SiteMedia", "CreatedBy", 200), ("SiteVersions", "Note", 500), ("SiteVersions", "CreatedBy", 200), ("SiteRedirects", "ToPath", 700),
        ("SiteDatasets", "Name", 100), ("SiteDatasets", "Source", 100),
    ]
    for table, column, limit in limits:
        w = width(table, column)
        # ASCII-validated columns (language tags) may be exactly the limit; free text is 2x
        free = column not in ("Language", "Slug", "ItemCollection", "Source")
        assert [table, column, w >= (limit * 2 if free else limit)] == [table, column, True]
    assert any(re.search(r'ADD \[?"?ItemCollection\]?"? nvarchar\(400\)', s) for s in db.sql)
    # the slug is ASCII-validated: single width (it is indexed), and step 3 never alters it; path columns are never doubled
    assert width("SitePages", "Slug") == 200
    assert width("SiteRedirects", "FromPath") == 400
    # ids, content types and paths keep their width
    assert re.search(r'\[Id\] nvarchar\(32\)', ddl) and re.search(r'\[ContentType\] nvarchar\(100\)', ddl) and re.search(r'\[Path\] nvarchar\(400\) COLLATE', ddl)

    altered = []
    for _ in range(2):
        session = _Session("mssql", True)
        await steps[2].up(session)
        altered.append(session.sql)
    assert altered[0] == altered[1]
    assert len(altered[0]) > 20
    assert not any(re.search(r'ALTER COLUMN \[?"?(Slug|Path|FromPath|PathPrefix)\]?"? ', s) for s in altered[0])
    assert all(re.search(r"ALTER COLUMN .* nvarchar\((400|1000|1400)\)( COLLATE \S+)? (NOT )?NULL$", s) for s in altered[0])
    assert any("Name" in s and re.search(r"nvarchar\(400\) NOT NULL", s) for s in altered[0])
    # a table or column that is not there is skipped
    nothing = _Session("mssql", False)
    await steps[2].up(nothing)
    assert nothing.sql == []
    # not on the other dialects
    for dialect in ("postgres", "mysql", "sqlite"):
        other = _Session(dialect, True)
        await steps[2].up(other)
        assert other.sql == []
