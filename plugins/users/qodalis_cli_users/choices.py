"""The lists forms and filters pick from: ``groups`` and ``users``."""

from __future__ import annotations

from typing import Any

from qodalis_cli_server_abstractions.config import CliChoiceRegistration, CliConfigChoice

from .stores.interfaces import IApiTokenStore, IGroupStore, IUserStore


def create_users_choices(user_store: IUserStore, group_store: IGroupStore, token_store: IApiTokenStore | None = None) -> list[CliChoiceRegistration]:
    """``groups`` (a setting such as the identity sign-up groups, the flow step ``users.notify``) and ``users`` (the accounts, by id).  ``users:read``
    sees them; ``config:read`` also sees the groups (to fill in a setting that names groups)."""

    async def groups(request: Any) -> list[CliConfigChoice]:
        return [
            CliConfigChoice(value=g.name, label=g.name, **({"description": g.description} if g.description else {}), **({"badge": "built-in"} if g.built_in else {}))
            for g in sorted(await group_store.get_groups(), key=lambda g: g.name.lower())
        ]

    async def users(request: Any) -> list[CliConfigChoice]:
        return [
            CliConfigChoice(value=u.id, label=u.name, **({"description": u.email} if u.email else {}))
            for u in sorted((u for u in await user_store.get_users() if not u.disabled), key=lambda u: u.name.lower())
        ]

    async def tokens(request: Any) -> list[CliConfigChoice]:
        """The API tokens a person may name in a rule: all of them for ``users:read``, else their own.  Never the token itself."""
        context = request.caller
        every = context is None or context.has_permission("users:read")
        mine = getattr(getattr(context, "caller", None), "user_id", None)
        names = {u.id: u.name for u in await user_store.get_users()}
        found = await token_store.get_tokens(None if every else (mine or ""))  # type: ignore[union-attr]
        return [
            CliConfigChoice(value=t.id, label=t.name, **({"description": names[t.user_id]} if names.get(t.user_id) else {}))
            for t in sorted((t for t in found if every or (mine is not None and t.user_id == mine)), key=lambda t: t.name.lower())
        ]

    extra = [CliChoiceRegistration(id="tokens", permission=["users:read", "secrets:admin", "secrets:write"], provider=tokens)] if token_store is not None else []
    return [
        *extra,
        CliChoiceRegistration(id="groups", permission=["users:read", "config:read"], provider=groups),
        CliChoiceRegistration(id="users", permission="users:read", provider=users),
    ]
