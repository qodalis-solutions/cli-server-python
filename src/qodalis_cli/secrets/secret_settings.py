"""Secret settings in the vault: stored providers keep each ``secret`` setting as a reference (``secret://config:<provider>:<section>:<key>`` for a value
written to the setting, ``secret://<name>`` for a shared secret), the usage list, the plain-text scan and the migration."""

from __future__ import annotations

from typing import Any, Optional

from qodalis_cli_server_abstractions import (
    CliSecretError,
    is_secret_reference,
    secret_reference,
    secret_reference_name,
)
from qodalis_cli_server_abstractions.config import (
    CliConfigContext,
    CliConfigSecretContext,
    CliConfigSecretResolver,
    CliConfigValidationError,
    cli_config_context,
    is_cli_config_writer,
)

from .cli_secrets import CliSecrets
from .secret_access import SecretPerson
from .secret_references import reference_problem


def _is_stored_secret_provider(provider: Any) -> bool:
    return callable(getattr(provider, "stored_secrets", None))


def _person_of_context(context: Optional[CliConfigContext]) -> Optional[SecretPerson]:
    """Who the rules of the vault judge for a setting saved by someone: the caller of the config request (``None`` for code of the server)."""
    if context is None:
        return None
    caller = context.caller
    return SecretPerson(
        admin=context.has_permission("secrets:admin"), user_id=getattr(caller, "user_id", None), user_name=getattr(caller, "user_name", None),
        groups=list(getattr(caller, "groups", ()) or ()) or None, token_id=getattr(caller, "token_id", None),
    )


def managed_setting_secret_name(provider: str, section: str, key: str) -> str:
    """The managed secret that holds the value of a secret setting: ``config:<provider>:<section>:<key>``."""
    return f"config:{provider}:{section}:{key}"


class _ConfigSecretResolver:
    def __init__(self, secrets: CliSecrets) -> None:
        self._secrets = secrets


    def resolve(self, stored: str, setting: Optional[CliConfigSecretContext] = None) -> Optional[str]:
        # A setting's read of a secret is counted as the consumer ``setting:<provider>/<section>/<key>`` (a caller that does not say which setting: ``setting``)
        if setting is not None and setting.probe:
            return self._secrets.resolve_sync(stored)
        consumer = f"setting:{setting.provider}/{setting.section}/{setting.key}" if setting is not None else "setting"
        return self._secrets.use(consumer).resolve_sync(stored)

    def check(self, reference: str, context: Optional[CliConfigContext] = None) -> Optional[str]:
        # A setting may point at one field of a typed secret: ``prod/db#password``
        name = reference[:reference.index("#")] if "#" in reference else reference
        person = _person_of_context(context)
        return reference_problem(self._secrets, name, person, self._precise_problem)

    def _precise_problem(self, name: str) -> Optional[str]:
        info = self._secrets.describe_sync(name)
        if info is None:
            return f"there is no secret {name}"
        if info.managed:
            return f"{name} is managed by the server and cannot be used by another setting"
        if info.owner is not None:
            return f"{name} belongs to the plugin {info.owner}"
        if not info.readable:
            return f"{name} cannot be read with this server's keys (it needs {info.kid})"
        return None

    async def store(self, provider: str, section: str, key: str, value: Any) -> Optional[str]:
        secrets = self._secrets
        managed = managed_setting_secret_name(provider, section, key)

        async def drop_managed() -> None:
            if secrets.describe_sync(managed) is not None:
                await secrets.delete(managed)

        if value is None or value == "":
            await drop_managed()
            return value
        if not isinstance(value, str):
            await drop_managed()
            return secret_reference(value["secretRef"])
        if not secrets.status().writable:
            return value
        try:
            from qodalis_cli_server_abstractions import CliSecretSetOptions

            await secrets.set(managed, value, CliSecretSetOptions(owner=None, managed=True, description=f"Setting {provider}.{section}.{key}"))
        except CliSecretError as err:
            if err.code == "invalid":
                raise CliConfigValidationError({key: str(err)}) from err
            raise
        return secret_reference(managed)


def create_config_secret_resolver(secrets: CliSecrets) -> CliConfigSecretResolver:
    """Keeps secret settings in the vault: a literal becomes the managed secret of its setting (owner none, managed), the config store keeps the
    reference; ``{"secretRef": name}`` points at a shared secret.  Settings resolve through the unscoped service.  Where the vault cannot take a
    value (a shared settings store without a master key) the literal is stored as it always was."""
    return _ConfigSecretResolver(secrets)


def _stored(registry: Any) -> list[dict[str, Any]]:
    """What the config store holds for each secret setting of every stored provider."""
    found: list[dict[str, Any]] = []
    for provider in registry.providers:
        if not _is_stored_secret_provider(provider):
            continue
        for entry in provider.stored_secrets():
            found.append({"provider": provider, **entry})
    return found


def settings_using(registry: Any, name: str) -> list[dict[str, Any]]:
    """The settings whose store holds a reference to the secret."""
    return [
        {"kind": "setting", "provider": s["provider"].id, "section": s["section"], "key": s["key"]}
        for s in _stored(registry) if is_secret_reference(s["stored"]) and secret_reference_name(s["stored"]) == name
    ]


def settings_rename_rewriter(registry: Any) -> Any:
    """Points the settings that refer to a renamed shared secret (``name`` or ``name#field``) at its new name; ``undo`` puts the old references back."""

    async def rewrite(renames: Any) -> dict[str, Any]:
        try:
            await registry.ready()
        except Exception:  # noqa: BLE001
            pass
        done: list[dict[str, Any]] = []

        async def write(provider: Any, section: str, key: str, reference: str) -> None:
            if not is_cli_config_writer(provider):
                raise RuntimeError(f"{provider.id} cannot be changed")
            await provider.update(section, {key: {"secretRef": reference}}, None, cli_config_context(None, "api"))

        async def undo() -> None:
            for d in reversed(done):
                try:
                    await write(d["provider"], d["section"], d["key"], secret_reference_name(d["before"]))
                except Exception:  # noqa: BLE001
                    pass

        try:
            for s in _stored(registry):
                if not is_secret_reference(s["stored"]):
                    continue
                ref = secret_reference_name(s["stored"])
                hash_at = ref.find("#")
                base = ref if hash_at < 0 else ref[:hash_at]
                to = renames.get(base)
                if not to:
                    continue
                await write(s["provider"], s["section"], s["key"], f"{to}{'' if hash_at < 0 else ref[hash_at:]}")
                done.append({"provider": s["provider"], "section": s["section"], "key": s["key"], "before": s["stored"]})
        except BaseException:
            await undo()
            raise
        return {"updated": len(done), "kind": "settings", "undo": undo}

    return rewrite


async def find_plain_text_settings(registry: Any) -> list[dict[str, str]]:
    """The secret settings that hold a literal (not a reference) in their store."""
    try:
        await registry.ready()
    except Exception:  # noqa: BLE001
        pass
    return [
        {"provider": s["provider"].id, "section": s["section"], "key": s["key"]}
        for s in _stored(registry) if not is_secret_reference(s["stored"])
    ]


async def migrate_plain_text_settings(registry: Any, secrets: CliSecrets) -> dict[str, int]:
    """Writes each plain-text secret setting again, which moves it into the vault (the rule of a new write); one that fails is counted and left as it is."""
    try:
        await registry.ready()
    except Exception:  # noqa: BLE001
        pass
    plain = [s for s in _stored(registry) if not is_secret_reference(s["stored"])]
    if not plain:
        return {"moved": 0, "failed": 0}
    if not secrets.status().writable:
        return {"moved": 0, "failed": len(plain)}
    moved = failed = 0
    for s in plain:
        try:
            if not is_cli_config_writer(s["provider"]):
                raise RuntimeError("read-only")
            await s["provider"].update(s["section"], {s["key"]: s["stored"]}, None, cli_config_context(None, "api"))
            moved += 1
        except Exception:  # noqa: BLE001
            failed += 1
    return {"moved": moved, "failed": failed}
