"""The reports PDF plugin's entry point (``qodalis_cli.plugins``, ``builder.add_plugin``): adds the ``pdf`` and ``png``
exporters to the reports plugin's service (``context.services.get("reports")``, its ``add_exporter(exporter)``).  The browser
starts with the first export and closes on server shutdown."""

from __future__ import annotations

import math
from typing import Any

from qodalis_cli_server_abstractions import CliPluginEntryInfo
from qodalis_cli_server_abstractions.config import CliConfigSettingDefinition, CliConfigValidation

from .browser import DEFAULT_SETTINGS, PAGE_SIZES, BrowserPool, PdfSettings
from .exporters import create_pdf_exporter, create_png_exporter

#: The plugin: it needs the reports plugin (loaded first).
plugin = CliPluginEntryInfo(
    id="reports-pdf", package="qodalis-cli-server-plugin-reports-pdf", title="Reports: PDF", icon="📕",
    requires={"reports": "*"},
)

#: After the reports plugin (70).
order = 71


def settings() -> list[CliConfigSettingDefinition]:
    return [
        CliConfigSettingDefinition(key="chromiumPath", label="Chromium path",
                                   description="The Chromium or Chrome executable; empty: Playwright's managed Chromium (playwright install chromium)",
                                   type="string", default="", validation=CliConfigValidation(max=500)),
        CliConfigSettingDefinition(key="pageSize", label="Page size", description="Paper size of the PDF", type="enum",
                                   default="A4", validation=CliConfigValidation(options=list(PAGE_SIZES))),
        CliConfigSettingDefinition(key="landscape", label="Landscape", description="Print landscape instead of portrait",
                                   type="boolean", default=False),
        CliConfigSettingDefinition(key="maxConcurrent", label="Max concurrent",
                                   description="Pages rendered at once (PDF and PNG exports wait for a free slot)",
                                   type="number", default=2, validation=CliConfigValidation(min=1, max=8)),
    ]


async def create_plugin(context: Any) -> Any:
    reports = context.services.get("reports")
    if reports is None:
        raise RuntimeError("the reports plugin is not loaded: add it (builder.add_plugin) before reports-pdf")
    provider = await context.settings(title="Reports: PDF", description="PDF and PNG export through headless Chromium", settings=settings())

    def current() -> PdfSettings:  # read on every export: a changed setting applies to the next one
        size = str(provider.value("settings", "pageSize") or "")
        raw = provider.value("settings", "maxConcurrent")
        ok = isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw) and raw >= 1
        return PdfSettings(
            chromium_path=str(provider.value("settings", "chromiumPath") or "").strip(),
            page_size=size if size in PAGE_SIZES else DEFAULT_SETTINGS.page_size,
            landscape=provider.value("settings", "landscape") is True,
            max_concurrent=min(8, int(raw)) if ok else DEFAULT_SETTINGS.max_concurrent,
        )

    pool = BrowserPool(current)
    reports.add_exporter(create_pdf_exporter(pool, current))
    reports.add_exporter(create_png_exporter(pool))
    if context.restart is not None and hasattr(context.restart, "on_shutdown"):
        context.restart.on_shutdown("reports-pdf", pool.close)
    return None
