"""What the users plugin knows that tasks need: the groups of an account, every account with its permissions and the groups that exist.
An account is a plain dict ``{id, name, disabled, groups, permissions}`` (``permissions`` is the union of its groups' permissions)."""

from __future__ import annotations

from typing import Any, Optional, Protocol

from qodalis_cli_server_abstractions import has_cli_permission

__all__ = ["DirectoryUser", "StoreDirectory", "TasksDirectory", "user_holds", "users_directory"]

DirectoryUser = dict[str, Any]


class TasksDirectory(Protocol):
    """``groups_of(user_id)``, ``users()`` and ``group_names()``, all async."""

    async def groups_of(self, user_id: str) -> list[str]: ...

    async def users(self) -> list[DirectoryUser]: ...

    async def group_names(self) -> list[str]: ...


class StoreDirectory:
    """The directory over the user store and the group store of the users plugin."""

    def __init__(self, user_store: Any, group_store: Any) -> None:
        self.user_store = user_store
        self.group_store = group_store

    async def groups_of(self, user_id: str) -> list[str]:
        user = await self.user_store.get_user(user_id)
        return list(getattr(user, "groups", None) or []) if user is not None else []

    async def users(self) -> list[DirectoryUser]:
        permissions_of = {g.name.lower(): list(g.permissions or []) for g in await self.group_store.get_groups()}
        out: list[DirectoryUser] = []
        for u in await self.user_store.get_users():
            groups = list(getattr(u, "groups", None) or [])
            granted: list[str] = []
            for g in groups:
                for p in permissions_of.get(g.lower(), []):
                    if p not in granted:
                        granted.append(p)
            out.append({"id": u.id, "name": u.name, "disabled": bool(getattr(u, "disabled", False)), "groups": groups, "permissions": granted})
        return out

    async def group_names(self) -> list[str]:
        return [g.name for g in await self.group_store.get_groups()]


def users_directory(services: Any) -> Optional[TasksDirectory]:
    """The directory of the users plugin (the plugin service ``users``), or None without that plugin."""
    try:
        users = services.get("users") if services is not None and services.has("users") else None
    except Exception:  # noqa: BLE001
        users = None
    user_store = getattr(users, "user_store", None)
    group_store = getattr(users, "group_store", None)
    if user_store is None or group_store is None:
        return None
    return StoreDirectory(user_store, group_store)


def user_holds(user: dict[str, Any], permission: str) -> bool:
    """Whether an account holds a permission (its groups' permissions, ``*`` wildcards)."""
    return has_cli_permission(user.get("permissions"), permission)
