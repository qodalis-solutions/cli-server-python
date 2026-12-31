"""The server plugin packages a host installed (the Qodalis Console's plugins page)."""

from __future__ import annotations

import importlib
import sys
from dataclasses import dataclass, field
from importlib import metadata
from typing import Any

CORE_DISTRIBUTION = "qodalis-server"
PLUGIN_PREFIX = "qodalis-server-plugin-"

# Top-level modules whose distribution does not follow the plugin convention.
_KNOWN_DISTRIBUTIONS = {
    "qodalis_server": CORE_DISTRIBUTION,
    "qodalis_server_abstractions": "qodalis-server-abstractions",
}


@dataclass(frozen=True)
class QdInstalledPlugin:
    """A server plugin package the host installed (users, admin, jobs, a
    storage provider, ...), read from its distribution metadata."""

    #: The distribution name, e.g. ``qodalis-server-plugin-users``.
    id: str
    #: A short name, e.g. ``Users`` or ``Data Explorer Sql``; ``Core`` for the server.
    name: str
    version: str | None = None
    description: str | None = None
    #: One emoji or an image URL; ``None`` when the package has none.
    icon: str | None = None
    #: ``marketplace`` for a server plugin installed at runtime, ``code`` for one the host added through its entry
    #: (``builder.add_plugin``); ``None`` for the host's own.
    source: str | None = None
    #: ``needs-configuration`` when its required settings have no value (it registered nothing);
    #: ``needs-dependencies`` when a plugin it requires is missing, incompatible or did not load.
    status: str | None = None
    #: Those settings (``section.key``) or the reason.
    missing: tuple[str, ...] | None = None
    #: The id of its settings provider (``config get <id>``).
    settings: str | None = None
    #: The plugin's marketplace id (``users``), for a package loaded through its entry.
    plugin_id: str | None = None
    #: Its dependencies on other plugins as declared (normalized: ``before:<range>``); ``None`` when none.
    requires: dict[str, str] | None = field(default=None, hash=False)
    optional: dict[str, str] | None = field(default=None, hash=False)
    #: ``requiresCapability`` in JSON.
    requires_capability: tuple[str, ...] | None = None
    provides: tuple[str, ...] | None = None
    #: What it declared it does beyond its server (``QD_PLUGIN_CAPABILITIES``): shown by the Console before install and on the plugin's row.
    capabilities: tuple[str, ...] | None = None
    #: Its declared dependencies and how each is doing (dicts with the JSON keys).
    dependencies: tuple[Any, ...] | None = field(default=None, hash=False)
    #: Ids of the plugins that hard-require it.
    dependents: tuple[str, ...] | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "icon": self.icon,
        }
        if self.source:
            out["source"] = self.source
        if self.status:
            out["status"] = self.status
        if self.missing:
            out["missing"] = list(self.missing)
        if self.settings:
            out["settings"] = self.settings
        if self.plugin_id:
            out["pluginId"] = self.plugin_id
        if self.requires:
            out["requires"] = dict(self.requires)
        if self.optional:
            out["optional"] = dict(self.optional)
        if self.requires_capability:
            out["requiresCapability"] = list(self.requires_capability)
        if self.provides:
            out["provides"] = list(self.provides)
        if self.capabilities:
            out["capabilities"] = list(self.capabilities)
        if self.dependencies:
            out["dependencies"] = [dict(d) for d in self.dependencies]
        if self.dependents:
            out["dependents"] = list(self.dependents)
        return out

    @classmethod
    def from_distribution(
        cls,
        distribution: str,
        *,
        name: str | None = None,
        version: str | None = None,
        description: str | None = None,
        icon: str | None = None,
    ) -> QdInstalledPlugin:
        """Describes an installed distribution.  Version and description come
        from its metadata; a distribution that is not installed (running from
        source) keeps the given values or ``None``.  The icon is the
        ``__plugin_icon__`` of the distribution's top-level package (see
        :func:`plugin_icon`)."""
        if version is None or description is None:
            try:
                meta = metadata.metadata(distribution)
                version = version or meta.get("Version")
                description = description or meta.get("Summary")
            except metadata.PackageNotFoundError:
                pass
        return cls(
            id=distribution,
            name=name or short_plugin_name(distribution),
            version=version,
            description=description,
            icon=icon or plugin_icon(distribution),
        )


def _normalize(distribution: str) -> str:
    return distribution.lower().replace("_", "-").replace(".", "-")


def _top_level_packages(distribution: str) -> list[str]:
    """The import names a distribution ships: from the installed metadata,
    else by the naming convention (``qodalis-server-plugin-users`` ->
    ``qodalis_server_users``)."""
    wanted = _normalize(distribution)
    try:
        tops = [top for top, dists in metadata.packages_distributions().items()
                if any(_normalize(d) == wanted for d in dists)]
    except Exception:  # pragma: no cover - broken metadata
        tops = []
    for top, dist in _KNOWN_DISTRIBUTIONS.items():
        if dist == distribution:
            tops.append(top)
    if distribution.startswith(PLUGIN_PREFIX):
        tops.append("qodalis_server_" + distribution[len(PLUGIN_PREFIX):].replace("-", "_"))
    return list(dict.fromkeys(tops))


def plugin_icon(distribution: str) -> str | None:
    """The icon a distribution declares: ``__plugin_icon__ = "💳"`` (one
    emoji or an image URL) in its top-level package's ``__init__.py``."""
    for top in _top_level_packages(distribution):
        module = sys.modules.get(top)
        if module is None:
            try:
                module = importlib.import_module(top)
            except Exception:
                continue
        icon = getattr(module, "__plugin_icon__", None)
        if isinstance(icon, str) and icon.strip():
            return icon.strip()
    return None


def short_plugin_name(distribution: str) -> str:
    """``qodalis-server-plugin-data-explorer-sql`` -> ``Data Explorer Sql``,
    ``qodalis-server`` -> ``Core``; other names are kept as they are."""
    if distribution == CORE_DISTRIBUTION:
        return "Core"
    if distribution.startswith(PLUGIN_PREFIX):
        words = distribution[len(PLUGIN_PREFIX):].replace("_", "-").split("-")
        return " ".join(w.capitalize() for w in words if w)
    return distribution


def distribution_of(obj: Any) -> str | None:
    """The distribution that ships ``obj`` (a module, class or instance), or
    ``None`` for the host application's own code."""
    module_name = obj.__name__ if isinstance(obj, type(sys)) else (
        obj.__module__ if isinstance(obj, type) else type(obj).__module__
    )
    top = (module_name or "").split(".")[0]
    if not top or top == "__main__":
        return None
    try:
        dists = metadata.packages_distributions().get(top)
    except Exception:  # pragma: no cover - broken metadata
        dists = None
    if dists:
        return dists[0]
    if top in _KNOWN_DISTRIBUTIONS:
        return _KNOWN_DISTRIBUTIONS[top]
    if top.startswith("qodalis_server_"):
        return PLUGIN_PREFIX + top[len("qodalis_server_"):].replace("_", "-")
    return None
