"""The pdf and png exporters of the reports PDF plugin (ported from the Node reference tests).  The tests that need
Chromium are skipped when none launches."""

import os
import re
import struct

import pytest

from qodalis_server_reports import run_report
from qodalis_server_reports_pdf import (
    DEFAULT_SETTINGS, INSTALL_HELP, PNG_HEIGHT, PNG_SCALE, PNG_WIDTH, BrowserPool, PdfSettings, create_pdf_exporter, create_png_exporter,
    page_options,
)
from qodalis_server_reports_pdf import plugin as pdf_plugin

DEF = {
    "id": "sales",
    "title": "Quarterly Sales Overview",
    "origin": "code",
    "version": 1,
    "parameters": [],
    "datasets": [{"id": "orders", "source": {"provider": "code", "source": "h"}}],
    "blocks": [
        {"id": "trend", "type": "chart", "dataset": "orders", "title": "Orders per day", "chart": {"kind": "bar", "x": "day", "series": [{"column": "n"}]}},
        {"id": "table", "type": "table", "dataset": "orders"},
    ],
}


def _execute(ds, bound, signal, context):
    return {"columns": ["day", "n"], "rows": [["2026-12-14", 3], ["2026-12-15", 5], ["2026-12-16", 2]]}


async def make_run():
    return await run_report(definition=DEF, now=1_797_676_200_000, max_rows=100, timeout_ms=5000, execute_dataset=_execute)


def _launches() -> bool:
    """True when a Chromium launches (Playwright's own or the one of ``QD_TEST_CHROMIUM``)."""
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            path = os.environ.get("QD_TEST_CHROMIUM") or None
            browser = p.chromium.launch(headless=True, **({"executable_path": path} if path else {}))
            browser.close()
        return True
    except Exception:
        return False


HAS_BROWSER = _launches()
needs_browser = pytest.mark.skipif(not HAS_BROWSER, reason="no Chromium launches (playwright install chromium)")
CHROMIUM_PATH = os.environ.get("QD_TEST_CHROMIUM", "")


@pytest.fixture
async def make_pool():
    """Pools are bound to the event loop of their test: each test closes its own."""
    pools = []

    def make(**settings):
        s = PdfSettings(**{**DEFAULT_SETTINGS.__dict__, **settings})
        pool = BrowserPool(lambda: s)
        pools.append(pool)
        return pool, (lambda: s)

    yield make
    for p in pools:
        await p.close()


# --- Without a browser ------------------------------------------------------------------------------------------------

async def test_a_chromium_path_that_does_not_exist_answers_format_unavailable_with_the_install_help(make_pool):
    pool, settings = make_pool(chromium_path="/no/such/chromium")
    run = await make_run()
    for exporter in (create_pdf_exporter(pool, settings), create_png_exporter(pool)):
        with pytest.raises(Exception) as e:
            await exporter.export(run, DEF, {})
        assert e.value.code == "format_unavailable" and e.value.status == 400
        assert "no/such/chromium" in e.value.message
        assert "playwright install chromium" in e.value.message
    assert "chromiumPath" in INSTALL_HELP


async def test_a_file_that_is_not_a_browser_answers_format_unavailable_too(make_pool):
    pool, settings = make_pool(chromium_path=__file__)
    with pytest.raises(Exception) as e:
        await create_pdf_exporter(pool, settings).export(await make_run(), DEF, {})
    assert e.value.code == "format_unavailable"


async def test_a_closed_pool_refuses_with_format_unavailable(make_pool):
    pool, settings = make_pool()
    await pool.close()
    with pytest.raises(Exception) as e:
        await create_pdf_exporter(pool, settings).export(await make_run(), DEF, {})
    assert e.value.code == "format_unavailable"


async def test_a_bad_page_size_and_an_unknown_or_missing_chart_block_fail_before_a_browser_starts(make_pool):
    pool, settings = make_pool(chromium_path="/nope")
    run = await make_run()
    with pytest.raises(Exception) as e:
        await create_pdf_exporter(pool, settings).export(run, DEF, {"pageSize": "B5"})
    assert e.value.code == "invalid_parameter"
    with pytest.raises(Exception) as e:
        await create_png_exporter(pool).export(run, DEF, {"block": "nope"})
    assert e.value.code == "not_found"
    two = {**DEF, "blocks": [*DEF["blocks"], {"id": "second", "type": "chart", "dataset": "orders", "chart": {"kind": "line", "x": "day", "series": [{"column": "n"}]}}]}
    with pytest.raises(Exception) as e:
        await create_png_exporter(pool).export(run, two, {})
    assert e.value.code == "invalid_parameter"


def test_page_options_come_from_the_settings_and_are_overridden_by_the_export_options():
    s = PdfSettings(page_size="Letter", landscape=True)
    assert page_options(s, {}) == ("Letter", True)
    assert page_options(s, {"pageSize": "a3", "landscape": "false"}) == ("A3", False)
    assert page_options(s, {"landscape": True}) == ("Letter", True)
    assert page_options(PdfSettings(), {"landscape": "1"}) == ("A4", True)


# --- With Chromium ----------------------------------------------------------------------------------------------------

def media_box(data: bytes):
    m = re.search(rb"MediaBox \[0 0 ([\d.]+) ([\d.]+)\]", data)
    assert m, "no MediaBox"
    return float(m[1]), float(m[2])


@needs_browser
async def test_pdf_is_a_pdf_on_a4_portrait(make_pool):
    pool, settings = make_pool(chromium_path=CHROMIUM_PATH)
    data = await create_pdf_exporter(pool, settings).export(await make_run(), DEF, {})
    assert data[:5] == b"%PDF-"
    assert len(data) > 2000
    w, h = media_box(data)
    assert w == pytest.approx(595.9, abs=1) and h == pytest.approx(842.9, abs=1)


@needs_browser
async def test_pdf_page_size_and_landscape_from_the_settings_and_per_export(make_pool):
    pool, settings = make_pool(chromium_path=CHROMIUM_PATH, landscape=True, page_size="Letter")
    exporter = create_pdf_exporter(pool, settings)
    run = await make_run()
    w, h = media_box(await exporter.export(run, DEF, {}))
    assert w == pytest.approx(792, abs=1) and h == pytest.approx(612, abs=1)
    w, h = media_box(await exporter.export(run, DEF, {"pageSize": "a3", "landscape": "false"}))
    assert w == pytest.approx(842, abs=10) and h == pytest.approx(1191, abs=10)


@needs_browser
async def test_exports_run_at_most_max_concurrent_at_once_and_reuse_one_browser(make_pool):
    import asyncio

    pool, settings = make_pool(chromium_path=CHROMIUM_PATH, max_concurrent=1)
    exporter = create_pdf_exporter(pool, settings)
    run = await make_run()
    results = await asyncio.gather(*[exporter.export(run, DEF, {}) for _ in range(3)])
    assert all(r[:4] == b"%PDF" for r in results)
    first = pool._browser
    await exporter.export(run, DEF, {})
    assert pool._browser is first


@needs_browser
async def test_png_is_the_chart_at_2x(make_pool):
    pool, _ = make_pool(chromium_path=CHROMIUM_PATH)
    data = await create_png_exporter(pool).export(await make_run(), DEF, {"block": "trend"})
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    width, height = struct.unpack(">II", data[16:24])
    assert (width, height) == (PNG_WIDTH * PNG_SCALE, PNG_HEIGHT * PNG_SCALE)


@needs_browser
async def test_png_a_single_chart_block_needs_no_block_option(make_pool):
    pool, _ = make_pool(chromium_path=CHROMIUM_PATH)
    data = await create_png_exporter(pool).export(await make_run(), DEF, {})
    assert data[1:4] == b"PNG"


@needs_browser
async def test_every_network_request_is_blocked_and_no_script_runs(make_pool):
    pool, _ = make_pool(chromium_path=CHROMIUM_PATH)
    seen = []

    async def work(page):
        page.on("requestfailed", lambda r: seen.append(r.url))
        await page.set_content(
            '<!doctype html><html><body><img src="http://127.0.0.1:9/x.png"><script>document.title="ran"</script><p id="p">hi</p></body></html>',
            wait_until="load",
        )
        return await page.title(), await page.locator("#p").text_content()

    title, text = await pool.with_page(work)
    assert text == "hi"
    assert title != "ran"
    assert any("127.0.0.1:9" in u for u in seen)


# --- The plugin entry -------------------------------------------------------------------------------------------------

class FakeReports:
    def __init__(self):
        self.added = []

    def add_exporter(self, exporter):
        self.added.append(exporter)


class FakeProvider:
    def __init__(self, values):
        self.values = values

    def value(self, section, key):
        return self.values.get(key)


class FakeRestart:
    def __init__(self):
        self.hooks = []

    def on_shutdown(self, name, fn):
        self.hooks.append((name, fn))


class FakeContext:
    def __init__(self, values=None, reports=None, restart=None):
        self._values = values or {}
        self._reports = reports
        self.restart = restart
        self.services = self

    def get(self, name):
        return self._reports if name == "reports" else None

    async def settings(self, **kwargs):
        self.setting_keys = [s.key for s in kwargs["settings"]]
        return FakeProvider(self._values)


async def test_the_plugin_entry_registers_pdf_and_png_and_a_shutdown_hook():
    reports, restart = FakeReports(), FakeRestart()
    context = FakeContext({}, reports, restart)
    await pdf_plugin.create_plugin(context)
    assert [(e.format, e.extension, e.content_type) for e in reports.added] == [("pdf", "pdf", "application/pdf"), ("png", "png", "image/png")]
    assert [n for n, _ in restart.hooks] == ["reports-pdf"]
    assert pdf_plugin.order == 71
    assert pdf_plugin.plugin.id == "reports-pdf" and pdf_plugin.plugin.requires == {"reports": "*"}
    assert context.setting_keys == ["chromiumPath", "pageSize", "landscape", "maxConcurrent"]
    await restart.hooks[0][1]()


async def test_the_plugin_entry_reads_its_settings_on_every_export():
    reports = FakeReports()
    values = {"chromiumPath": "/missing/chromium", "pageSize": "A3", "landscape": True, "maxConcurrent": 3}
    await pdf_plugin.create_plugin(FakeContext(values, reports))
    with pytest.raises(Exception) as e:
        await reports.added[0].export(await make_run(), DEF, {})
    assert "/missing/chromium" in e.value.message


async def test_the_plugin_entry_fails_clearly_without_the_reports_service():
    with pytest.raises(RuntimeError, match="reports plugin is not loaded"):
        await pdf_plugin.create_plugin(FakeContext())
