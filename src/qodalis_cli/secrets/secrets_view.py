"""The vault as one caller sees it (spec 1b.4): the same operations, each judged by the rules of the vault.  A secret the caller may not read is not there
(not found) and is absent from lists, counts and folders; one it may read but not change or reveal is refused (forbidden).  ``secrets:admin`` passes
everywhere; a server with no rules is not slowed down by the checks."""

from __future__ import annotations

from typing import Any, Optional

from qodalis_cli_server_abstractions import (
    CLI_SECRET_ANY_OWNER,
    CliSecretFilter,
    CliSecretInfo,
    CliSecretPut,
    CliSecretRecord,
    CliSecretSetOptions,
    SecretForbiddenError,
    SecretNotFoundError,
    split_secret_key,
)

from .secret_access import SecretPerson


class CliSecretsView:
    def __init__(self, vault: Any, person: SecretPerson) -> None:
        self._vault = vault
        self.person = person

    def sees(self, name: str) -> bool:
        """True when the caller may read the secret (an environment key counts as its secret)."""
        return self._vault.permit(name, self.person, "read").allowed

    def _visible(self, record: CliSecretRecord) -> bool:
        return self._vault.permit(record.name, self.person, "read").allowed

    def _require(self, name: str, action: str) -> None:
        base = split_secret_key(name)["name"]
        exists = self._vault.describe_sync(base) is not None
        if exists and not self.sees(base):
            raise SecretNotFoundError(f"no secret {base}")
        if not self._vault.permit(base, self.person, action).allowed:
            if not exists and action != "write":
                raise SecretNotFoundError(f"no secret {base}")
            raise SecretForbiddenError(f"you may not {'change' if action == 'write' else action} {base}")

    def _require_owner_change(self, name: str, owner: Any) -> None:
        """The owner of a secret decides which plugin may use it whatever the rules say, so changing it is a change of the rules: it needs what editing the
        rules needs (``secrets:admin`` or the admin right on it).  Where no rule applies there is nothing to get around."""
        if owner is CLI_SECRET_ANY_OWNER:
            return
        base = split_secret_key(name)["name"]
        current = self._vault.describe_sync(base)
        if (current.owner if current is not None else None) == owner:
            return
        if not self._vault.explain_access(base)["rules"]:
            return
        if not self._vault.explicitly_granted(base, self.person, "admin", False):
            raise SecretForbiddenError("changing the owner of a secret needs secrets:admin or the admin right on it")

    def can(self, name: str, action: str) -> bool:
        """May the caller do the action (for the routes that decide before they act)."""
        return self._vault.permit(name, self.person, action).allowed

    async def get(self, name: str, field: Optional[str] = None, exact: bool = False) -> Optional[str]:
        """``exact``: the record named (a secret or its value of one environment), not what this server's environment resolves it to."""
        if self._vault.describe_sync(split_secret_key(name)["name"]) is None:
            return None
        self._require(name, "reveal")
        return self._vault.get_sync(name, field, exact)

    def get_sync(self, name: str, field: Optional[str] = None) -> Optional[str]:
        self._require(name, "reveal")
        return self._vault.get_sync(name, field)

    async def describe(self, name: str) -> Optional[CliSecretInfo]:
        return await self._vault.describe(name) if self.sees(name) else None

    async def list(self, filter: Optional[CliSecretFilter] = None) -> dict[str, Any]:  # noqa: A002
        return self._vault.list_visible(filter or CliSecretFilter(), self._visible)

    def folders(self) -> list[dict[str, Any]]:
        return self._vault.folders(self._visible, lambda path: self._vault.permit_folder(path, self.person, "read").allowed)

    def overview(self) -> dict[str, Any]:
        return self._vault.overview(self._visible)

    def status(self) -> Any:
        return self._vault.status(self._visible)

    async def put(self, name: str, put: CliSecretPut) -> CliSecretInfo:
        self._require(name, "write")
        self._require_owner_change(name, put.owner)
        return await self._vault.put(name, put)

    async def put_with_change(self, name: str, put: CliSecretPut) -> tuple[CliSecretInfo, str]:
        """:meth:`put` with what it did (created, value, metadata, both, none)."""
        self._require(name, "write")
        self._require_owner_change(name, put.owner)
        return await self._vault.put_with_change(name, put)

    async def preview_put(self, name: str, put: CliSecretPut) -> dict[str, Any]:
        """What a write would do (the caller needs the right to write there; the answer holds no value)."""
        base = split_secret_key(name)["name"]
        # A secret the caller cannot see is judged like a name that is not there, so the preview does not tell the two apart
        if self._vault.describe_sync(base) is not None and not self.sees(base):
            if not self._vault.permit_new(base, self.person, "write").allowed:
                raise SecretForbiddenError(f"you may not change {base}")
            return {"action": "create", "type": put.type or "text", "fields": list((put.fields or {}).keys())}
        self._require(name, "write")
        self._require_owner_change(name, put.owner)
        return await self._vault.preview_put(name, put)

    async def put_many(self, items: list[tuple[str, CliSecretPut]]) -> list[CliSecretInfo]:
        """Several writes as one (all or nothing); every one needs the right to write there, checked before the first is written."""
        for key, item in items:
            self._require(key, "write")
            self._require_owner_change(key, item.owner)
        return await self._vault.put_many(items)

    def export_items(self, paths: Optional[list[str]] = None, history: bool = False) -> dict[str, Any]:
        """The records an export holds: the ones this caller may read."""
        return self._vault.export_items(paths, history, self._visible)

    async def set(self, name: str, value: str, options: Optional[CliSecretSetOptions] = None) -> CliSecretInfo:
        self._require(name, "write")
        self._require_owner_change(name, options.owner if options is not None else CLI_SECRET_ANY_OWNER)
        return await self._vault.set(name, value, options)

    async def delete(self, name: str) -> bool:
        base = split_secret_key(name)["name"]
        if self._vault.describe_sync(base) is None:
            return False
        self._require(name, "admin" if self._vault.explain_access(base)["rules"] else "write")
        return await self._vault.delete(name)

    async def rotate(self, name: str, input: dict[str, Any]) -> CliSecretInfo:  # noqa: A002
        self._require(name, "write")
        return await self._vault.rotate(name, input)

    async def versions(self, name: str, page: Optional[int] = None, size: Optional[int] = None) -> dict[str, Any]:
        self._require(name, "read")
        return await self._vault.versions(name, page, size)

    async def reveal_version(self, name: str, version: int, field: Optional[str] = None) -> str:
        self._require(name, "reveal")
        return await self._vault.reveal_version(name, version, field)

    async def restore(self, name: str, version: int, options: Optional[CliSecretSetOptions] = None) -> CliSecretInfo:
        self._require(name, "write")
        return await self._vault.restore(name, version, options)

    async def delete_version(self, name: str, version: int) -> None:
        self._require(name, "write")
        await self._vault.delete_version(name, version)
