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

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"provider": self.provider}
        if self.params:
            out["params"] = dict(self.params)
        if self.allow_custom:
            out["allowCustom"] = True
        return out

    @staticmethod
    def of(value: Any) -> Optional["CliConfigChoicesDeclaration"]:
        if value is None or isinstance(value, CliConfigChoicesDeclaration):
            return value
        if isinstance(value, Mapping):
            return CliConfigChoicesDeclaration(
                provider=value["provider"], params=dict(value["params"]) if value.get("params") else None,
                allow_custom=bool(value.get("allow_custom", value.get("allowCustom", False))),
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
class CliConfigVisibleWhen:
    """A setting that is shown only while another setting of the same section has a value (a hidden setting is not required and keeps its stored value)."""

    #: A setting of the same section.
    key: str
    equals: Any = _UNSET
    #: ``in`` in the JSON.
    in_: Optional[list[Any]] = None
    not_empty: Optional[bool] = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"key": self.key}
        if self.equals is not _UNSET:
            out["equals"] = self.equals
        if self.in_ is not None:
            out["in"] = list(self.in_)
        if self.not_empty is not None:
            out["notEmpty"] = self.not_empty
        return out

    @staticmethod
    def of(value: Any) -> Optional["CliConfigVisibleWhen"]:
        if value is None or isinstance(value, CliConfigVisibleWhen):
            return value
        if isinstance(value, Mapping):
            in_ = value.get("in", value.get("in_"))
            not_empty = value.get("notEmpty", value.get("not_empty"))
            return CliConfigVisibleWhen(
                key=value["key"], equals=value["equals"] if "equals" in value else _UNSET,
                in_=list(in_) if in_ is not None else None, not_empty=not_empty,
            )
        raise TypeError(f"invalid visible_when: {value!r}")

    def holds(self, value: Any) -> bool:
        """Whether the condition holds for the current value of the other setting (``None`` when it has none)."""
        if self.equals is not _UNSET and not _same(value, self.equals):
            return False
        if self.in_ is not None and not any(_same(value, v) for v in self.in_):
            return False
        if self.not_empty is True and (value is None or value == "" or (isinstance(value, list) and len(value) == 0)):
            return False
        return True


def _same(a: Any, b: Any) -> bool:
    return isinstance(a, bool) == isinstance(b, bool) and a == b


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
    #: ``none`` (no connection) is a valid value.
    optional: bool = False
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
                optional=bool(value.get("optional", False)), legacy=dict(value["legacy"]) if value.get("legacy") else None,
            )
        raise TypeError(f"invalid connection declaration: {value!r}")


class CliConfigConnectionHook(Protocol):
    """What the connections service adds to the config API (set by the core once it exists; until then a ``connection`` setting is checked for syntax only)."""

    def check(self, declaration: CliConfigConnectionDeclaration, value: str) -> Union[Optional[str], Awaitable[Optional[str]]]:
        """The reason a name is not accepted by the declaration (it does not exist, wrong kind), or ``None``."""

    def resolve(self, declaration: CliConfigConnectionDeclaration, value: str) -> Optional[dict[str, Any]]:
        """What the stored value stands for (``''`` is the default of the kind, ``none`` nothing): ``{name, type, isDefault}`` or ``None``."""
