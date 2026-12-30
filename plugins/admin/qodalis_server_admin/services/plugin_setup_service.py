"""The setup wizard of a server plugin installed from the Plugin store: the plan derived from its package's manifest
(``plugin_setup_plan``), the answers (written to the plugin's settings once it has loaded, kept in ``setup-answers.json``
and applied when it loads before that), grants to groups, and where the wizard stands.  The same shapes and rules as the
Node server (spec ``2026-12-30-plugin-setup-wizard-design.md``)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional

from qodalis_server_abstractions.config import (
    QdConfigCaller,
    QdConfigContext,
    QdConfigEntry,
    QdConfigError,
    QdConfigVisibleWhen,
    has_qd_permission,
    is_qd_config_secret_ref,
    qd_config_condition_holds,
    validate_qd_config_value,
)
from qodalis_server_abstractions.plugin_setup import (
    declared_manifest_entries,
    is_secret_entry,
    parse_plugin_setup_manifest,
    plugin_setup_plan,
    qd_plugin_setup_secret_name,
)
from qodalis_server_abstractions.secrets import QdSecretSetOptions

from .console_marketplace import ConsoleMarketplaceActor, ConsoleMarketplaceError

#: The permission that lets a caller change a group (the permissions step is only offered with it).
GROUPS_UPDATE = "groups:update"
#: The group whose permissions never change.
ADMIN_GROUP = "admin"

SYSTEM_CONTEXT = QdConfigContext(caller=QdConfigCaller(user_name="plugin setup"), via="api", permission_check=lambda _permission: True)


@dataclass
class PluginSetupCaller(ConsoleMarketplaceActor):
    """Who asks: the actor, their permissions and language (``Accept-Language``)."""

    permissions: list[str] = field(default_factory=list)
    language: Optional[str] = None


@dataclass
class PluginSetupDeps:
    marketplace: Any
    #: The server's config service (``builder.config``).
    config: Callable[[], Any]
    #: The unscoped vault: ``set``, ``delete``, ``describe``.
    secrets: Callable[[], Any]
    #: The connections service: ``get(name)`` and ``resolve_declared(declaration, value)``.
    connections: Callable[[], Any]
    #: The users plugin (``plugin_services.get("users")``): ``group_store``, ``users_service`` and ``caller_context``; ``None`` without one.
    users: Callable[[], Any]


def _empty_value(v: Any) -> bool:
    return v is None or (isinstance(v, str) and not v.strip()) or (isinstance(v, list) and len(v) == 0)


def _pick_intro(setup: Any, language: Optional[str]) -> Optional[str]:
    """The intro for a language: ``intros['ro-RO']``, then ``intros['ro']``, then ``intro``."""
    if setup is None:
        return None
    intros = setup.intros or {}
    for part in (language or "").split(","):
        tag = part.split(";")[0].strip().lower()
        if not tag:
            continue
        exact = next((v for k, v in intros.items() if k.lower() == tag), None)
        if exact is not None:
            return exact
        base = next((v for k, v in intros.items() if k.lower() == tag.split("-")[0]), None)
        if base is not None:
            return base
    return setup.intro


class PluginSetupService:
    def __init__(self, deps: PluginSetupDeps) -> None:
        self.deps = deps

    @property
    def plugins(self) -> Any:
        return self.deps.marketplace

    # ------------------------------------------------------------------ reading

    async def view(self, name: str, caller: PluginSetupCaller) -> dict[str, Any]:
        """The plan and the current state (``GET /installed/{name}/setup``)."""
        record, manifest = self._target(name)
        return await self._build(record, manifest, caller)

    def _target(self, name: str) -> tuple[dict[str, Any], dict[str, Any]]:
        record = self.plugins.installed_record(name)
        if record is None:
            raise ConsoleMarketplaceError(404, f"not installed: {name}")
        manifest = self.plugins.package_manifest(record)
        if not record.get("setup") or manifest is None or not plugin_setup_plan(manifest).has_setup:
            raise ConsoleMarketplaceError(404, f"{name} has no setup", details={"code": "no-setup"})
        return record, manifest

    @staticmethod
    def _groups_read_only(users: Any) -> bool:
        return users is not None and bool(getattr(getattr(users.auth_service, "options", None), "read_only_groups", False))

    @staticmethod
    def _manifest_entries(manifest: Mapping[str, Any]) -> list[dict[str, Any]]:
        seen: set[str] = set()
        out = []
        for e in declared_manifest_entries(manifest):
            if e["key"] not in seen:
                seen.add(e["key"])
                out.append(e)
        return out

    def _loaded_provider(self, record: Mapping[str, Any]) -> Optional[str]:
        """The loaded plugin's settings provider id, when this process runs it and it registered one."""
        state = self.plugins.loaded_state(record["name"])
        return state.settings if state is not None and state.version == record["version"] else None

    def _is_early_unloaded(self, record: Mapping[str, Any], manifest: Mapping[str, Any]) -> bool:
        if self.plugins.loaded_state(record["name"]) is not None:
            return False
        order = manifest.get("order")
        order = order if isinstance(order, (int, float)) and not isinstance(order, bool) and order == order else 50
        is_early = getattr(self.plugins.server_plugins, "is_early_order", None)
        return bool(is_early(order)) if callable(is_early) else False

    async def _build(self, record: Mapping[str, Any], manifest: Mapping[str, Any], caller: PluginSetupCaller) -> dict[str, Any]:
        setup = parse_plugin_setup_manifest(manifest.get("setup"))
        users = self.deps.users()
        # Groups the host manages cannot be changed here: no permissions step (a PUT with grants answers 501)
        can_groups = has_qd_permission(caller.permissions, GROUPS_UPDATE) and not self._groups_read_only(users)
        plan = plugin_setup_plan(manifest, users_plugin=users is not None, can_update_groups=can_groups, held=caller.permissions)
        provider = self._loaded_provider(record)
        answers = getattr(self.plugins.server_plugins, "setup_answers", None)
        kept = answers.get(record["name"]) if answers is not None else {}
        wanted = [k for s in plan.steps if s.id != "permissions" for k in s.keys]
        declared = [e for e in self._manifest_entries(manifest) if e["key"] in wanted]
        if provider:
            entries = await self._loaded_entries(provider, set(wanted), declared)
        else:
            entries = [self._kept_entry(e, kept.get(e["key"])) for e in declared]
        order = {k: i for i, k in enumerate(wanted)}
        entries.sort(key=lambda e: order.get(e["key"], 0))
        intro = _pick_intro(setup, caller.language)
        view: dict[str, Any] = {
            "name": record["name"],
            "title": record.get("title") or record["name"],
            "state": record["setup"]["state"],
            **({"intro": intro} if intro else {}),
            **({"docs": setup.docs} if setup is not None and setup.docs else {}),
            "steps": [s.to_dict() for s in plan.steps],
            "entries": entries,
            "missing": self._missing(entries),
            "applied": bool(provider),
            "preload": not self._is_early_unloaded(record, manifest),
            "restartRequired": self.plugins.restart_pending_for(record["name"]) or self.plugins.view(record)["status"] == "needs-configuration",
        }
        if any(s.id == "permissions" for s in plan.steps) and users is not None:
            groups = [g for g in await users.group_store.get_groups() if g.name.lower() != ADMIN_GROUP]
            names = {g.name for g in groups}
            allowed = set(next(s for s in plan.steps if s.id == "permissions").keys)
            view["permissions"] = [
                {
                    "name": p.name,
                    **({"description": p.description} if p.description else {}),
                    "groups": [g.name for g in groups if has_qd_permission(g.permissions, p.name)],
                    "suggested": [g for g in p.groups if g in names],
                }
                for p in (setup.permissions if setup is not None and setup.permissions else [])
                if p.name in allowed
            ]
            view["groups"] = [{"name": g.name, **({"description": g.description} if g.description else {})} for g in groups]
        return view

    async def _loaded_entries(self, provider: str, wanted: set[str], declared: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """A loaded plugin's entries: its provider's views of the wanted keys (one entry per key; a key two sections declare is the first)."""
        config = self.deps.config()
        out: dict[str, dict[str, Any]] = {}
        if config is not None:
            try:
                view = await config.get(provider, SYSTEM_CONTEXT)
            except Exception:  # noqa: BLE001
                view = None
            for section in (view or {}).get("sections", []):
                for entry in section["entries"]:
                    if entry["key"] in wanted and entry["key"] not in out:
                        out[entry["key"]] = entry
        # A key the provider does not declare (the manifest says more than the entry asks for) stays as the manifest says
        for e in declared:
            if e["key"] not in out:
                out[e["key"]] = self._kept_entry(e, None)
        return list(out.values())

    def _kept_entry(self, e: Mapping[str, Any], answer: Optional[Mapping[str, Any]]) -> dict[str, Any]:
        """An entry of a plugin that has not loaded: the manifest's declaration with the kept answer over its default."""
        sensitive = is_secret_entry(e)
        typed = answer["value"] if answer is not None and "value" in answer else None
        value = None if sensitive else (typed if typed is not None else e.get("default"))
        resolved = self._resolve_connection(e, value if isinstance(value, str) else "") if e.get("type") == "connection" else None
        out: dict[str, Any] = {
            "key": e["key"],
            "label": e.get("label") or e["key"],
            "description": e.get("description") or "",
            "type": e.get("type"),
            "value": value,
            "default": None if sensitive else e.get("default"),
            "source": "default",
            "origin": "setting" if answer else "default",
            "mutable": True,
            "requiresRestart": e.get("requiresRestart") is True,
            "sensitive": sensitive,
        }
        if sensitive:
            out["isSet"] = bool(answer)
        if e.get("validation"):
            out["validation"] = e["validation"]
        if e.get("required"):
            out["required"] = True
        if e.get("editor"):
            out["editor"] = e["editor"]
        if sensitive and answer is not None and "secretRef" in answer:
            out["secretRef"] = answer["secretRef"]
        for name in ("choices", "connection"):
            if e.get(name):
                out[name] = e[name]
        if e.get("type") == "connection":
            out["resolved"] = resolved
        for name in ("placeholder", "unit", "group"):
            if e.get(name) is not None:
                out[name] = e[name]
        if e.get("advanced"):
            out["advanced"] = True
        for name in ("visibleWhen", "items"):
            if e.get(name):
                out[name] = e[name]
        return out

    def _resolve_connection(self, e: Mapping[str, Any], value: str) -> Optional[dict[str, Any]]:
        connections = self.deps.connections()
        declaration = e.get("connection")
        if connections is None or not isinstance(declaration, dict):
            return None
        try:
            from qodalis_server_abstractions.config import QdConfigConnectionDeclaration

            resolved = connections.resolve_declared(QdConfigConnectionDeclaration.of(declaration), value)
            if resolved is None:
                return None
            record = connections.get(resolved.name)
            return {"name": resolved.name, "type": resolved.type, "isDefault": record is not None and record.is_default is True}
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _missing(entries: list[dict[str, Any]]) -> list[str]:
        """The required entries with no value yet (those hidden by ``visibleWhen`` are not required)."""
        values = {e["key"]: e.get("value") for e in entries}
        out = []
        for e in entries:
            if e.get("required") is not True:
                continue
            when = e.get("visibleWhen")
            if when and not qd_config_condition_holds(QdConfigVisibleWhen.of(when), lambda key: values.get(key)):
                continue
            if e.get("sensitive"):
                if e.get("isSet") is not True:
                    out.append(e["key"])
            elif _empty_value(e.get("value")):
                out.append(e["key"])
        return out

    # ------------------------------------------------------------------ writing

    async def save(self, name: str, body: Any, caller: PluginSetupCaller) -> dict[str, Any]:
        """Saves answers and grants; with ``finish``, marks the wizard done when nothing is missing (``PUT /installed/{name}/setup``)."""

        async def run() -> dict[str, Any]:
            record, manifest = self._target(name)
            values, grants, finish = self._parse(body)
            entries = self._manifest_entries(manifest)
            changed = await self._save_values(record, manifest, entries, values)
            granted = await self._save_grants(manifest, grants, caller)
            view = await self._build(record, manifest, caller)
            if finish:
                if view["missing"]:
                    await self._audit(caller, record, changed, granted, False)
                    raise ConsoleMarketplaceError(
                        400, "setup-incomplete", details={"code": "setup-incomplete", "missing": view["missing"]},
                    )
                if record["setup"]["state"] != "done":
                    self._set_state(record, "done", caller)
                view = {**view, "state": "done"}
            await self._audit(caller, record, changed, granted, finish)
            return view

        return await self.plugins.run_exclusive(run)

    async def skip(self, name: str, caller: PluginSetupCaller) -> dict[str, Any]:
        """Marks the wizard skipped (``POST /installed/{name}/setup/skip``); a finished one stays done."""

        async def run() -> dict[str, Any]:
            record, manifest = self._target(name)
            if record["setup"]["state"] == "pending":
                self._set_state(record, "skipped", caller)
                await self.plugins.audit_setup(caller, record, {"skipped": True, "keys": []}, f"{record['name']}: setup skipped")
            return await self._build(self.plugins.installed_record(name) or record, manifest, caller)

        return await self.plugins.run_exclusive(run)

    @staticmethod
    def _parse(body: Any) -> tuple[dict[str, Any], dict[str, list[str]], bool]:
        b = {} if body is None else body
        if not isinstance(b, dict):
            raise ConsoleMarketplaceError(400, "the body must be an object")
        values = b.get("values", {})
        if values is None:
            values = {}
        if not isinstance(values, dict):
            raise ConsoleMarketplaceError(400, "values must be an object")
        grants_in = b.get("grants", {})
        if grants_in is None:
            grants_in = {}
        if not isinstance(grants_in, dict):
            raise ConsoleMarketplaceError(400, "grants must be an object")
        grants: dict[str, list[str]] = {}
        for permission, groups in grants_in.items():
            if not isinstance(groups, list) or not all(isinstance(g, str) for g in groups):
                raise ConsoleMarketplaceError(400, f"grants.{permission} must be a list of group names")
            grants[permission] = list(dict.fromkeys(groups))
        finish = b.get("finish")
        if finish is not None and not isinstance(finish, bool):
            raise ConsoleMarketplaceError(400, "finish must be true or false")
        return values, grants, finish is True

    async def _save_values(
        self, record: Mapping[str, Any], manifest: Mapping[str, Any], entries: list[dict[str, Any]], values: dict[str, Any],
    ) -> list[str]:
        """Validates then writes the answers (to the loaded plugin's settings, or kept until it loads); the keys that changed."""
        keys = list(values)
        if not keys:
            return []
        provider = self._loaded_provider(record)
        offered = {k for s in plugin_setup_plan(manifest).steps if s.id != "permissions" for k in s.keys}
        if not provider and self._is_early_unloaded(record, manifest):
            raise ConsoleMarketplaceError(
                409, f"{record['name']} has to load once before it can be set up: restart the server", details={"code": "needs-load"},
            )
        errors: dict[str, str] = {}
        for key in keys:
            entry = next((e for e in entries if e["key"] == key), None)
            if entry is None or key not in offered:
                errors[key] = "unknown setting"
            else:
                problem = await self._check(entry, values[key])
                if problem:
                    errors[key] = problem
        if errors:
            raise ConsoleMarketplaceError(400, "validation failed", errors)
        if provider:
            await self._write_loaded(provider, values)
        else:
            await self._keep(record, entries, values)
        return keys

    async def _check(self, entry: Mapping[str, Any], value: Any) -> Optional[str]:
        """The manifest entry's rules on a value: the message, or ``None``.  ``None`` clears."""
        if value is None:
            return None
        if is_qd_config_secret_ref(value):
            if entry.get("type") != "secret":
                return "must not be a secret reference"
            vault = self.deps.secrets()
            if vault is None:
                return "the secrets vault is not available"
            try:
                found = await vault.describe(value["secretRef"])
            except Exception:  # noqa: BLE001
                found = None
            return None if found else "that secret does not exist or you may not use it"
        if is_secret_entry(entry):
            return None if isinstance(value, str) else "must be a text"
        try:
            error = validate_qd_config_value(QdConfigEntry.of(entry), value)
        except (KeyError, TypeError):
            return "the setting is not declared properly"
        if error:
            return error
        if entry.get("type") == "connection" and isinstance(value, str) and value not in ("", "none"):
            connections = self.deps.connections()
            found = connections.get(value) if connections is not None else None
            if found is None:
                return f"there is no connection {value}"
            declaration = entry.get("connection") or {}
            if declaration.get("kind") and found.kind != declaration["kind"]:
                return f"{value} is a {found.kind} connection, this setting needs a {declaration['kind']} one"
            types = declaration.get("types") or []
            if types and found.type not in types:
                return f"{value} is a {found.type} connection, this setting needs {' or '.join(types)}"
        return None

    async def _write_loaded(self, provider: str, values: dict[str, Any]) -> None:
        """The loaded plugin: through the config service, to the section that declares each key (validation, secrets and audit hold)."""
        config = self.deps.config()
        if config is None:
            raise ConsoleMarketplaceError(503, "the settings are not available")
        view = await config.get(provider, SYSTEM_CONTEXT)
        by_section: dict[str, dict[str, Any]] = {}
        errors: dict[str, str] = {}
        for key, value in values.items():
            sections = [s for s in view["sections"] if any(e["key"] == key for e in s["entries"])]
            if len(sections) != 1:
                errors[key] = "the plugin does not declare this setting" if not sections else "declared in more than one section"
                continue
            by_section.setdefault(sections[0]["id"], {})[key] = value
        if errors:
            raise ConsoleMarketplaceError(400, "validation failed", errors)
        for section_id, changes in by_section.items():
            try:
                await config.update(provider, section_id, {"changes": changes}, SYSTEM_CONTEXT)
            except QdConfigError as exc:
                raise ConsoleMarketplaceError(exc.status, exc.message, exc.errors) from exc

    async def _keep(self, record: Mapping[str, Any], entries: list[dict[str, Any]], values: dict[str, Any]) -> None:
        """Before the plugin has loaded: kept in ``setup-answers.json``; a typed secret goes to the vault at once, the file holds only its name."""
        answers = getattr(self.plugins.server_plugins, "setup_answers", None)
        if answers is None:
            raise ConsoleMarketplaceError(503, "the setup answers cannot be kept on this server")
        vault = self.deps.secrets()
        plugin = record["name"]
        nxt: dict[str, Optional[dict[str, Any]]] = {}
        written: list[str] = []
        stale: list[str] = []
        before = answers.get(plugin)
        try:
            for key, value in values.items():
                entry = next(e for e in entries if e["key"] == key)
                old = before.get(key)
                if old and "secret" in old:
                    stale.append(old["secret"])
                if value is None:
                    nxt[key] = None
                elif is_qd_config_secret_ref(value):
                    nxt[key] = {"secretRef": value["secretRef"]}
                elif is_secret_entry(entry):
                    if vault is None:
                        raise ConsoleMarketplaceError(409, "the secrets vault is not available", details={"code": "vault-read-only"})
                    name = qd_plugin_setup_secret_name(plugin, key)
                    await vault.set(name, value, QdSecretSetOptions(owner=plugin, by="plugin setup"))
                    written.append(name)
                    nxt[key] = {"secret": name}
                else:
                    nxt[key] = {"value": value}
            await answers.put(plugin, nxt)
        except Exception as exc:  # noqa: BLE001
            # Nothing of this step is kept
            for name in written:
                try:
                    await vault.delete(name)
                except Exception:  # noqa: BLE001
                    pass
            if isinstance(exc, ConsoleMarketplaceError):
                raise
            if getattr(exc, "code", None) == "no_key":
                raise ConsoleMarketplaceError(409, str(exc), details={"code": "vault-read-only"}) from exc
            raise
        # A replaced typed secret that is no longer used
        used = {a["secret"] for a in nxt.values() if a and "secret" in a}
        for name in stale:
            if name not in used and vault is not None:
                try:
                    await vault.delete(name)
                except Exception:  # noqa: BLE001
                    pass

    async def _save_grants(self, manifest: Mapping[str, Any], grants: dict[str, list[str]], caller: PluginSetupCaller) -> list[str]:
        """Grants: only the permissions the manifest names, to groups other than ``admin``, through the users plugin's group service as the caller."""
        names = [p for p, groups in grants.items() if groups]
        if not names:
            return []
        users = self.deps.users()
        if users is None:
            raise ConsoleMarketplaceError(400, "this server has no users plugin: there are no groups to grant to")
        if self._groups_read_only(users):
            raise ConsoleMarketplaceError(501, "Groups are managed by the host application")
        if not has_qd_permission(caller.permissions, GROUPS_UPDATE):
            raise ConsoleMarketplaceError(403, f"forbidden: missing permission {GROUPS_UPDATE}")
        setup = parse_plugin_setup_manifest(manifest.get("setup"))
        declared = setup.permissions if setup is not None and setup.permissions else []
        errors: dict[str, str] = {}
        for permission in names:
            if not any(p.name == permission for p in declared):
                errors[permission] = "this plugin does not ask for this permission"
            elif not has_qd_permission(caller.permissions, permission):
                errors[permission] = "you do not hold this permission"
            elif any(g.lower() == ADMIN_GROUP for g in grants[permission]):
                errors[permission] = "the admin group cannot be changed"
        if errors:
            raise ConsoleMarketplaceError(400, "validation failed", errors)
        # Group by group: the service replaces a group's list, so read it and add (never remove)
        by_group: dict[str, list[str]] = {}
        for permission in names:
            for group in grants[permission]:
                by_group.setdefault(group, []).append(permission)
        ctx = users.caller_context(caller.user_id, caller.user_name, caller.permissions)
        done: list[str] = []
        for group_name, add in by_group.items():
            group = await users.group_store.get_group(group_name)
            if group is None:
                raise ConsoleMarketplaceError(404, f"group not found: {group_name}")
            merged = list(dict.fromkeys([*(group.permissions or []), *add]))
            if len(merged) == len(group.permissions or []):
                continue
            try:
                await users.users_service.update_group(ctx, group, permissions=merged)
            except Exception as exc:  # noqa: BLE001
                status = getattr(exc, "status_code", None) or getattr(exc, "status", None)
                if isinstance(status, int):
                    raise ConsoleMarketplaceError(status, str(getattr(exc, "detail", None) or exc)) from exc
                raise
            done.extend(f"{p}->{group_name}" for p in add)
        return done

    def _set_state(self, record: Mapping[str, Any], state: str, caller: PluginSetupCaller) -> None:
        from datetime import datetime, timezone

        at = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        plugins = self.plugins.server_plugins
        plugins.save([
            {**r, "setup": {"state": state, "at": at, "by": caller.user_name}} if r["name"] == record["name"] else r
            for r in plugins.records()
        ])

    async def _audit(self, caller: PluginSetupCaller, record: Mapping[str, Any], keys: list[str], grants: list[str], finish: bool) -> None:
        extra = f", {len(grants)} grant(s)" if grants else ""
        await self.plugins.audit_setup(
            caller, record, {"keys": keys, **({"grants": grants} if grants else {}), **({"finish": True} if finish else {})},
            f"{record['name']}: {len(keys)} setting(s){extra}{', finished' if finish else ''}",
        )
