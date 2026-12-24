"""The Qodalis Console's Flows page (``@qodalis/console-module-flows``), served at ``/qcli/modules/flows``."""

from __future__ import annotations

import os
from typing import Optional

from qodalis_cli_server_abstractions.console_modules import CONSOLE_MODULES_PREFIX, ConsoleModulePage, module_page_of

FLOWS_CONSOLE_PREFIX = f"{CONSOLE_MODULES_PREFIX}/flows"

#: The page's registration (entry and styles are added when served).
FLOWS_CONSOLE_PAGE = {
    "id": "flows",
    "title": "Flows",
    "titles": {
        "es": "Flujos", "fr": "Flux", "de": "Abläufe", "pt": "Fluxos", "it": "Flussi",
        "ja": "フロー", "ko": "플로우", "zh": "流程", "ru": "Потоки", "ro": "Fluxuri",
    },
    "icon": "🔀",
    "group": "operations",
    "order": 20,
    "permission": "flows:read",
    "widgets": ["overview", "palette"],
    "search": "/?q=",
}


def flows_page(directory: "str | bool | None" = None) -> Optional[ConsoleModulePage]:
    """The page: ``directory`` another build, ``False`` none, default the copy in the package (``console/``); ``None`` when there is
    no build (the plugin works without the page)."""
    return module_page_of(os.path.dirname(os.path.abspath(__file__)), directory, FLOWS_CONSOLE_PREFIX, FLOWS_CONSOLE_PAGE)
