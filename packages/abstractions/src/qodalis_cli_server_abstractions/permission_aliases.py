"""Permission names that changed: the resource ``dashboard`` is the old name of ``console`` (the admin UI became the
Qodalis Console), so ``dashboard:install`` and ``console:install`` (and ``dashboard:*`` / ``console:*``) are the same
permission wherever one is checked or granted. Stored grants (users' groups, API tokens, a host's own lists) keep
their old names and keep working.
"""

from __future__ import annotations

from typing import Any, Iterable

#: Old resource name -> new resource name.
_RESOURCE_ALIASES: dict[str, str] = {"dashboard": "console"}

#: The permission the Console's marketplace needs to install, update and remove Console plugins.
CONSOLE_INSTALL_PERMISSION = "console:install"
#: Deprecated: use :data:`CONSOLE_INSTALL_PERMISSION`; equivalent to it.
DASHBOARD_INSTALL_PERMISSION = "dashboard:install"

__all__ = [
    "CONSOLE_INSTALL_PERMISSION",
    "DASHBOARD_INSTALL_PERMISSION",
    "canonical_cli_permission",
    "equivalent_cli_permissions",
    "with_cli_permission_aliases",
]


def canonical_cli_permission(permission: str) -> str:
    """The canonical form of a permission for matching: trimmed, lower case, an old resource name replaced by the
    new one (``dashboard:install`` -> ``console:install``, ``Dashboard:*`` -> ``console:*``)."""
    p = permission.strip().lower()
    resource, colon, rest = p.partition(":")
    alias = _RESOURCE_ALIASES.get(resource)
    return p if alias is None else alias + colon + rest


def equivalent_cli_permissions(permission: str) -> list[str]:
    """Every name of a permission, the given one first: ``console:install`` -> ``["console:install",
    "dashboard:install"]``, ``dashboard:install`` -> ``["dashboard:install", "console:install"]``, ``jobs:read`` ->
    ``["jobs:read"]``. For checks against code that matches names exactly (a host's auth adapter)."""
    p = permission.strip()
    resource, colon, rest = p.lower().partition(":")
    rest = colon + rest
    names = [p]
    for old, current in _RESOURCE_ALIASES.items():
        if resource == old:
            names.append(current + rest)
        elif resource == current:
            names.append(old + rest)
    return names


def with_cli_permission_aliases(permissions: Iterable[Any]) -> list[Any]:
    """The list with the new name of every permission granted under an old one added after it
    (``dashboard:install`` -> also ``console:install``), so lists sent to the Console name what it checks. Order and
    the other entries are kept."""
    items = list(permissions)
    out = list(items)
    seen = {p.strip().lower() if isinstance(p, str) else "" for p in items}
    for p in items:
        if not isinstance(p, str):
            continue
        canonical = canonical_cli_permission(p)
        if canonical not in seen:
            seen.add(canonical)
            out.append(canonical)
    return out
