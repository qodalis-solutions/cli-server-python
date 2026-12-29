"""A provider of settings described in code, kept in a config store."""

from __future__ import annotations

import dataclasses
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional, Protocol, Sequence, runtime_checkable

from .config_choices import (
    CliConfigChoicesDeclaration,
    CliConfigConnectionDeclaration,
    CliConfigItems,
    CliConfigVisibleWhen,
    cli_config_condition_holds,
)
from .config_store import CliConfigStoredSection, ICliConfigStore, InMemoryConfigStore, cli_config_store_storage
from .config_types import (
    CLI_CONFIG_KEY,
    CliConfigConflictError,
    CliConfigContext,
    CliConfigEntry,
    CliConfigErrors,
    CliConfigSecretContext,
    CliConfigSecretResolver,
    CliConfigSection,
    CliConfigUpdateResult,
    CliConfigValidation,
    CliConfigValidationError,
    CliConfigValue,
    ICliConfigProvider,
    ICliConfigWriter,
)
from ..secrets import is_secret_reference, secret_reference_name
from .config_validation import clone_cli_config_value, infer_cli_config_entry_type, is_cli_config_secret_ref
from .section_queue import CliSectionQueue


@dataclass
class CliConfigSettingDefinition:
    """A setting of a :class:`CliStoredConfigProvider`."""

    key: str
    type: str
    label: Optional[str] = None
    description: Optional[str] = None
    #: The value when nothing is stored (what the host configured); ``None`` when none.
    default: CliConfigValue = None
    #: Where ``default`` comes from (e.g. ``environment`` when the host read it from a variable); default ``default``.
    source: Optional[str] = None
    #: Can be changed (default true).  A read-only setting shows ``value()`` (or ``default``).
    mutable: bool = True
    requires_restart: bool = False
    #: Never returned; every ``secret`` is sensitive.
    sensitive: bool = False
    validation: Optional[CliConfigValidation] = None
    editor: Optional[str] = None
    #: The live value of a read-only setting (read on every ``get_sections``).
    value: Optional[Callable[[], CliConfigValue]] = None
    #: A further rule on a new value (after the type and ``validation``); the message, or ``None``.
    validate: Optional[Callable[[CliConfigValue], Optional[str]]] = None
    #: Makes the effective value take effect (the stored value, or ``default``
    #: after a reset): called for every stored value when the store is
    #: attached, and after every change.
    apply: Optional[Callable[[CliConfigValue], None]] = None
    #: Must have a value (stored, or a default) for the owner to work: a server plugin without it loads as
    #: ``needs-configuration`` (see :meth:`CliStoredConfigProvider.missing_required`); unlike
    #: ``validation.required`` the value may still be reset.
    required: bool = False
    #: The value is picked from a choice provider's list (``string`` and ``string[]``): the server refuses a value outside it unless ``allow_custom``.
    choices: Optional[CliConfigChoicesDeclaration] = None
    #: The setting takes a connection by name (``type="connection"``).
    connection: Optional[CliConfigConnectionDeclaration] = None
    #: An example shown in the empty input.
    placeholder: Optional[str] = None
    #: Shown after a number (``ms``, ``days``).
    unit: Optional[str] = None
    #: A sub-heading inside the section.
    group: Optional[str] = None
    #: Shown under a collapsed "Advanced" at the end.
    advanced: bool = False
    #: Names where the credentials of a connection or a secret mount are sent (an address, a host, a port, a region, an endpoint).  When such a field of a
    #: saved record changes, the credentials stored with it are not reused: the request must carry them again.
    endpoint: bool = False
    #: Shown only while a setting of the same section has a value; a hidden setting is not required and keeps its stored value.
    visible_when: Optional[CliConfigVisibleWhen] = None
    #: A ``json`` setting edited as rows.
    items: Optional[CliConfigItems] = None

    def __post_init__(self) -> None:
        self.validation = CliConfigValidation.of(self.validation)
        self.choices = CliConfigChoicesDeclaration.of(self.choices)
        self.connection = CliConfigConnectionDeclaration.of(self.connection)
        self.visible_when = CliConfigVisibleWhen.of(self.visible_when)
        self.items = CliConfigItems.of(self.items)

    @staticmethod
    def of(value: Any) -> "CliConfigSettingDefinition":
        """A definition from a :class:`CliConfigSettingDefinition` or a mapping (camelCase or snake_case keys; the data of a definition, as
        :func:`cli_config_setting_data` writes it)."""
        if isinstance(value, CliConfigSettingDefinition):
            return value
        if not isinstance(value, Mapping):
            raise TypeError(f"invalid setting definition: {value!r}")
        v = value
        return CliConfigSettingDefinition(
            key=v["key"], type=v["type"], label=v.get("label"), description=v.get("description"), default=v.get("default"), source=v.get("source"),
            mutable=bool(v.get("mutable", True)), requires_restart=bool(v.get("requires_restart", v.get("requiresRestart", False))),
            sensitive=bool(v.get("sensitive", False)), validation=v.get("validation"), editor=v.get("editor"), required=bool(v.get("required", False)),
            choices=v.get("choices"), connection=v.get("connection"), placeholder=v.get("placeholder"), unit=v.get("unit"), group=v.get("group"),
            advanced=bool(v.get("advanced", False)), endpoint=bool(v.get("endpoint", False)), visible_when=v.get("visible_when", v.get("visibleWhen")), items=v.get("items"),
        )


def cli_config_setting_data(setting: CliConfigSettingDefinition) -> dict[str, Any]:
    """The data of a setting definition (its functions left out) as the API and a manifest carry it: camelCase JSON, members that are not set omitted."""
    out: dict[str, Any] = {"key": setting.key}
    for name, value in (("label", setting.label), ("description", setting.description)):
        if value is not None:
            out[name] = value
    out["type"] = setting.type
    if setting.default is not None:
        out["default"] = clone_cli_config_value(setting.default)
    if setting.source is not None:
        out["source"] = setting.source
    if not setting.mutable:
        out["mutable"] = False
    if setting.requires_restart:
        out["requiresRestart"] = True
    if setting.sensitive:
        out["sensitive"] = True
    if setting.validation is not None:
        out["validation"] = setting.validation.to_dict()
    if setting.editor:
        out["editor"] = setting.editor
    if setting.required:
        out["required"] = True
    if setting.choices is not None:
        out["choices"] = setting.choices.to_dict()
    if setting.connection is not None:
        out["connection"] = setting.connection.to_dict()
    for name, value in (("placeholder", setting.placeholder), ("unit", setting.unit), ("group", setting.group)):
        if value is not None:
            out[name] = value
    if setting.advanced:
        out["advanced"] = True
    if setting.visible_when is not None:
        out["visibleWhen"] = setting.visible_when.to_dict()
    if setting.endpoint:
        out["endpoint"] = True
    if setting.items is not None:
        out["items"] = setting.items.to_dict()
    return out


@dataclass
class CliConfigSectionDefinition:
    """A section of a :class:`CliStoredConfigProvider`."""

    id: str
    settings: list[CliConfigSettingDefinition] = field(default_factory=list)
    title: Optional[str] = None
    description: Optional[str] = None
    #: Keys not in ``settings`` may be added and removed (``None``): a free key/value section.
    allow_custom_keys: bool = False


@runtime_checkable
class CliReloadableConfigProvider(Protocol):
    """A provider that can read one of its sections again from its store when another copy of the server changed it (contract 35.2).
    ``reload_source`` names the plugin that subscribes to ``config:changed`` for it (default: the core does, for every provider that has
    ``reload_section``)."""

    id: str

    async def reload_section(self, section_id: str) -> bool:
        """Reads the section again and applies what changed; whether anything did.  Raises when it cannot, leaving the section as it was."""
        ...

    # A provider may also define ``held_versions() -> {"store": store, "sections": [{"id": ..., "version": ...}]}``: the store of its sections
    # and the version of each this copy holds, for the periodic comparison with the store (contract 36).


def is_reloadable_config_provider(provider: Any) -> bool:
    return callable(getattr(provider, "reload_section", None))


_DIGITS = re.compile(r"^\d+\Z")


class CliStoredConfigProvider(ICliConfigProvider, ICliConfigWriter):
    """A provider of settings described in code, whose changes are kept in an
    :class:`ICliConfigStore`: the server attaches a store when the provider is
    registered and the stored values are applied then.  Which store: the
    host's store for this provider's id (``config stores={...}``,
    ``builder.set_config_store(store, id)``), else the provider's own
    (``store`` option, :meth:`set_store`), else the server's default store
    (``builder.set_config_store(store)``), else in memory.  Built-in providers
    and plugins use it; a host can too::

        builder.add_config_provider(CliStoredConfigProvider(
            id="billing", title="Billing",
            store=JsonFileConfigStore("config/app.json", section="qcli"),
            sections=[CliConfigSectionDefinition(id="invoices", settings=[
                CliConfigSettingDefinition(key="dueDays", type="number", default=30,
                    validation=CliConfigValidation(min=1, max=90),
                    apply=lambda v: setattr(billing, "due_days", v)),
                CliConfigSettingDefinition(key="apiKey", type="secret"),
            ])],
        ))
    """

    def __init__(
        self,
        id: str,
        title: str,
        sections: Sequence[CliConfigSectionDefinition],
        description: Optional[str] = None,
        order: Optional[int] = None,
        required_permission: Optional[str] = None,
        store: Optional[ICliConfigStore] = None,
    ) -> None:
        """``store``: the store this provider's changes are kept in.  The
        host's store for this id still wins; without either the server's
        default store is used (in memory unless the host sets one)."""
        self.id = id
        self.title = title
        self.description = description
        self.order = order
        self.required_permission = required_permission
        #: Changes are saved to the config store.
        self.storage = cli_config_store_storage()
        ids: set[str] = set()
        for section in sections:
            if not CLI_CONFIG_KEY.match(section.id) or section.id in ids:
                raise ValueError(f"invalid or duplicate config section: {section.id}")
            ids.add(section.id)
            keys: set[str] = set()
            for setting in section.settings:
                if not CLI_CONFIG_KEY.match(setting.key) or setting.key in keys:
                    raise ValueError(f"invalid or duplicate config key: {section.id}.{setting.key}")
                keys.add(setting.key)
        self._sections = list(sections)
        self._own_store: Optional[ICliConfigStore] = store
        self._attached: Optional[ICliConfigStore] = None
        self._fallback: Optional[ICliConfigStore] = None
        self._cache: dict[str, CliConfigStoredSection] = {}
        self._secret_resolver: Optional[CliConfigSecretResolver] = None
        #: Reloads and saves of one section run one at a time.
        self._queue = CliSectionQueue()

    @property
    def own_store(self) -> Optional[ICliConfigStore]:
        """The provider's own store (the ``store`` option or :meth:`set_store`); the host's store for this id still wins."""
        return self._own_store

    def set_store(self, store: Optional[ICliConfigStore]) -> "CliStoredConfigProvider":
        """Sets the provider's own store (as the ``store`` option); before the provider is registered."""
        if self._attached is not None:
            raise RuntimeError(f"the config store of {self.id} must be set before the provider is registered")
        self._own_store = store
        return self

    async def attach_store(self, store: ICliConfigStore) -> None:
        """Uses ``store`` and applies the values stored there.  Called by the
        server when the provider is registered, with the store it resolved;
        without it the provider uses its own store, else memory.  Raises when
        the store cannot be read."""
        self._attached = store
        self._cache.clear()
        for section in self._sections:
            stored = await store.read(self.id, section.id)
            self._cache[section.id] = stored
            for setting in section.settings:
                if setting.mutable and setting.key in stored.values and setting.apply is not None:
                    setting.apply(self._read_secret(stored.values[setting.key], section.id, setting.key) if setting.type == "secret" else clone_cli_config_value(stored.values[setting.key]))

    def set_secret_resolver(self, resolver: Optional[CliConfigSecretResolver]) -> "CliStoredConfigProvider":
        """Keeps this provider's ``secret`` settings in the secrets vault: the store holds ``secret://<name>`` for each, a literal written is moved into
        the vault and a reference is resolved on every read.  The server sets it once the vault exists (providers registered earlier get it then); the
        references already stored are applied again.  Without one a secret setting is kept as the literal it was written with."""
        self._secret_resolver = resolver
        if resolver is not None:
            for section in self._sections:
                cached = self._cache.get(section.id)
                values = cached.values if cached is not None else None
                for setting in section.settings:
                    if setting.type != "secret" or not setting.mutable or not values or not is_secret_reference(values.get(setting.key)):
                        continue
                    try:
                        if setting.apply is not None:
                            setting.apply(self._read_secret(values[setting.key], section.id, setting.key))
                    except Exception:  # noqa: BLE001 - a setting that cannot take the resolved value keeps what it had
                        pass
        return self

    def _read_secret(self, stored: CliConfigValue, section: str, key: str, probe: bool = False) -> CliConfigValue:
        """What a stored value of a secret setting stands for: a reference gives the secret's value, or ``None`` when it is missing or unreadable (or
        no vault yet); anything else is itself."""
        if not isinstance(stored, str) or not is_secret_reference(stored):
            return clone_cli_config_value(stored)
        if self._secret_resolver is None:
            return None
        return self._secret_resolver.resolve(stored, CliConfigSecretContext(provider=self.id, section=section, key=key, probe=probe))

    def stored_secrets(self) -> list[dict[str, str]]:
        """The secret settings that hold a string in the store (a reference or a literal), for the vault's usage list and its plain-text scan."""
        found: list[dict[str, str]] = []
        for section in self._sections:
            cached = self._cache.get(section.id)
            if cached is None:
                continue
            for setting in section.settings:
                stored = cached.values.get(setting.key)
                if setting.type == "secret" and setting.mutable and isinstance(stored, str) and stored != "":
                    found.append({"section": section.id, "key": setting.key, "stored": stored})
        return found

    def held_versions(self) -> dict[str, Any]:
        """The store of the sections and the version of each this copy holds (a section not loaded yet holds 0)."""
        cache = self._cache
        return {
            "store": self._ensure_store(),
            "sections": [{"id": s.id, "version": cache[s.id].version if s.id in cache else 0} for s in self._sections],
        }

    async def reload_section(self, section_id: str) -> bool:
        """Reads a section again from the store and runs the ``apply`` of every setting whose effective value changed (another copy of the
        server saved it, contract 35.2); whether anything changed.  A store that cannot be read, or an ``apply`` that raises, leaves the section
        as it was (the values already applied are applied back) and raises."""
        section = self._section(section_id)
        if section is None:
            return False
        return await self._queue.run(section_id, lambda: self._reload_now(section_id, section))

    async def _reload_now(self, section_id: str, section: CliConfigSectionDefinition) -> bool:
        fresh = await self._ensure_store().read(self.id, section_id)
        old = self._cache.get(section_id)
        # A snapshot is applied when its version differs from the one this copy holds, not only when it is greater: a store that lost the section
        # counts again from 1 (contract 38)
        if old is not None and fresh.version == old.version:
            return False

        def effective(values: Optional[Mapping[str, CliConfigValue]], setting: CliConfigSettingDefinition) -> CliConfigValue:
            if values is not None and setting.key in values:
                return self._read_secret(values[setting.key], section_id, setting.key) if setting.type == "secret" else clone_cli_config_value(values[setting.key])
            return clone_cli_config_value(setting.default)

        old_values = old.values if old is not None else None
        changed = [
            s for s in section.settings
            if s.mutable and json.dumps(effective(old_values, s), sort_keys=True) != json.dumps(effective(fresh.values, s), sort_keys=True)
        ]
        custom = section.allow_custom_keys and json.dumps(old_values or {}, sort_keys=True) != json.dumps(fresh.values, sort_keys=True)
        done: list[CliConfigSettingDefinition] = []
        try:
            for setting in changed:
                if setting.apply is not None:
                    setting.apply(effective(fresh.values, setting))
                done.append(setting)
        except Exception:
            for setting in done:
                try:
                    if setting.apply is not None:
                        setting.apply(effective(old_values, setting))
                except Exception:  # noqa: BLE001 - the old value could not be applied back either: nothing more to do
                    pass
            raise
        self._cache[section_id] = fresh
        return bool(changed) or custom

    def _ensure_store(self) -> ICliConfigStore:
        if self._attached is not None:
            return self._attached
        if self._own_store is not None:
            return self._own_store
        if self._fallback is None:
            self._fallback = InMemoryConfigStore()
        return self._fallback

    @property
    def store(self) -> ICliConfigStore:
        """The store the provider's changes are kept in: the one the server
        attached, else its own, else in memory."""
        return self._ensure_store()

    async def _stored(self, section_id: str) -> CliConfigStoredSection:
        cached = self._cache.get(section_id)
        if cached is not None:
            return cached
        stored = await self._ensure_store().read(self.id, section_id)
        self._cache[section_id] = stored
        return stored

    def _section(self, section_id: str) -> Optional[CliConfigSectionDefinition]:
        return next((s for s in self._sections if s.id == section_id), None)

    def value(self, section_id: str, key: str) -> CliConfigValue:
        """A setting's effective value: the stored one, else its default (or
        the live value of a read-only setting).  Secrets included: for the
        host's own code, never for clients.  ``None`` for an unknown key."""
        section = self._section(section_id)
        setting = next((s for s in section.settings if s.key == key), None) if section else None
        cached = self._cache.get(section_id)
        stored = cached.values if cached is not None else None
        if setting is not None:
            if not setting.mutable:
                return setting.value() if setting.value is not None else setting.default
            if stored is not None and key in stored:
                return self._read_secret(stored[key], section_id, key) if setting.type == "secret" else clone_cli_config_value(stored[key])
            return clone_cli_config_value(setting.default)
        if section is not None and section.allow_custom_keys and stored is not None and key in stored:
            return clone_cli_config_value(stored[key])
        return None

    def legacy_value(self, key: str) -> CliConfigValue:
        """What a setting this version no longer has held under its old key and the upgrade step could not convert yet (a failed step leaves it
        stored): a plugin falls back to it for the run.  ``None`` once converted or when there was none."""
        legacy = getattr(self, "_legacy", None) or {}
        return clone_cli_config_value(legacy[key]) if key in legacy else None

    def set_legacy_values(self, values: Mapping[str, CliConfigValue]) -> "CliStoredConfigProvider":
        """Set by the server's upgrade step: the old values still stored (``{}`` once converted)."""
        self._legacy = dict(values)
        return self

    def set_runtime_default(self, section_id: str, key: str, value: CliConfigValue) -> "CliStoredConfigProvider":
        """The default of a setting for this run only (nothing is stored): the old code options a plugin turned into a code connection."""
        section = self._section(section_id)
        index = next((i for i, s in enumerate(section.settings) if s.key == key), None) if section else None
        if section is not None and index is not None:
            # copies, so a definition the plugin shares between servers is not changed
            settings = list(section.settings)
            settings[index] = dataclasses.replace(settings[index], default=value, source="code")
            self._sections[self._sections.index(section)] = dataclasses.replace(section, settings=settings)
        return self

    def origin(self, section_id: str, key: str) -> Optional[str]:
        """Who decided a setting's effective value: ``setting`` (stored), ``code`` (its default comes from the host's
        code or environment), else ``default``; ``None`` for an unknown key."""
        section = self._section(section_id)
        setting = next((s for s in section.settings if s.key == key), None) if section else None
        cached = self._cache.get(section_id)
        stored = key in cached.values if cached is not None else False
        if setting is None:
            return "setting" if section is not None and section.allow_custom_keys and stored else None
        if setting.mutable and stored:
            return "setting"
        return "code" if setting.source in ("code", "environment") else "default"

    def connection_settings(self) -> list[dict[str, Any]]:
        """The ``connection`` settings and the connection each names now (``""``: the default of its kind), for usage scans and ``for_setting``:
        dicts with ``section``, ``key``, ``value``, ``connection`` (a :class:`CliConfigConnectionDeclaration`) and ``requiresRestart``."""
        from .config_choices import CliConfigConnectionDeclaration

        found: list[dict[str, Any]] = []
        for section in self._sections:
            for setting in section.settings:
                if setting.type != "connection":
                    continue
                value = self.value(section.id, setting.key)
                found.append({
                    "section": section.id, "key": setting.key, "value": value if isinstance(value, str) else "",
                    "connection": setting.connection or CliConfigConnectionDeclaration(), "requiresRestart": setting.requires_restart is True,
                })
        return found

    def missing_required(self) -> list[str]:
        """The settings marked ``required`` (or ``validation.required``) whose effective value is empty (``None``,
        blank text or ``[]``), as ``<section>.<key>``: what a plugin needs before it can run (``needs-configuration``)."""
        out: list[str] = []
        for section in self._sections:
            for setting in section.settings:
                if not setting.required and not (setting.validation is not None and setting.validation.required):
                    continue
                if not self._is_visible(section, setting):
                    continue
                value = self.value(section.id, setting.key)
                if value is None or (isinstance(value, str) and not value.strip()) or value == []:
                    out.append(f"{section.id}.{setting.key}")
        return out

    def _is_visible(self, section: CliConfigSectionDefinition, setting: CliConfigSettingDefinition) -> bool:
        """False while the setting's ``visible_when`` condition on another setting of its section does not hold."""
        when = setting.visible_when
        return when is None or cli_config_condition_holds(when, lambda key: self.value(section.id, key))

    async def get_sections(self, context: Optional[CliConfigContext] = None) -> list[CliConfigSection]:
        result: list[CliConfigSection] = []
        source = self._ensure_store().source
        for section in self._sections:
            stored = await self._stored(section.id)
            entries: list[CliConfigEntry] = []
            for setting in section.settings:
                overridden = setting.mutable and setting.key in stored.values
                if not setting.mutable and setting.value is not None:
                    value = setting.value()
                elif overridden:
                    value = stored.values[setting.key]
                else:
                    value = setting.default
                sensitive = setting.sensitive or setting.type == "secret"
                # A secret setting kept in the vault: set when its reference resolves; a shared secret's name is shown, a managed one's is not
                reference = secret_reference_name(value) if setting.type == "secret" and isinstance(value, str) and is_secret_reference(value) else None
                is_set = (self._read_secret(value, section.id, setting.key, True) is not None) if reference is not None else (value is not None and value != "")
                entries.append(CliConfigEntry(
                    key=setting.key,
                    type=setting.type,
                    label=setting.label,
                    description=setting.description,
                    value=None if sensitive else clone_cli_config_value(value),
                    default=None if sensitive else clone_cli_config_value(setting.default),
                    is_set=is_set if sensitive else None,
                    source=source if overridden else (setting.source or "default"),
                    origin="setting" if overridden else "code" if setting.source in ("code", "environment") else "default",
                    mutable=setting.mutable,
                    requires_restart=setting.requires_restart,
                    sensitive=sensitive,
                    validation=CliConfigValidation(**vars(setting.validation)) if setting.validation else None,
                    editor=setting.editor,
                    required=setting.required,
                    secret_ref=reference if reference is not None and not reference.startswith("config:") else None,
                    choices=setting.choices,
                    connection=setting.connection,
                    placeholder=setting.placeholder,
                    unit=setting.unit,
                    group=setting.group,
                    advanced=setting.advanced,
                    visible_when=setting.visible_when,
                    items=setting.items,
                ))
            if section.allow_custom_keys:
                known = {s.key for s in section.settings}
                for key, value in stored.values.items():
                    if key in known:
                        continue
                    entries.append(CliConfigEntry(
                        key=key,
                        type=infer_cli_config_entry_type(value),
                        value=clone_cli_config_value(value),
                        default=None,
                        source=source,
                        origin="setting",
                        mutable=True,
                    ))
            writable = section.allow_custom_keys or any(s.mutable for s in section.settings)
            result.append(CliConfigSection(
                id=section.id,
                title=section.title,
                description=section.description,
                entries=entries,
                version=str(stored.version) if writable else None,
                allow_custom_keys=section.allow_custom_keys,
            ))
        return result

    def validate(
        self, section_id: str, changes: Mapping[str, CliConfigValue], context: Optional[CliConfigContext] = None,
    ) -> CliConfigErrors:
        errors: CliConfigErrors = {}
        section = self._section(section_id)
        if section is None:
            return errors
        for key, value in changes.items():
            setting = next((s for s in section.settings if s.key == key), None)
            if setting is None:
                if not section.allow_custom_keys:
                    errors[key] = "unknown setting"
                elif not CLI_CONFIG_KEY.match(key):
                    errors[key] = "invalid key: use letters, digits, _, - and ."
                continue
            if not setting.mutable:
                errors[key] = "read-only"
                continue
            if is_cli_config_secret_ref(value):
                if setting.type != "secret":
                    errors[key] = "must not be a secret reference"
                elif self._secret_resolver is None:
                    errors[key] = "the secrets vault is not available"
                else:
                    problem = self._secret_resolver.check(value["secretRef"], context)
                    if problem:
                        errors[key] = problem
                continue
            if value is not None and setting.validate is not None:
                error = setting.validate(value)
                if error:
                    errors[key] = error
        return errors

    async def update(
        self,
        section_id: str,
        changes: Mapping[str, CliConfigValue],
        expected_version: Optional[str] = None,
        context: Optional[CliConfigContext] = None,
    ) -> CliConfigUpdateResult:
        section = self._section(section_id)
        if section is None:
            raise ValueError(f"unknown config section: {self.id}.{section_id}")
        return await self._queue.run(section_id, lambda: self._update_now(section_id, section, changes, expected_version))

    async def _update_now(
        self,
        section_id: str,
        section: CliConfigSectionDefinition,
        changes: Mapping[str, CliConfigValue],
        expected_version: Optional[str],
    ) -> CliConfigUpdateResult:
        expected: Optional[int] = None
        if expected_version is not None:
            if not _DIGITS.match(expected_version):
                raise CliConfigConflictError(str((await self._stored(section_id)).version))
            expected = int(expected_version)
        # A secret goes to the vault first and the store keeps its reference; a stale version is found before the vault is touched
        to_store = dict(changes)
        secret_keys = [
            k for k in changes
            if self._secret_resolver is not None and any(s.key == k and s.type == "secret" for s in section.settings)
        ]
        if secret_keys:
            if expected is not None:
                fresh = await self._ensure_store().read(self.id, section_id)
                if fresh.version != expected:
                    raise CliConfigConflictError(str(fresh.version))
            for key in secret_keys:
                value = changes[key]
                if value is not None and not isinstance(value, str) and not is_cli_config_secret_ref(value):
                    continue
                try:
                    to_store[key] = await self._secret_resolver.store(self.id, section_id, key, value)
                except Exception as exc:  # noqa: BLE001
                    if getattr(exc, "code", None) == "invalid":
                        raise CliConfigValidationError({key: str(exc)}) from exc
                    raise
        stored = await self._ensure_store().write(self.id, section_id, to_store, expected)
        self._cache[section_id] = stored
        applied = list(changes.keys())
        requires_restart = False
        for key in applied:
            setting = next((s for s in section.settings if s.key == key), None)
            if setting is None:
                continue
            if setting.requires_restart:
                requires_restart = True
            if setting.apply is not None:
                setting.apply(self.value(section_id, key))
        return CliConfigUpdateResult(applied=applied, requires_restart=requires_restart, version=str(stored.version))


def create_custom_config_provider(
    id: str = "custom",
    title: str = "Custom",
    description: str = "Free settings of the host application, kept in the config store",
    order: int = 1000,
    store: Optional[ICliConfigStore] = None,
) -> CliStoredConfigProvider:
    """The ``custom`` provider: one free key/value section (``custom``) for
    the host's own settings, in its own ``store`` or the server's default
    one.  Values are strings, numbers, booleans, string lists or JSON."""
    return CliStoredConfigProvider(
        id=id,
        title=title,
        description=description,
        order=order,
        store=store,
        sections=[CliConfigSectionDefinition(id="custom", title="Custom settings", allow_custom_keys=True)],
    )


__all__ = [
    "CliReloadableConfigProvider",
    "is_reloadable_config_provider",
    "CliConfigSettingDefinition",
    "CliConfigSectionDefinition",
    "CliStoredConfigProvider",
    "create_custom_config_provider",
]
