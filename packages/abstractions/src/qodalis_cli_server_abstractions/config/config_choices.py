"""Choice providers and form hints of settings: lists a setting picks its value from, rows, visibility, the ``connection`` type.

Same contract and JSON as the Node and .NET servers (spec 2026-12-28 connections and secrets, sections 2.5 and 3b)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Mapping, Optional, Protocol, Union

#: The id of a choice provider: lower-case letters, digits, ``_``, ``-`` and ``.`` (``docker.hosts``).
CLI_CONFIG_CHOICE_PROVIDER_ID = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}\Z")

#: A connection name: letters, digits, ``_``, ``.`` and ``-`` (never ``none`` or ``default``).
CLI_CONNECTION_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")

#: Marks a ``visible_when`` condition left out (``equals`` may be ``None`` on purpose).
_UNSET: Any = object()


@dataclass
class CliConfigChoice:
    """One option a choice provider offers for a setting (the Console shows ``label``, ``description`` and ``badge``, stores ``value``)."""

    value: str
    label: Optional[str] = None
    description: Optional[str] = None
    group: Optional[str] = None
    badge: Optional[str] = None
    disabled: Optional[bool] = None

    def to_dict(self) -> dict[str, Any]:
        """The JSON shape (unset members omitted)."""
        out: dict[str, Any] = {"value": self.value}
        for name in ("label", "description", "group", "badge"):
            if getattr(self, name) is not None:
                out[name] = getattr(self, name)
        if self.disabled is not None:
            out["disabled"] = self.disabled
        return out

    @staticmethod
    def of(value: Any) -> Optional["CliConfigChoice"]:
        """A choice from a :class:`CliConfigChoice` or a mapping with a string ``value``; ``None`` for anything else."""
        if isinstance(value, CliConfigChoice):
            return value if isinstance(value.value, str) else None
        if isinstance(value, Mapping) and isinstance(value.get("value"), str):
            return CliConfigChoice(
                value=value["value"], label=value.get("label"), description=value.get("description"),
                group=value.get("group"), badge=value.get("badge"), disabled=value.get("disabled"),
            )
        return None


@dataclass
class CliConfigChoicesDeclaration:
    """A setting whose value is picked from a provider's list: ``string`` (one) or ``string[]`` (several)."""

    #: The id the provider was registered with (``builder.add_choice_provider(id, ...)``): ``connections``, ``permissions``, ``docker.hosts``.
    provider: str
    #: Passed to the provider as ``params`` (as text).
    params: Optional[dict[str, Any]] = None
    #: The list is a suggestion: a value that is not in it is accepted (patterns and names that do not exist yet).
    allow_custom: bool = False
    #: For a flow step input, a job input or a parameter: takes a provider parameter from another input of the same form (``{"project": "project"}``:
    #: the provider's ``project`` is what the input ``project`` holds).  The client resolves it; the server only carries it.
    params_from: Optional[dict[str, str]] = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"provider": self.provider}
        if self.params:
            out["params"] = dict(self.params)
        if self.params_from:
            out["paramsFrom"] = dict(self.params_from)
        if self.allow_custom:
            out["allowCustom"] = True
        return out

    @staticmethod
    def of(value: Any) -> Optional["CliConfigChoicesDeclaration"]:
        if value is None or isinstance(value, CliConfigChoicesDeclaration):
            return value
        if isinstance(value, Mapping):
            params_from = value.get("params_from", value.get("paramsFrom"))
            return CliConfigChoicesDeclaration(
                provider=value["provider"], params=dict(value["params"]) if value.get("params") else None,
                allow_custom=bool(value.get("allow_custom", value.get("allowCustom", False))),
                params_from=dict(params_from) if params_from else None,
            )
        raise TypeError(f"invalid choices declaration: {value!r}")


@dataclass
class CliConfigChoiceRequest:
    """What a choice provider is asked."""

    #: The text the person typed; the registry filters the answer by it on ``value`` and ``label``.
    q: Optional[str] = None
    params: dict[str, str] = field(default_factory=dict)
    #: Who asks (a :class:`CliConfigContext`): a list never shows what the caller may not see or grant.
    caller: Any = None


#: A choice provider: the options, for the caller (sync or async); items are :class:`CliConfigChoice` or mappings.
CliConfigChoiceProvider = Callable[[CliConfigChoiceRequest], Union[list[Any], Awaitable[list[Any]]]]


@dataclass
class CliChoiceProviderOptions:
    """How a provider is registered."""

    #: The caller must hold any one of these permissions; without it the answer is an empty list (not an error), so a form degrades to free text.
    permission: Union[str, list[str], None] = None
    #: Whether the provider offers exactly this value (for the caller of the request): how a setting's value is validated.  Optional: without it the
    #: registry scans the provider's whole answer, but a provider that filters by ``q`` and cuts its answer should have it.  ``has(value, request)``.
    has: Optional[Callable[[str, "CliConfigChoiceRequest"], Any]] = None
    #: Replaces a provider of the same id (a plugin that starts again).
    replace: bool = False

    @staticmethod
    def of(value: Any) -> "CliChoiceProviderOptions":
        if value is None:
            return CliChoiceProviderOptions()
        if isinstance(value, CliChoiceProviderOptions):
            return value
        if isinstance(value, Mapping):
            return CliChoiceProviderOptions(permission=value.get("permission"), has=value.get("has") if callable(value.get("has")) else None, replace=bool(value.get("replace", False)))
        raise TypeError(f"invalid choice provider options: {value!r}")

    @property
    def permissions(self) -> list[str]:
        """The permissions as a list (empty: a signed-in caller is enough)."""
        raw = self.permission if isinstance(self.permission, list) else [self.permission] if self.permission else []
        return [p for p in raw if isinstance(p, str) and p]


@dataclass
class CliChoiceRegistration(CliChoiceProviderOptions):
    """A provider a plugin brings: registered when the plugin is mounted (a ``choices`` list on the plugin result)."""

    id: str = ""
    provider: Optional[CliConfigChoiceProvider] = None


@dataclass
class CliConfigVisibleWhen:
    """A setting that is shown only while another setting of the same section has a value (a hidden setting is not required and keeps its stored value)."""

    #: A setting of the same section.
    key: str
    equals: Any = _UNSET
    #: ``in`` in the JSON.
    in_: Optional[list[Any]] = None
    not_empty: Optional[bool] = None
    #: The text starts with one of these (``tcp://``, ``https://``).  A Console that does not know it shows the setting whenever the other conditions hold.
    starts_with: Optional[list[str]] = None
    #: Holds when any one of these holds (each on its own setting): for a setting several others switch on.  A Console that does not know it shows the setting.
    any_of: Optional[list["CliConfigVisibleWhen"]] = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"key": self.key}
        if self.equals is not _UNSET:
            out["equals"] = self.equals
        if self.in_ is not None:
            out["in"] = list(self.in_)
        if self.not_empty is not None:
            out["notEmpty"] = self.not_empty
        if self.starts_with is not None:
            out["startsWith"] = list(self.starts_with)
        if self.any_of is not None:
            out["anyOf"] = [c.to_dict() for c in self.any_of]
        return out

    @staticmethod
    def of(value: Any) -> Optional["CliConfigVisibleWhen"]:
        if value is None or isinstance(value, CliConfigVisibleWhen):
            return value
        if isinstance(value, Mapping):
            in_ = value.get("in", value.get("in_"))
            not_empty = value.get("notEmpty", value.get("not_empty"))
            starts_with = value.get("startsWith", value.get("starts_with"))
            any_of = value.get("anyOf", value.get("any_of"))
            return CliConfigVisibleWhen(
                key=value["key"], equals=value["equals"] if "equals" in value else _UNSET,
                in_=list(in_) if in_ is not None else None, not_empty=not_empty,
                starts_with=list(starts_with) if starts_with is not None else None,
                any_of=[CliConfigVisibleWhen.of(c) for c in any_of] if any_of is not None else None,
            )
        raise TypeError(f"invalid visible_when: {value!r}")

    def holds(self, value: Any) -> bool:
        """Whether the condition on ``key`` holds for the current value of that setting (``None`` when it has none); ``any_of`` needs :func:`cli_config_condition_holds`."""
        return cli_config_condition_holds(self, lambda _key: value)


def _same(a: Any, b: Any) -> bool:
    return isinstance(a, bool) == isinstance(b, bool) and a == b


def cli_config_condition_holds(when: CliConfigVisibleWhen, value_of: Callable[[str], Any]) -> bool:
    """Whether a ``visible_when`` condition holds, given the value of a setting of the section (``value_of(key)``, ``None`` when it has none)."""
    value = value_of(when.key)
    if when.equals is not _UNSET and not _same(value, when.equals):
        return False
    if when.in_ is not None and not any(_same(value, v) for v in when.in_):
        return False
    if when.not_empty is True and (value is None or value == "" or (isinstance(value, list) and len(value) == 0)):
        return False
    if when.starts_with is not None and not (isinstance(value, str) and any(value.startswith(prefix) for prefix in when.starts_with)):
        return False
    if when.any_of is not None and not any(cli_config_condition_holds(c, value_of) for c in when.any_of):
        return False
    return True


@dataclass
class CliConfigItems:
    """A ``json`` setting edited as rows: one input per field; the stored value stays the same JSON (a list, or with ``key_field`` an object keyed by that field)."""

    #: The row's fields (``CliConfigSettingDefinition``).
    fields: list[Any]
    key_field: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        from .stored_config_provider import cli_config_setting_data

        out: dict[str, Any] = {"fields": [cli_config_setting_data(f) for f in self.fields]}
        if self.key_field:
            out["keyField"] = self.key_field
        return out

    @staticmethod
    def of(value: Any) -> Optional["CliConfigItems"]:
        if value is None or isinstance(value, CliConfigItems):
            return value
        if isinstance(value, Mapping):
            from .stored_config_provider import CliConfigSettingDefinition

            fields = [f if isinstance(f, CliConfigSettingDefinition) else CliConfigSettingDefinition.of(f) for f in value["fields"]]
            return CliConfigItems(fields=fields, key_field=value.get("key_field", value.get("keyField")))
        raise TypeError(f"invalid items: {value!r}")


@dataclass
class CliConfigConnectionDeclaration:
    """A ``connection`` setting: which connection it takes (existence and kind are checked by the connections service)."""

    #: The kind of connection (``sql``, ``redis``, ...).
    kind: Optional[str] = None
    #: The connection types it accepts.
    types: Optional[list[str]] = None
    #: The Console offers ``None``: ``none`` is a value of every connection setting, this says the form shows it.
    optional: bool = False
    #: What ``none`` is called where the choice provider lists it ("None (in memory)"); without it the provider offers "None".
    none_label: Optional[str] = None
    #: How a plugin's old settings map to a connection (the per-plugin upgrade step, see :mod:`qodalis_cli.connections`); a mapping.
    legacy: Optional[dict[str, Any]] = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.kind is not None:
            out["kind"] = self.kind
        if self.types is not None:
            out["types"] = list(self.types)
        if self.optional:
            out["optional"] = True
        if self.none_label:
            out["noneLabel"] = self.none_label
        if self.legacy is not None:
            out["legacy"] = dict(self.legacy)
        return out

    @staticmethod
    def of(value: Any) -> Optional["CliConfigConnectionDeclaration"]:
        if value is None or isinstance(value, CliConfigConnectionDeclaration):
            return value
        if isinstance(value, Mapping):
            return CliConfigConnectionDeclaration(
                kind=value.get("kind"), types=list(value["types"]) if value.get("types") is not None else None,
                optional=bool(value.get("optional", False)), none_label=value.get("noneLabel") or value.get("none_label") or None, legacy=dict(value["legacy"]) if value.get("legacy") else None,
            )
        raise TypeError(f"invalid connection declaration: {value!r}")


class CliConfigConnectionHook(Protocol):
    """What the connections service adds to the config API (set by the core once it exists; until then a ``connection`` setting is checked for syntax only)."""

    def check(self, declaration: CliConfigConnectionDeclaration, value: str) -> Union[Optional[str], Awaitable[Optional[str]]]:
        """The reason a name is not accepted by the declaration (it does not exist, wrong kind), or ``None``."""

    def resolve(self, declaration: CliConfigConnectionDeclaration, value: str) -> Optional[dict[str, Any]]:
        """What the stored value stands for (``''`` is the default of the kind, ``none`` nothing): ``{name, type, isDefault}`` or ``None``."""


#: The hints a form takes besides the setting itself: how it is drawn and where its choices come from (never the key, type, default or meaning).
CLI_CONFIG_HINT_FIELDS = (
    "label", "description", "placeholder", "unit", "group", "advanced", "endpoint", "visible_when", "choices", "items", "editor", "validate",
)


def add_config_hints(settings: list[Any], hints: Mapping[str, Mapping[str, Any]]) -> list[Any]:
    """Adds form hints to the settings of a plugin, in place and by key (so the definitions stay as they were and the hints read as one table).  Raises
    ``ValueError`` on a key the settings do not have or on a member that is not a hint, so a typo or a renamed setting fails at load."""
    for key, hint in hints.items():
        setting = next((s for s in settings if s.key == key), None)
        if setting is None:
            raise ValueError(f"no setting {key} to add hints to")
        for name, value in hint.items():
            if name not in CLI_CONFIG_HINT_FIELDS:
                raise ValueError(f"{name} is not a form hint (setting {key})")
            setattr(setting, name, value)
        # normalise what the dataclass turns into objects (a mapping given as a hint)
        setting.__post_init__()
    return settings
