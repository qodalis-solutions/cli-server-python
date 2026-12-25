"""Console modules: pages plugins add to the Qodalis Console, built in the Console's repo
(``qodalis-console/modules/<dir>``, npm ``@qodalis/console-module-<dir>``, formerly
``@qodalis/cli-dashboard-module-<dir>``) and embedded in the plugin that serves their API.

A plugin copies the module's build into its package (``scripts/copy_console.py``, into ``console/``), finds it with
:func:`find_console_module` and serves it with :func:`console_module_page`: the files at a prefix outside the
API (the Console's ``import()`` sends no token), and the Console extension pointing at them. The server mounts
the pages a plugin lists in ``console_pages`` (or the old ``dashboard_pages``).

The old names (``DASHBOARD_MODULES_PREFIX``, ``DashboardModulePage``, ``find_dashboard_module``,
``dashboard_module_identity``, ``dashboard_module_page``) are deprecated aliases, also importable from the old module
:mod:`qodalis_cli_server_abstractions.dashboard_modules`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass
from typing import Any, Mapping, Optional

__all__ = [
    "CONSOLE_MODULES_PREFIX",
    "CONSOLE_MODULE_PACKAGE_PREFIX",
    "LEGACY_CONSOLE_MODULE_PACKAGE_PREFIX",
    "ConsoleModulePage",
    "console_module_identity",
    "console_module_package_names",
    "console_module_page",
    "find_console_module",
    "module_page_of",
    "official_console_module_id",
    # Deprecated names
    "DASHBOARD_MODULES_PREFIX",
    "DashboardModulePage",
    "dashboard_module_identity",
    "dashboard_module_page",
    "find_dashboard_module",
]

#: Where the plugin pages are served (``/qcli/modules/<id>``), clear of what plugins serve at ``/qcli/<name>``.
CONSOLE_MODULES_PREFIX = "/qcli/modules"

#: The npm scope and prefix of the official Console module packages: ``@qodalis/console-module-<id>``.
CONSOLE_MODULE_PACKAGE_PREFIX = "@qodalis/console-module-"
#: The old prefix of the official Console module packages (``@qodalis/cli-dashboard-module-<id>``), still recognised.
LEGACY_CONSOLE_MODULE_PACKAGE_PREFIX = "@qodalis/cli-dashboard-module-"

_OFFICIAL_MODULE = re.compile(r"^@qodalis/(?:console-module-|cli-dashboard-module-)([a-z0-9][a-z0-9-]{0,39})$")


def official_console_module_id(name: Any) -> Optional[str]:
    """The id of an official Console module package, from either name family: ``@qodalis/console-module-jobs`` and
    the old ``@qodalis/cli-dashboard-module-jobs`` both give ``jobs``. ``None`` for any other package."""
    if not isinstance(name, str):
        return None
    match = _OFFICIAL_MODULE.match(name)
    return match.group(1) if match else None


def console_module_package_names(module_id: str) -> tuple[str, str]:
    """The package names an official module is published under, the new name first: ``jobs`` ->
    ``("@qodalis/console-module-jobs", "@qodalis/cli-dashboard-module-jobs")``."""
    return f"{CONSOLE_MODULE_PACKAGE_PREFIX}{module_id}", f"{LEGACY_CONSOLE_MODULE_PACKAGE_PREFIX}{module_id}"


@dataclass(frozen=True)
class ConsoleModulePage:
    """A module's files (an ASGI app serving them without caching) at ``prefix``, and its Console extension
    (the JSON shape of ``GET /api/v1/qcli/console/extensions``)."""

    prefix: str
    app: Any
    extension: Mapping[str, Any]


def find_console_module(package_dir: str, directory: Optional[str] = None, folder: str = "console") -> Optional[str]:
    """The module's build: ``directory`` when given, else the copy in ``<package_dir>/<folder>`` (default
    ``console``); ``None`` when it holds no ``extension.js``."""
    candidate = directory or os.path.join(package_dir, folder)
    return candidate if os.path.isfile(os.path.join(candidate, "extension.js")) else None


#: ``/*! <package> <version> */``, the first line of a module's ``extension.js`` (the Console repo's module builds).
_MODULE_BANNER = re.compile(r"^/\*!\s+((?:@[a-z0-9-~][a-z0-9-._~]*/)?[a-z0-9-~][a-z0-9-._~]*)\s+(\S{1,50})\s+\*/")
_MODULE_PACKAGE = re.compile(r"console-module-|cli-dashboard-")


def console_module_identity(directory: str) -> Optional[dict[str, str]]:
    """The npm package and version of a module's build (``{"package", "version"}``): the banner of its
    ``extension.js`` (any package name), else the ``package.json`` of the npm package whose ``dist`` it is (named
    ``…console-module-…`` or ``…cli-dashboard-…``). ``None`` when neither says."""
    try:
        with open(os.path.join(directory, "extension.js"), encoding="utf-8", errors="replace") as f:
            banner = _MODULE_BANNER.match(f.read(300))
        if banner:
            return {"package": banner.group(1), "version": banner.group(2)}
    except OSError:
        pass
    for candidate in (os.path.join(directory, "package.json"), os.path.join(directory, "..", "package.json")):
        try:
            with open(candidate, encoding="utf-8") as f:
                pkg = json.load(f)
        except (OSError, ValueError):
            continue
        name, version = (pkg.get("name"), pkg.get("version")) if isinstance(pkg, dict) else (None, None)
        if isinstance(name, str) and _MODULE_PACKAGE.search(name) and isinstance(version, str):
            return {"package": name, "version": version}
    return None


def _content_hash(path: str) -> Optional[str]:
    if not os.path.isfile(path):
        return None
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()[:12]


from .http_cache import CliCacheControl  # noqa: E402


def console_module_page(directory: str, prefix: str, extension: Mapping[str, Any]) -> ConsoleModulePage:
    """Serves the build in ``directory`` at ``prefix`` and completes ``extension`` (``id``, ``title``, ``titles``,
    ``icon``, ``group``, ``order``, ``permission``, ``widgets``, ``search``) with ``entry`` and ``styles``, whose
    URLs carry the files' content hash (``?v=``), so a new build is fetched at once. ``package`` and ``version`` come
    from the build (:func:`console_module_identity`) unless ``extension`` gives them."""
    from starlette.staticfiles import StaticFiles

    hashes = {"extension.js": _content_hash(os.path.join(directory, "extension.js")), "extension.css": _content_hash(os.path.join(directory, "extension.css"))}

    class _ModuleFiles(StaticFiles):
        async def get_response(self, path: str, scope: Any):  # type: ignore[override]
            response = await super().get_response(path, scope)
            # The file is asked for with its content hash (``?v=``): immutable only when ``v`` is the hash of the file this copy serves.  During a rolling
            # update one copy can get the URL of the new build and hold the old file: that answer must not be kept for a year.
            from urllib.parse import parse_qs

            asked = (parse_qs(scope.get("query_string", b"").decode("latin-1")).get("v") or [None])[0]
            current = hashes.get(path.lstrip("/"))
            response.headers["Cache-Control"] = CliCacheControl.IMMUTABLE if asked and current and asked == current else "no-cache"
            return response

    prefix = "/" + prefix.strip("/")
    out: dict[str, Any] = {k: v for k, v in dict(extension).items() if v is not None and k not in ("entry", "styles")}
    if not out.get("widgets"):
        out.pop("widgets", None)
    identity = console_module_identity(directory)
    if identity:
        out = {**identity, **out}
    out["entry"] = f"{prefix}/extension.js?v={_content_hash(os.path.join(directory, 'extension.js'))}"
    css = _content_hash(os.path.join(directory, "extension.css"))
    if css:
        out["styles"] = [f"{prefix}/extension.css?v={css}"]
    return ConsoleModulePage(prefix=prefix, app=_ModuleFiles(directory=directory), extension=out)


def module_page_of(
    package_dir: str,
    directory: Optional[str] | bool,
    prefix: str,
    extension: Mapping[str, Any],
) -> Optional[ConsoleModulePage]:
    """The page of a plugin: ``directory`` ``False`` leaves it out, a path serves that build, ``None`` the copy in
    the package (``console/``); ``None`` when there is no build."""
    if directory is False:
        return None
    found = find_console_module(package_dir, directory if isinstance(directory, str) else None)
    if not found:
        logging.getLogger(__name__).warning(
            "[qcli] the Console's %s page was not found; the Console will not show it", extension.get("id"),
        )
        return None
    return console_module_page(found, prefix, extension)


# Deprecated names (the admin UI was the "dashboard" before it became the Qodalis Console)

#: Deprecated: use :data:`CONSOLE_MODULES_PREFIX`.
DASHBOARD_MODULES_PREFIX = CONSOLE_MODULES_PREFIX
#: Deprecated: use :class:`ConsoleModulePage`.
DashboardModulePage = ConsoleModulePage
#: Deprecated: use :func:`console_module_identity`.
dashboard_module_identity = console_module_identity
#: Deprecated: use :func:`console_module_page`.
dashboard_module_page = console_module_page


def find_dashboard_module(package_dir: str, directory: Optional[str] = None) -> Optional[str]:
    """Deprecated: use :func:`find_console_module`. Looks for the copy in the old ``dashboard`` folder of the
    package (where plugins built before the rename copy it)."""
    return find_console_module(package_dir, directory, "dashboard")
