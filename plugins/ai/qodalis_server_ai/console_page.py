"""The Qodalis Console's assistant (``@qodalis/console-module-ai``), served at ``/qd/modules/ai``: a panel next to every page and an entry of the command palette."""

from __future__ import annotations

import os
from typing import Optional

from qodalis_server_abstractions.console_modules import CONSOLE_MODULES_PREFIX, ConsoleModulePage, module_page_of

AI_CONSOLE_PREFIX = f"{CONSOLE_MODULES_PREFIX}/ai"

#: The page's registration (entry and styles are added when served).
AI_CONSOLE_MODULE = {
    "id": "ai",
    "title": "Assistant activity",
    "titles": {
        "es": "Actividad del asistente", "fr": "Activité de l’assistant", "de": "Assistent-Aktivität", "pt": "Atividade do assistente",
        "it": "Attività dell’assistente", "ja": "アシスタントのアクティビティ", "ko": "어시스턴트 활동", "zh": "助手活动", "ru": "Активность ассистента",
        "ro": "Activitatea asistentului",
    },
    "icon": "✨",
    "group": "operations",
    "order": 5,
    "permission": "ai:use",
    "widgets": ["panel", "palette"],
}


def ai_page(directory: "str | bool | None" = None) -> Optional[ConsoleModulePage]:
    """The page: ``directory`` another build, ``False`` none, default the copy in the package (``console/``); ``None`` when there is no build (the plugin
    works without the page)."""
    return module_page_of(os.path.dirname(os.path.abspath(__file__)), directory, AI_CONSOLE_PREFIX, AI_CONSOLE_MODULE)
