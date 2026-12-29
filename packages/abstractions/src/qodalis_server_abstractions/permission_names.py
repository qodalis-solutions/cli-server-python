"""Names of permissions the abstractions package itself refers to."""

from __future__ import annotations

__all__ = ["CONSOLE_INSTALL_PERMISSION", "REMOVED_PERMISSION_NAMES", "renamed_permission_text"]

#: The permission the Console's marketplace needs to install, update and remove Console plugins.
CONSOLE_INSTALL_PERMISSION = "console:install"

#: Permissions 3.0.0 accepted under an old name: the resource ``dashboard`` is ``console``.  3.1.0 does not accept the old name; the first start rewrites
#: the grants it finds in stored data (once).
REMOVED_PERMISSION_NAMES = {"dashboard:install": "console:install", "dashboard:*": "console:*"}


def renamed_permission_text(text: str) -> str:
    """``text`` (JSON or a plain value) with every quoted old permission name replaced by the current one; used only by the upgrade of stored data."""
    for old, new in REMOVED_PERMISSION_NAMES.items():
        text = text.replace(f'"{old}"', f'"{new}"')
        if text == old:
            text = new
    return text
