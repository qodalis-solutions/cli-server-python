"""The Qodalis Console's Databases page (``@qodalis/console-module-databases``, formerly
``@qodalis/cli-dashboard-module-databases``), served at ``/qcli/databases``, outside the API, so the Console's
``import()`` needs no token; it also puts cards on the Console's Overview.  The old module
:mod:`qodalis_cli_databases.dashboard_page` re-exports these names and the old ones."""

from __future__ import annotations

import os
from typing import Optional

from qodalis_cli_server_abstractions.console_modules import ConsoleModulePage, module_page_of

from .databases import DATABASES_READ

DATABASES_CONSOLE_PREFIX = "/qcli/databases"

#: The page's registration (entry and styles are added when served).
DATABASES_CONSOLE_PAGE = {
    "id": "databases",
    "title": "Databases",
    "titles": {
        "es": "Bases de datos", "fr": "Bases de données", "de": "Datenbanken", "pt": "Bancos de dados",
        "it": "Database", "ja": "データベース", "ko": "데이터베이스", "zh": "数据库", "ru": "Базы данных",
        "ro": "Baze de date",
    },
    "icon": "🗄️",
    "group": "data",
    "order": 20,
    "permission": DATABASES_READ,
    "widgets": ["overview"],
}


def databases_page(directory: str | bool | None = None) -> Optional[ConsoleModulePage]:
    """The page: ``directory`` another build, ``False`` none, default the copy in the package (``console/``,
    ``scripts/copy_console.py``); ``None`` when there is no build."""
    return module_page_of(
        os.path.dirname(os.path.abspath(__file__)), directory, DATABASES_CONSOLE_PREFIX, DATABASES_CONSOLE_PAGE,
    )


# Deprecated names (the admin UI was the "dashboard" before it became the Qodalis Console)

#: Deprecated: use :data:`DATABASES_CONSOLE_PREFIX`.
DATABASES_DASHBOARD_PREFIX = DATABASES_CONSOLE_PREFIX
#: Deprecated: use :data:`DATABASES_CONSOLE_PAGE`.
DATABASES_DASHBOARD_PAGE = DATABASES_CONSOLE_PAGE
