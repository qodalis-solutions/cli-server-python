"""The Qodalis Console's Content page (``@qodalis/console-module-content``), served at ``/qcli/modules/content``: articles and
news links, the editor with revisions, feed sources, comment moderation and the moderation settings."""

from __future__ import annotations

import os
from typing import Optional

from qodalis_cli_server_abstractions.console_modules import CONSOLE_MODULES_PREFIX, ConsoleModulePage, module_page_of

from .common import CONTENT_READ

CONTENT_CONSOLE_PREFIX = f"{CONSOLE_MODULES_PREFIX}/content"

#: The page's registration (entry and styles are added when served).
CONTENT_CONSOLE_PAGE = {
    "id": "content",
    "title": "Content",
    "titles": {
        "es": "Contenido", "fr": "Contenu", "de": "Inhalte", "pt": "Conteúdo", "it": "Contenuti",
        "ja": "コンテンツ", "ko": "콘텐츠", "zh": "内容", "ru": "Контент", "ro": "Conținut",
    },
    "icon": "📰",
    "group": "content",
    "order": 10,
    "permission": CONTENT_READ,
    "widgets": ["overview"],
}


def content_page(directory: "str | bool | None" = None) -> Optional[ConsoleModulePage]:
    """The page: ``directory`` another build, ``False`` none, default the copy in the package (``console/``,
    ``scripts/copy_console.py``); ``None`` when there is no build (the plugin works without the page)."""
    return module_page_of(os.path.dirname(os.path.abspath(__file__)), directory, CONTENT_CONSOLE_PREFIX, CONTENT_CONSOLE_PAGE)
