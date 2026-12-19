"""The Qodalis Console's Reports page (``@qodalis/console-module-reports``), served at ``/qcli/modules/reports``: reports, the
viewer, the builder and the schedules."""

from __future__ import annotations

import os
from typing import Optional

from qodalis_cli_server_abstractions.console_modules import CONSOLE_MODULES_PREFIX, ConsoleModulePage, module_page_of

from .records import ReportsPermissions

REPORTS_CONSOLE_PREFIX = f"{CONSOLE_MODULES_PREFIX}/reports"

#: The page's registration (entry and styles are added when served).
REPORTS_CONSOLE_PAGE = {
    "id": "reports",
    "title": "Reports",
    "titles": {
        "es": "Informes", "fr": "Rapports", "de": "Berichte", "pt": "Relatórios", "it": "Report",
        "ja": "レポート", "ko": "보고서", "zh": "报表", "ru": "Отчёты", "ro": "Rapoarte",
    },
    "icon": "📊",
    "group": "insights",
    "order": 10,
    "permission": ReportsPermissions.READ,
}


def reports_page(directory: "str | bool | None" = None) -> Optional[ConsoleModulePage]:
    """The page: ``directory`` another build, ``False`` none, default the copy in the package (``console/``,
    ``scripts/copy_console.py``); ``None`` when there is no build (the plugin works without the page)."""
    return module_page_of(os.path.dirname(os.path.abspath(__file__)), directory, REPORTS_CONSOLE_PREFIX, REPORTS_CONSOLE_PAGE)
