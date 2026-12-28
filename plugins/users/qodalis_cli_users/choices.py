"""The lists forms and filters pick from: ``groups`` and ``users``."""

from __future__ import annotations

from typing import Any

from qodalis_cli_server_abstractions.config import CliChoiceRegistration, CliConfigChoice

from .stores.interfaces import IGroupStore, IUserStore


def create_users_choices(user_store: IUserStore, group_store: IGroupStore) -> list[CliChoiceRegistration]:
    """``groups`` (a setting such as the identity sign-up groups, the flow step ``users.notify``) and ``users`` (the accounts, by id).  ``users:read``
    sees them; ``config:read`` also sees the groups (to fill in a setting that names groups)."""

    async def groups(request: Any) -> list[CliConfigChoice]:
        return [
            CliConfigChoice(value=g.name, **({"description": g.description} if g.description else {}), **({"badge": "built-in"} if g.built_in else {}))
            for g in sorted(await group_store.get_groups(), key=lambda g: g.name.lower())
        ]

    async def users(request: Any) -> list[CliConfigChoice]:
        return [
            CliConfigChoice(value=u.id, label=u.name, **({"description": u.email} if u.email else {}))
            for u in sorted((u for u in await user_store.get_users() if not u.disabled), key=lambda u: u.name.lower())
        ]

    return [
        CliChoiceRegistration(id="groups", permission=["users:read", "config:read"], provider=groups),
        CliChoiceRegistration(id="users", permission="users:read", provider=users),
    ]
