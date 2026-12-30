"""The setup wizard of a server plugin installed from the Plugin store (spec ``2026-12-30-plugin-setup-wizard-design.md``).

The plan is derived from the settings the package declares (``qodalis.json``: ``config.entries``) plus an optional
``setup`` block; the same pure function runs on the three servers and is checked by shared vectors
(``plugin-setup-vectors.json``).  Every manifest here is the plain JSON object (camelCase keys), as the file holds it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional, Protocol, Sequence

from .config.config_types import has_qd_permission

#: The longest intro (characters).
QD_PLUGIN_SETUP_MAX_INTRO = 500
#: The most permissions a ``setup`` block may ask for.
QD_PLUGIN_SETUP_MAX_PERMISSIONS = 20
#: The file in a plugin's import package that holds its manifest (``<import package>/qodalis.json``).
QD_PLUGIN_MANIFEST_FILE = "qodalis.json"
#: The largest manifest file the server reads (bytes).
QD_PLUGIN_MANIFEST_MAX_BYTES = 256 * 1024

#: Where the setup of an installed plugin stands.
QD_PLUGIN_SETUP_STATES = ("pending", "skipped", "done")
#: The steps of a plan, in their fixed order.
QD_PLUGIN_SETUP_STEP_IDS = ("connections", "secrets", "settings", "permissions")

_PERMISSION_NAME = re.compile(r"[A-Za-z0-9_.*-]+(:[A-Za-z0-9_.*-]+)+", re.ASCII)
_DOCS_LINK = re.compile(r"https://[^\s/]+\S*", re.IGNORECASE)


@dataclass
class QdPluginSetupPermission:
    """A permission a plugin wants granted, with the groups the wizard preselects."""

    name: str
    description: Optional[str] = None
    #: Groups preselected in the wizard; one that does not exist on the server is dropped.
    groups: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, **({"description": self.description} if self.description else {}), "groups": list(self.groups)}


@dataclass
class QdPluginSetupManifest:
    """The optional ``setup`` block of a server plugin's manifest (unknown fields are ignored)."""

    #: One or two sentences at the top of the first step (plain text, at most 500 characters).
    intro: Optional[str] = None
    #: The same per language (``{"ro": "..."}``).
    intros: Optional[dict[str, str]] = None
    #: An ``https`` link shown as "Setup guide".
    docs: Optional[str] = None
    #: At most 20; ignored (the step is left out) when the server has no users plugin.
    permissions: Optional[list[QdPluginSetupPermission]] = None


@dataclass
class QdPluginSetupStep:
    id: str
    #: The setting keys of the step; for ``permissions``, the permission names.
    keys: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "keys": list(self.keys)}


@dataclass
class QdPluginSetupPlan:
    has_setup: bool
    steps: list[QdPluginSetupStep] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"hasSetup": self.has_setup, "steps": [s.to_dict() for s in self.steps]}


def _is_object(value: Any) -> bool:
    return isinstance(value, dict)


def parse_plugin_setup_manifest(raw: Any, on_ignored: Optional[Callable[[str], None]] = None) -> Optional[QdPluginSetupManifest]:
    """The ``setup`` block, or ``None`` when there is none or it is malformed (a malformed block is ignored as a whole;
    ``on_ignored`` hears why, so the caller can log it).  Never raises."""
    if raw is None:
        return None

    def ignore(reason: str) -> None:
        if on_ignored is not None:
            on_ignored(reason)
        return None

    if not _is_object(raw):
        return ignore("qodalis.setup is not an object")
    out = QdPluginSetupManifest()
    if "intro" in raw:
        intro = raw["intro"]
        if not isinstance(intro, str) or len(intro) > QD_PLUGIN_SETUP_MAX_INTRO:
            return ignore("intro is not a text of at most 500 characters")
        if intro.strip():
            out.intro = intro
    if "intros" in raw:
        if not _is_object(raw["intros"]):
            return ignore("intros is not an object")
        intros: dict[str, str] = {}
        for lang, text in raw["intros"].items():
            if not isinstance(text, str) or len(text) > QD_PLUGIN_SETUP_MAX_INTRO:
                return ignore(f"intros.{lang} is not a text of at most 500 characters")
            if text.strip():
                intros[lang] = text
        if intros:
            out.intros = intros
    if "docs" in raw:
        docs = raw["docs"]
        if not isinstance(docs, str) or _DOCS_LINK.fullmatch(docs) is None:
            return ignore("docs is not an https link")
        out.docs = docs
    if "permissions" in raw:
        listed = raw["permissions"]
        if not isinstance(listed, list):
            return ignore("permissions is not a list")
        if len(listed) > QD_PLUGIN_SETUP_MAX_PERMISSIONS:
            return ignore(f"permissions has more than {QD_PLUGIN_SETUP_MAX_PERMISSIONS} entries")
        permissions: list[QdPluginSetupPermission] = []
        seen: set[str] = set()
        for p in listed:
            if not _is_object(p) or not isinstance(p.get("name"), str) or _PERMISSION_NAME.fullmatch(p["name"]) is None:
                return ignore("a permission has no valid name")
            name = p["name"]
            description = p.get("description")
            if description is not None and (not isinstance(description, str) or len(description) > 200):
                return ignore(f"the description of {name} is not a text of at most 200 characters")
            groups = p.get("groups")
            if groups is not None and (not isinstance(groups, list) or not all(isinstance(g, str) and g.strip() for g in groups)):
                return ignore(f"the groups of {name} are not a list of names")
            if name in seen:
                continue
            seen.add(name)
            permissions.append(QdPluginSetupPermission(
                name=name,
                description=description if isinstance(description, str) and description.strip() else None,
                groups=list(dict.fromkeys(groups or [])),
            ))
        if permissions:
            out.permissions = permissions
    return out


def _empty_value(v: Any) -> bool:
    return v is None or (isinstance(v, str) and not v.strip()) or (isinstance(v, list) and len(v) == 0)


def declared_manifest_entries(qodalis: Any) -> list[dict[str, Any]]:
    """The declared settings of a manifest (``config.entries``; entries without a string key are ignored)."""
    config = qodalis.get("config") if _is_object(qodalis) else None
    entries = config.get("entries") if _is_object(config) else None
    return [e for e in (entries if isinstance(entries, list) else []) if _is_object(e) and isinstance(e.get("key"), str) and e["key"] != ""]


def is_secret_entry(e: Mapping[str, Any]) -> bool:
    return e.get("type") == "secret" or e.get("sensitive") is True


def _is_required_empty(e: Mapping[str, Any]) -> bool:
    return e.get("required") is True and _empty_value(e.get("default"))


def plugin_setup_plan(
    qodalis: Any,
    *,
    users_plugin: bool = False,
    can_update_groups: bool = True,
    held: Optional[Sequence[str]] = None,
) -> QdPluginSetupPlan:
    """Turns a package's manifest into the setup plan.  A plugin has setup when a setting is required with an empty
    default, or is a ``connection``, a ``secret`` or ``sensitive``, or its ``setup`` block has an intro or a permission;
    then the steps (each left out when empty): ``connections``, ``secrets``, ``settings`` (required first, then the
    others, ``advanced`` last), ``permissions``.  Pure: no I/O, the same on every server (the shared vectors).

    ``users_plugin``: the server has a users plugin (without one the ``permissions`` step is left out);
    ``can_update_groups``: the caller holds ``groups:update`` (without it the step is left out); ``held``: the
    permissions the caller holds (as granted, wildcards allowed; ``None``: every permission may be granted)."""
    if not _is_object(qodalis):
        return QdPluginSetupPlan(False)
    entries = declared_manifest_entries(qodalis)
    setup = parse_plugin_setup_manifest(qodalis.get("setup"))
    has_setup = (
        any(_is_required_empty(e) or e.get("type") == "connection" or is_secret_entry(e) for e in entries)
        or bool(setup and (setup.intro or setup.intros))
        or bool(setup and setup.permissions)
    )
    if not has_setup:
        return QdPluginSetupPlan(False)
    steps: list[QdPluginSetupStep] = []

    def add(step_id: str, keys: list[str]) -> None:
        if keys:
            steps.append(QdPluginSetupStep(step_id, keys))

    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for e in entries:
        if e["key"] not in seen:
            seen.add(e["key"])
            unique.append(e)
    add("connections", [e["key"] for e in unique if e.get("type") == "connection"])
    add("secrets", [e["key"] for e in unique if e.get("type") != "connection" and is_secret_entry(e)])
    rest = [e for e in unique if e.get("type") != "connection" and not is_secret_entry(e)]
    add("settings", [e["key"] for e in (
        [e for e in rest if e.get("required") is True]
        + [e for e in rest if e.get("required") is not True and e.get("advanced") is not True]
        + [e for e in rest if e.get("required") is not True and e.get("advanced") is True]
    )])
    if users_plugin and can_update_groups is not False:
        grantable = [p for p in (setup.permissions if setup and setup.permissions else []) if held is None or has_qd_permission(held, p.name)]
        add("permissions", [p.name for p in grantable])
    return QdPluginSetupPlan(True, steps)


@dataclass
class QdPluginSetupRecord:
    """The ``setup`` field of an installed plugin's record (the dict ``{"state", "at", "by"}`` in ``installed.json``)."""

    state: str
    #: ISO 8601 UTC of the last change of the state.
    at: str
    #: Who installed, skipped or finished.
    by: str


class IQdPluginSetupAnswers(Protocol):
    """The kept answers (``<data dir>/server-plugins/setup-answers.json``, mode 0600), by plugin id, each under its manifest key.

    An answer is ``{"value": v}``, ``{"secret": name}`` (a secret typed as a value: the file never holds it, only the
    name of the vault secret ``setup:<id>:<key>``) or ``{"secretRef": name}`` (a reference to a saved secret)."""

    def get(self, plugin: str) -> dict[str, dict[str, Any]]: ...

    async def put(self, plugin: str, answers: dict[str, Optional[dict[str, Any]]]) -> None:
        """Adds the answers; a ``None`` removes that key."""
        ...

    async def delete(self, plugin: str) -> None:
        """Removes the plugin's whole entry."""
        ...


def qd_plugin_setup_secret_name(plugin: str, key: str) -> str:
    """The name of the vault secret that holds a typed secret answer until its plugin loads."""
    return f"setup:{plugin}:{key}"


def qd_plugin_setup_secret_prefix(plugin: str) -> str:
    """The prefix of every such secret of a plugin."""
    return f"setup:{plugin}:"


def qd_plugin_config_manifest(settings: Any) -> dict[str, Any]:
    """The ``config`` block of a plugin's ``qodalis.json`` from the settings its entry asks for (one section): what the Plugin store shows
    before install, and what the setup wizard of a server reads (``needsConfiguration`` for a required setting without a default).  The same
    output as ``qdPluginConfigManifest`` of the Node server for the same settings."""
    from .config.stored_config_provider import QdConfigSettingDefinition

    entries: list[dict[str, Any]] = []
    for raw in settings or []:
        s = QdConfigSettingDefinition.of(raw)
        sensitive = s.type == "secret" or s.sensitive is True
        e: dict[str, Any] = {"key": s.key}
        if s.label is not None:
            e["label"] = s.label
        if s.description is not None:
            e["description"] = s.description
        e["type"] = s.type
        e["default"] = None if sensitive else _json_copy(s.default)
        if s.validation is not None:
            e["validation"] = s.validation.to_dict()
        if s.required or (s.validation is not None and s.validation.required):
            e["required"] = True
        if s.requires_restart:
            e["requiresRestart"] = True
        if sensitive:
            e["sensitive"] = True
        if s.editor:
            e["editor"] = s.editor
        if s.choices is not None:
            e["choices"] = s.choices.to_dict()
        if s.connection is not None:
            e["connection"] = s.connection.to_dict()
        for name, value in (("placeholder", s.placeholder), ("unit", s.unit), ("group", s.group)):
            if value is not None:
                e[name] = value
        if s.advanced:
            e["advanced"] = True
        if s.visible_when is not None:
            e["visibleWhen"] = s.visible_when.to_dict()
        if s.items is not None:
            e["items"] = s.items.to_dict()
        entries.append(e)

    def empty(v: Any) -> bool:
        return v is None or (isinstance(v, str) and not v.strip()) or (isinstance(v, list) and len(v) == 0)

    out: dict[str, Any] = {"entries": entries}
    if any(e.get("required") is True and empty(e["default"]) for e in entries):
        out["needsConfiguration"] = True
    return out


def _json_copy(value: Any) -> Any:
    import json

    return None if value is None else json.loads(json.dumps(value))


__all__ = [
    "IQdPluginSetupAnswers",
    "QD_PLUGIN_MANIFEST_FILE",
    "QD_PLUGIN_MANIFEST_MAX_BYTES",
    "QD_PLUGIN_SETUP_MAX_INTRO",
    "QD_PLUGIN_SETUP_MAX_PERMISSIONS",
    "QD_PLUGIN_SETUP_STATES",
    "QD_PLUGIN_SETUP_STEP_IDS",
    "QdPluginSetupManifest",
    "QdPluginSetupPermission",
    "QdPluginSetupPlan",
    "QdPluginSetupRecord",
    "QdPluginSetupStep",
    "declared_manifest_entries",
    "is_secret_entry",
    "parse_plugin_setup_manifest",
    "plugin_setup_plan",
    "qd_plugin_config_manifest",
    "qd_plugin_setup_secret_name",
    "qd_plugin_setup_secret_prefix",
]
