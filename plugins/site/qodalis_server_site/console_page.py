"""The Qodalis Console's Site page (``@qodalis/console-module-site``), served at ``/qd/modules/site``: sites, pages and the
block editor, menus, media, forms, theme, versions and redirects."""

from __future__ import annotations

import os
from typing import Optional

from qodalis_server_abstractions.console_modules import CONSOLE_MODULES_PREFIX, ConsoleModulePage, module_page_of

from .model import SitePermissions

SITE_CONSOLE_PREFIX = f"{CONSOLE_MODULES_PREFIX}/site"

#: The page's registration (entry and styles are added when served).
SITE_CONSOLE_PAGE = {
    "id": "site",
    "title": "Site",
    "titles": {
        "es": "Sitio", "fr": "Site", "de": "Website", "pt": "Site", "it": "Sito",
        "ja": "サイト", "ko": "사이트", "zh": "网站", "ru": "Сайт", "ro": "Site",
    },
    "icon": "🌐",
    "group": "content",
    "order": 20,
    "permission": SitePermissions.READ,
}


def site_page(directory: "str | bool | None" = None) -> Optional[ConsoleModulePage]:
    """The page: ``directory`` another build, ``False`` none, default the copy in the package (``console/``,
    ``scripts/copy_console.py``); ``None`` when there is no build (the plugin works without the page)."""
    return module_page_of(os.path.dirname(os.path.abspath(__file__)), directory, SITE_CONSOLE_PREFIX, SITE_CONSOLE_PAGE)
