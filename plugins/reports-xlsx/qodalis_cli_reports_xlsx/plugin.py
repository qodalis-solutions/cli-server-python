"""The reports Excel plugin's entry point (``qodalis_cli.plugins``, ``builder.add_plugin``): adds the ``xlsx`` exporter to the
reports plugin's service (``context.services.get("reports")``, its ``add_exporter(exporter)``)."""

from __future__ import annotations

from typing import Any

from qodalis_cli_server_abstractions import CliPluginEntryInfo

from .exporter import xlsx_exporter

#: The plugin: it needs the reports plugin (loaded first).
plugin = CliPluginEntryInfo(
    id="reports-xlsx", package="qodalis-cli-server-plugin-reports-xlsx", title="Reports: Excel", icon="📗",
    requires={"reports": "*"},
)

#: After the reports plugin (70).
order = 71


async def create_plugin(context: Any) -> Any:
    reports = context.services.get("reports")
    if reports is None:
        raise RuntimeError("the reports plugin is not loaded: add it (builder.add_plugin) before reports-xlsx")
    reports.add_exporter(xlsx_exporter)
    return None
