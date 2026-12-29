"""The per-plugin upgrade: converts the settings an older version of a plugin kept (a connection string, a dialect, a name) into a connection and a
``connection`` setting, once.  A failure leaves the old settings as they were (the plugin keeps using them for this run, it is not recorded and the next
start tries again).  Code options under the old keys become a code connection with a deprecation warning and are not recorded.  Moves no data: afterwards
the plugin resolves the storage it used before.

Ported from cli-server-node ``src/connections/connection-upgrade.ts`` (rules: spec 2.7).  The ``legacy`` declaration is a mapping with Node's camelCase keys:
``from``, ``type``, ``typeFrom``, ``typeDefault``, ``nameFrom``, ``nameDefault``, ``extra`` and ``emptyMeans``."""

from __future__ import annotations

import os
import re
from typing import Any, Awaitable, Callable, Mapping, Optional, Protocol

from qodalis_cli_server_abstractions import is_secret_reference, redact_secret_values, secret_reference_name
from qodalis_cli_server_abstractions.config import CliConfigConnectionDeclaration, CliConfigSectionDefinition, CliConfigSettingDefinition
from qodalis_cli_server_abstractions.connections import CliConnectionInput, CliConnectionTypeDescriptor

from .cli_connections import CliConnections, connection_name_problem


class CliLegacySources(Protocol):
    """What the step needs of the data explorer's source service: ``create_stored(record)`` (a dict ``name``, ``connection?``, ``description?``,
    ``settings``) and optionally ``delete_stored(name)``, which undoes it when a later write of the step fails."""

    async def create_stored(self, record: dict[str, Any]) -> Any: ...


def legacy_connection_settings(sections: list[CliConfigSectionDefinition]) -> list[tuple[str, CliConfigSettingDefinition, dict[str, Any]]]:
    """The ``connection`` settings of the sections that declare ``legacy``: ``(section id, setting, legacy)``."""
    found: list[tuple[str, CliConfigSettingDefinition, dict[str, Any]]] = []
    for section in sections:
        for setting in section.settings:
            if setting.type == "connection" and setting.connection is not None and setting.connection.legacy:
                found.append((section.id, setting, setting.connection.legacy))
    return found


def _str(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


class _Item:
    def __init__(
        self, section: str, key: str, legacy: dict[str, Any], mode: str, old_keys: list[str], synthetic: bool = False, leftover: Optional[str] = None,
    ) -> None:
        self.section, self.key, self.legacy, self.mode, self.old_keys = section, key, legacy, mode, old_keys
        #: A provider plugin's source names its connection: there is no setting of its own to write an explicit value to.
        self.synthetic = synthetic
        #: The setting holds a name already while old keys are still stored: a run that stopped before it removed them.
        self.leftover = leftover


async def upgrade_plugin_settings(
    *,
    plugin_id: str,
    provider: Any,
    sections: list[CliConfigSectionDefinition],
    connections: Any,
    logger: Any,
    data_dir: str,
    code_options: Optional[Mapping[str, Any]] = None,
    legacy_source: Optional[Mapping[str, Any]] = None,
    sources: Optional[Any] = None,
    secrets: Optional[Any] = None,
    existed: bool = True,
) -> bool:
    """Returns ``False`` when the step failed (the next start tries again).  ``existed``: whether the plugin ran before this version (its data folder existed).  A plugin that did keeps what it used: an empty connection setting becomes an explicit value.  A plugin installed later has
    nothing to keep: an empty setting means the default of its kind, as designed."""
    code = dict(code_options or {})
    synthetic = False
    decls = legacy_connection_settings(sections)
    # A provider plugin has no ``connection`` setting: its source names the connection, and the step writes the name under the key ``connection``
    own = (legacy_source or {}).get("connection")
    if own and not decls and sections:
        setting = CliConfigSettingDefinition(
            key="connection", label="Connection", type="connection",
            connection=CliConfigConnectionDeclaration(types=own.get("types") or None, legacy=own),
        )
        decls.append((sections[0].id, setting, own))
        synthetic = True
    if not decls and not legacy_source:
        return True
    if plugin_id in connections.upgraded():
        provider.set_legacy_values({})
        return True
    # A provider plugin converts its source into the data explorer's service: until that exists the step waits for a later start
    if legacy_source and sources is None:
        return True
    store = getattr(provider, "store", None)
    if store is None:
        return True

    undo: list[Callable[[], Awaitable[Any]]] = []
    try:
        raw: dict[str, dict[str, Any]] = {}
        for section in sections:
            raw[section.id] = dict((await store.read(provider.id, section.id)).values)

        def stored_of(section: str, key: Optional[str]) -> str:
            return _str(raw.get(section, {}).get(key)) if key else ""

        # A data folder says the plugin ran before; so does a value stored under one of its old keys (a folder that was removed, a copy of the settings)
        old_keys_of_all = {k for _s, _set, lg in decls for k in (lg.get("from"), lg.get("typeFrom"), lg.get("nameFrom"), *(lg.get("extra") or {}).keys()) if k}
        if legacy_source:
            old_keys_of_all |= {k for k in (legacy_source.get("nameFrom"), legacy_source.get("descriptionFrom"), *(legacy_source.get("options") or {}).keys()) if k}
        ran = existed or any(k in old_keys_of_all and v not in ("", None) for values in raw.values() for k, v in values.items())

        items: list[_Item] = []
        for section, setting, legacy in decls:
            extras = list((legacy.get("extra") or {}).keys())
            old_keys = [k for k in (legacy.get("from"), legacy.get("typeFrom"), legacy.get("nameFrom"), *extras) if k]
            current = raw.get(section, {}).get(setting.key)

            def any_of(get: Callable[[Optional[str]], str]) -> bool:
                return bool(get(legacy.get("from"))) or (not legacy.get("from") and any(get(k) for k in extras))

            if isinstance(current, str) and current != "":
                mode = "keep"
            elif any_of(lambda k, s=section: stored_of(s, k)):
                mode = "stored"
            elif any_of(lambda k: _str(code.get(k)) if k else ""):
                mode = "code"
            # The setting's own code option (``database="app"``) is its value: it keeps winning over any default, nothing is written over it
            elif not synthetic and _str(code.get(setting.key)) != "":
                mode = "keep"
            # The old plugin filled the value in itself (a SQLite file in its data folder): an existing plugin used it, with or without other settings
            elif legacy.get("fieldDefaults") and ran:
                mode = "stored"
            else:
                mode = "empty"
            leftover = current if mode == "keep" and isinstance(current, str) and current != "" and any(k in raw.get(section, {}) for k in old_keys) else None
            items.append(_Item(section, setting.key, legacy, mode, old_keys, synthetic, leftover))

        # What is still stored under the old keys, for the plugin's own fallback when the step fails
        legacy_values: dict[str, Any] = {}
        for item in items:
            for key in item.old_keys:
                value = raw.get(item.section, {}).get(key)
                if value is not None and value != "":
                    legacy_values[key] = (secrets.resolve_sync(value) if secrets is not None else None) if isinstance(value, str) and is_secret_reference(value) else value
        if legacy_source:
            keys = [legacy_source.get("nameFrom"), legacy_source.get("descriptionFrom"), *(legacy_source.get("options") or {}).keys()]
            for key in keys:
                for section in sections:
                    value = raw.get(section.id, {}).get(key) if key else None
                    if key and value is not None and value != "":
                        legacy_values[key] = value
        provider.set_legacy_values(legacy_values)

        created: dict[str, str] = {}
        drop_secrets: list[str] = []
        used_code = False

        for item in items:
            if item.mode == "keep":
                continue
            if item.mode == "empty":
                # A plugin installed later has nothing to keep: empty means the default of its kind.  A provider plugin has no setting of its own
                if not ran or item.synthetic:
                    continue
                # What the empty value meant before there were connections, as an explicit value: a name (``main``), else none (memory, the plugin's own
                # file, or "needs configuration"); never left empty, so a default connection created later cannot take the plugin
                means = item.legacy.get("emptyMeans")
                value = means if means and means not in ("none", "default") else "none"
                await provider.update(item.section, {item.key: value}, None)
                undo.append(lambda i=item: provider.update(i.section, {i.key: None}, None))
                logger.info("connections: %s: %s was empty, now %s", plugin_id, item.key, value)
                continue
            from_code = item.mode == "code"

            def get(key: Optional[str], item: _Item = item, from_code: bool = from_code) -> str:
                if not key:
                    return ""
                return _str(code.get(key)) if from_code else stored_of(item.section, key)

            type_id = item.legacy.get("type") or get(item.legacy.get("typeFrom")) or _str(code.get(item.legacy.get("typeFrom"))) or item.legacy.get("typeDefault") or ""
            descriptor = next((t for t in connections.types() if t.id == type_id), None)
            if descriptor is None:
                raise ValueError(f'{item.key}: unknown connection type "{type_id}"')

            settings: dict[str, Any] = {}
            field = _value_field(descriptor)
            primary = get(item.legacy.get("from"))
            literal: Optional[str] = None
            if primary:
                resolved = _resolve_old(primary, secrets, item.key)
                if resolved.get("drop"):
                    drop_secrets.append(resolved["drop"])
                literal = resolved.get("value")
                if field == "file" and literal is not None:
                    settings[field] = _absolute_file(literal, data_dir)
                elif resolved.get("ref"):
                    settings[field] = {"secretRef": resolved["ref"]}
                else:
                    settings[field] = literal
            for old_key, target in (item.legacy.get("extra") or {}).items():
                v = get(old_key)
                if v:
                    settings[target] = _absolute_file(v, data_dir) if target == "file" else v
            if not from_code:
                for target, default in (item.legacy.get("fieldDefaults") or {}).items():
                    if settings.get(target) is None and any(f.key == target for f in descriptor.fields):
                        settings[target] = _absolute_file(default, data_dir) if target == "file" else default

            name_from = item.legacy.get("nameFrom")
            name_value = get(name_from) or (_str(code.get(name_from)) if name_from else "") or item.legacy.get("nameDefault") or ""
            if from_code:
                used_code = True
                name = _free_name(connections, name_value, plugin_id)
                connections.register_external(
                    name=name, type=descriptor.id, kind=descriptor.kind, origin="code", settings=settings,
                    description=f"From the {plugin_id} plugin's code options",
                )
                provider.set_runtime_default(item.section, item.key, name)
                first = item.legacy.get("from") or (next(iter((item.legacy.get("extra") or {}).keys()), None))
                logger.warning(
                    "%s", f"the option {first} of {plugin_id} is deprecated: declare a connection instead (builder.add_connection), it is used as the connection {name} for now",
                )
                continue

            name = _reuse(connections, descriptor, settings, literal)
            if name is None:
                name = await _create_connection(connections, descriptor, settings, name_value, plugin_id, undo)
            created[item.key] = name
            await provider.update(item.section, {item.key: name}, None)
            undo.append(lambda i=item: provider.update(i.section, {i.key: None}, None))
            logger.info("connections: %s: %s now uses the %s connection %s", plugin_id, item.key, descriptor.id, name)

        # The stored source of a data explorer provider
        if legacy_source and sources is not None:
            decl = legacy_source
            options = decl.get("options") or {}
            section_of = next(
                (s for s in sections if raw.get(s.id) and (decl["nameFrom"] in raw[s.id] or any(k in raw[s.id] for k in options))), sections[0] if sections else None,
            )

            def val(key: Optional[str]) -> Any:
                return raw.get(section_of.id, {}).get(key) if key and section_of is not None else None

            source_values: dict[str, Any] = {}
            for old_key, field_name in options.items():
                v = val(old_key)
                if v is not None and v != "":
                    source_values[field_name] = v
            wanted = _str(val(decl.get("nameFrom")))
            if created or source_values or wanted:
                connection = next(iter(created.values()), None)
                # The source keeps the name it had (saved queries and permissions refer to it), whatever its connection is called
                name = wanted or decl.get("nameDefault") or plugin_id
                description = _str(val(decl.get("descriptionFrom")))
                record: dict[str, Any] = {"name": name}
                if connection:
                    record["connection"] = connection
                if description:
                    record["description"] = description
                record["settings"] = source_values
                await sources.create_stored(record)
                delete_stored = getattr(sources, "delete_stored", None)

                async def undo_source(name: str = name) -> Any:
                    if callable(delete_stored):
                        result = delete_stored(name)
                        if hasattr(result, "__await__"):
                            await result

                undo.append(undo_source)
                logger.info("connections: %s: source %s created", plugin_id, name)

        # Last: the old keys go (restored when the next write fails)
        removable: dict[str, list[str]] = {}
        for item in items:
            if item.mode == "keep" and not item.leftover:
                continue
            defined = {s.key for s in next((x for x in sections if x.id == item.section), CliConfigSectionDefinition(id="")).settings}
            keys = removable.setdefault(item.section, [])
            for key in item.old_keys:
                if key in raw[item.section] and key not in defined and key not in keys:
                    keys.append(key)
        if legacy_source:
            decl = legacy_source
            for section in sections:
                keys = removable.setdefault(section.id, [])
                defined = {s.key for s in section.settings}
                for key in [decl.get("nameFrom"), decl.get("descriptionFrom"), *(decl.get("options") or {}).keys()]:
                    if key and key in raw[section.id] and key not in defined and key not in keys:
                        keys.append(key)
        for section_id, keys in removable.items():
            if not keys:
                continue
            before = {key: raw[section_id][key] for key in keys}
            await provider.update(section_id, {k: None for k in keys}, None)
            undo.append(lambda s=section_id, b=before: provider.update(s, b, None))
        provider.set_legacy_values({})
        if not used_code:
            await connections.mark_upgraded(plugin_id)

        for name in drop_secrets:
            try:
                await secrets.delete(name)
            except Exception as exc:  # noqa: BLE001
                logger.warning("%s", f"connections: {plugin_id}: the old secret {name} was not removed: {redact_secret_values(str(exc))}")
        return True
    except Exception as exc:  # noqa: BLE001
        for step in reversed(undo):
            try:
                await step()
            except Exception:  # noqa: BLE001 - the old settings are what counts; a record left behind is found by the next start
                pass
        logger.warning("%s", f"connections: the settings of {plugin_id} were not upgraded, the old ones stay in use: {redact_secret_values(str(exc))}")
        return False


def _value_field(descriptor: CliConnectionTypeDescriptor) -> str:
    """The field of a type that takes the old value (a connection string, a file, a node)."""
    if descriptor.id == "sqlite":
        return "file"
    for key in ("connectionString", "file", "node"):
        if any(f.key == key for f in descriptor.fields):
            return key
    raise ValueError(f"the type {descriptor.id} has no field for the old value")


def _absolute_file(file: str, data_dir: str) -> str:
    return file if os.path.isabs(file) or file == ":memory:" else os.path.join(data_dir, file)


def _resolve_old(value: str, secrets: Optional[Any], key: str) -> dict[str, Any]:
    """What an old stored value stands for: itself, or the value of the secret it referenced (a shared secret stays a reference)."""
    if not is_secret_reference(value):
        return {"value": value}
    name = secret_reference_name(value)
    info = secrets.describe_sync(name) if secrets is not None else None
    if secrets is None or info is None:
        raise ValueError(f"{key}: the secret {name} does not exist")
    resolved = secrets.resolve_sync(value)
    if info.managed:
        if resolved is None:
            raise ValueError(f"{key}: the secret {name} cannot be read with this server's keys")
        return {"value": resolved, "drop": name}
    out: dict[str, Any] = {"ref": name}
    if resolved is not None:
        out["value"] = resolved
    return out


def _reuse(connections: Any, descriptor: CliConnectionTypeDescriptor, settings: dict[str, Any], literal: Optional[str]) -> Optional[str]:
    """A stored connection of the type that already holds this value (and the same extra fields): shared instead of a second copy."""
    field = _value_field(descriptor)
    # A URL that holds credentials is stored without them: compare what would be stored
    settings = descriptor.normalize(dict(settings)) if descriptor.normalize else settings
    wanted = settings.get(field)
    if wanted is None:
        return None
    wanted_value = literal if isinstance(wanted, dict) and "secretRef" in wanted else wanted
    if wanted_value is None:
        return None
    for rec in connections.list(type=descriptor.id)["items"]:
        if rec.origin != "stored":
            continue
        resolved = connections.resolve(rec.name)
        if resolved is None or resolved.settings.get(field) != wanted_value:
            continue
        others = [(k, v) for k, v in settings.items() if k != field]
        if all(resolved.settings.get(k) == v if not isinstance(v, dict) else True for k, v in others):
            return rec.name
    return None


def _free_name(connections: Any, wanted: str, plugin_id: str) -> str:
    """The name for a new connection: the old name when it is one, else the plugin id; ``-2``, ``-3`` when it is taken."""
    base = wanted if wanted and not connection_name_problem(wanted) else plugin_id
    if connection_name_problem(base):
        base = re.sub(r"^[^A-Za-z0-9]+", "", re.sub(r"[^A-Za-z0-9_.-]", "-", base))[:60] or "connection"
    name = base
    n = 2
    while connections.get(name):
        name = f"{base}-{n}"
        n += 1
    return name


async def _create_connection(
    connections: Any, descriptor: CliConnectionTypeDescriptor, settings: dict[str, Any], name_value: str, plugin_id: str,
    undo: list[Callable[[], Awaitable[Any]]],
) -> str:
    name = _free_name(connections, name_value, plugin_id)
    await connections.create(CliConnectionInput(name=name, type=descriptor.id, settings=settings), promote=False)
    undo.append(lambda: connections.delete(name, force=True))
    return name
