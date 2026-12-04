"""The Qodalis Console's Docker page (with its Overview card): ``@qodalis/console-module-docker``, served at
``/qcli/modules/docker``."""

from __future__ import annotations

import os
from typing import Optional

from qodalis_cli_server_abstractions.console_modules import CONSOLE_MODULES_PREFIX, ConsoleModulePage, module_page_of

DOCKER_CONSOLE_PREFIX = f"{CONSOLE_MODULES_PREFIX}/docker"

#: The page's registration (entry and styles are added when served).
DOCKER_CONSOLE_PAGE = {
    "id": "docker",
    "title": "Docker",
    "icon": "🐳",
    "group": "operations",
    "order": 20,
    "permission": "docker:read",
    "widgets": ["overview"],
}


def docker_page(directory: "str | bool | None" = None) -> Optional[ConsoleModulePage]:
    """The page: ``directory`` another build, ``False`` none, default the copy in the package (``console/``,
    ``scripts/copy_console.py``); ``None`` when there is no build."""
    return module_page_of(os.path.dirname(os.path.abspath(__file__)), directory, DOCKER_CONSOLE_PREFIX, DOCKER_CONSOLE_PAGE)
