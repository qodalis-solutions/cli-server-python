"""The Qodalis Console's Messaging page (``@qodalis/console-module-messaging``), served at ``/qcli/modules/messaging``: the log,
templates, providers, suppressions, the capture inbox and stats."""

from __future__ import annotations

import os
from typing import Optional

from qodalis_cli_server_abstractions.console_modules import CONSOLE_MODULES_PREFIX, ConsoleModulePage, module_page_of

from .model import MESSAGING_READ

MESSAGING_CONSOLE_PREFIX = f"{CONSOLE_MODULES_PREFIX}/messaging"

#: The page's registration (entry and styles are added when served).
MESSAGING_CONSOLE_PAGE = {
    "id": "messaging",
    "title": "Messaging",
    "titles": {
        "es": "Mensajería", "fr": "Messagerie", "de": "Nachrichten", "pt": "Mensagens", "it": "Messaggistica",
        "ja": "メッセージング", "ko": "메시징", "zh": "消息", "ru": "Сообщения", "ro": "Mesagerie",
    },
    "icon": "✉️",
    "group": "system",
    "order": 40,
    "permission": MESSAGING_READ,
}


def messaging_page(directory: "str | bool | None" = None) -> Optional[ConsoleModulePage]:
    """The page: ``directory`` another build, ``False`` none, default the copy in the package (``console/``,
    ``scripts/copy_console.py``); ``None`` when there is no build (the plugin works without the page)."""
    return module_page_of(os.path.dirname(os.path.abspath(__file__)), directory, MESSAGING_CONSOLE_PREFIX, MESSAGING_CONSOLE_PAGE)
