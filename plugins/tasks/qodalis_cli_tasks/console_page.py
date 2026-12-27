"""The Qodalis Console's Tasks page (``@qodalis/console-module-tasks``), served at ``/qcli/modules/tasks``."""

from __future__ import annotations

import os
from typing import Optional

from qodalis_cli_server_abstractions.console_modules import CONSOLE_MODULES_PREFIX, ConsoleModulePage, module_page_of

TASKS_CONSOLE_PREFIX = f"{CONSOLE_MODULES_PREFIX}/tasks"

#: The page's registration (entry and styles are added when served).
TASKS_CONSOLE_PAGE = {
    "id": "tasks",
    "title": "Tasks",
    "titles": {
        "es": "Tareas", "fr": "Tâches", "de": "Aufgaben", "pt": "Tarefas", "it": "Attività",
        "ja": "タスク", "ko": "작업", "zh": "任务", "ru": "Задачи", "ro": "Sarcini",
    },
    "icon": "✅",
    "group": "operations",
    "order": 25,
    "permission": "tasks:use",
    "widgets": ["menu"],
    "search": "/list?q=",
}


def tasks_page(directory: "str | bool | None" = None) -> Optional[ConsoleModulePage]:
    """The page: ``directory`` another build, ``False`` none, default the copy in the package (``console/``); ``None`` when there is
    no build (the plugin works without the page)."""
    return module_page_of(os.path.dirname(os.path.abspath(__file__)), directory, TASKS_CONSOLE_PREFIX, TASKS_CONSOLE_PAGE)
