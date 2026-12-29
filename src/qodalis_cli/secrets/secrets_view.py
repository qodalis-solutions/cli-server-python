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

from .cli_secrets import SECRET_ROOT_FOLDER
from .secret_access import SecretPerson


class CliSecretsView:
    def __init__(self, vault: Any, person: SecretPerson) -> None:
        self._vault = vault
        self.person = person

    def sees(self, name: str) -> bool:
        """True when the caller may read the secret (an environment key counts as its secret)."""
        return self._vault.permit(name, self.person, "read").allowed

    async def explain_access(self, name: str) -> Optional[dict[str, Any]]:
        """Who may do what with a secret, as this caller may learn it: None (not found) unless the secret is there and the caller may read it, and without the
        folders the caller may not read (their names are not theirs to learn).  One decision for the routes and the commands."""
        if await self.describe(name) is None:
            return None
        return self.readable_access(name, self._vault.explain_access(name))

    def check_access(self, name: str, subject: str, action: str) -> Optional[dict[str, Any]]:
        """The check of one subject (``kind:id``) against a secret.  None (not found) unless the secret is there and the caller may read it; an administrator may
        also check a name that is not there yet.  The explanation holds only the folders the caller may read."""
        if not self.person.admin and (self._vault.describe_sync(split_secret_key(name)["name"]) is None or not self.sees(name)):
            return None
        return self.readable_access(name, self._vault.check_subject(name, subject, action))

    def readable_access(self, name: str, access: dict[str, Any]) -> dict[str, Any]:
        """An explanation of access without the folders the caller may not read (an administrator sees all)."""
        if self.person.admin:
            return access
        base = split_secret_key(name)["name"]

        def ok(p: str) -> bool:
            return p == "" or p == base or p == SECRET_ROOT_FOLDER or self._vault.permit_folder(p, self.person, "read").allowed

        out = {k: v for k, v in access.items() if k != "cutAt"}
        if "effective" in access:
            out["effective"] = [p for p in access["effective"] if ok(p)]
        if "rules" in access:
            out["rules"] = [r for r in access["rules"] if ok(r["origin"]["path"])]
        if "cutAt" in access and ok(access["cutAt"]):
            out["cutAt"] = access["cutAt"]
        return out

    def folder_change_refusal(self, path: str, rules_change: bool) -> Optional[dict[str, Any]]:
        """Why this caller may not change a folder (a description, or its rules when ``rules_change``), or None when they may.  A folder the caller may not read is
        judged like one that is not there (only the folders above it speak); the one difference left is for someone the folders let create it, who is told it is
        taken (accepted, see the PUT route).  One decision for the route and the command."""
        record = any(f["path"] == path for f in self._vault.folder_records())
        hidden = record and not self._vault.permit_folder(path, self.person, "read").allowed
        if rules_change:
            allowed = self._vault.explicitly_granted(path, self.person, "admin", True, hidden)
        else:
            allowed = self._vault.permit_folder(path, self.person, "write", hidden).allowed
        if hidden and allowed:
            return {"status": 404, "message": f"no folder {path}"}
        if not allowed:
            return {"status": 403, "message": "changing the rules of a folder needs secrets:admin or the admin right on it" if rules_change else f"you may not change the folder {path}"}
        return None

    async def mount_seen(self, info: dict[str, Any]) -> Optional[dict[str, Any]]:
        """A mount as this caller may see it: none under a folder they may not read; what they may read is counted from their own view, and the address and
        credential names (``settings``, ``secretRef``) and the last error stay with ``secrets:admin``."""
        if self.person.admin:
            return info
        if not self._vault.permit_folder(info["path"], self.person, "read").allowed:
            return None
        rest = {k: v for k, v in info.items() if k not in ("lastError", "lastTest", "settings", "secrets")}
        shown: dict[str, Any] = {**rest, "settings": {}, "secrets": {k: {"isSet": v.get("isSet")} for k, v in (info.get("secrets") or {}).items()}}
        shown["count"] = (await self.list(CliSecretFilter(folder=info["path"], size=1)))["total"]
        if info.get("lastTest"):
            shown["lastTest"] = {"ok": info["lastTest"].get("ok"), "at": info["lastTest"].get("at")}
        return shown

    def _visible(self, record: CliSecretRecord) -> bool:
        return self._vault.permit(record.name, self.person, "read").allowed

    def _require(self, name: str, action: str) -> None:
        base = split_secret_key(name)["name"]
        exists = self._vault.describe_sync(base) is not None
        # A secret the caller may not read is judged like a name that is not there: only the folders above it speak.  The one difference left is for someone
        # the folders let create the name (a holder of ``write`` on the folder): they are told it is taken (accepted, see the PUT route)
        hidden = exists and not self.sees(base)
        known = exists and not hidden
        allowed = (self._vault.permit(base, self.person, action) if known else self._vault.permit_new(base, self.person, action)).allowed
        if hidden and allowed:
            raise SecretNotFoundError(f"no secret {base}")
        if not allowed:
            if not known and action != "write":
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
        """What a write would do: the same decision as the write itself (``_require``), so a row the preview calls create or update is one the apply step writes.  A
        secret the caller may not read is refused here and there alike; a holder of ``write`` on the folder above learns that the name is taken (accepted, see the PUT route)."""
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
        # What the caller may not read is not there for them (a name that is not there answers not found)
        if not self.sees(base):
            raise SecretNotFoundError(f"no secret {base}")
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
