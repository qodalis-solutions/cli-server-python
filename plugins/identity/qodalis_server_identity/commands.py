"""The ``identity`` terminal command (contract section 8, decision 33): ``providers``, ``links [--user <name>]``,
``unlink <provider> [--user <name>]``."""

from __future__ import annotations

import datetime
from typing import Any

from qodalis_server_abstractions import (
    CliCommandExample,
    CliCommandParameterDescriptor as Param,
    CliCommandProcessor,
    CliOutput,
    CliProcessCommand,
    col,
    get_positionals,
)
from qodalis_server_users import AuthContext, User, UsersApiError
from qodalis_server_users.permissions import has_permission

from .service import IdentityService

USER_PARAM = Param("user", "The user (default: you); another user needs the users:read permission (users:update to unlink)", False, "string")


def _protected(users: Any) -> bool:
    """Whether a sign-in stands in front of the server's commands (decided from the configuration, never from the caller's absence)."""
    return bool(getattr(users, "protect_server", True))


def _caller() -> Any:
    """The signed-in caller of the command (``None`` on a server without sign-in)."""
    try:
        from qodalis_server import get_qd_caller

        return get_qd_caller()
    except ImportError:  # pragma: no cover - without the server package
        return None


def _fail(out: CliOutput, message: str) -> int:
    out.error(f"Error: {message}")
    return 1


def _when(ms: int) -> str:
    return datetime.datetime.fromtimestamp(ms / 1000, datetime.timezone.utc).strftime("%Y-%m-%d %H:%M")


class _Base(CliCommandProcessor):
    value_required = False

    def __init__(self, service: IdentityService, users: Any) -> None:
        self.service = service
        self.users = users

    async def _subject(self, command: CliProcessCommand, permission: str) -> "tuple[str, str, bool] | str":
        """``(id, name, own)`` of the user the command is about: ``--user``, else the signed-in caller; the permission is needed for someone
        else.  A string is the error."""
        caller = _caller()
        named = (command.args or {}).get("user")
        named = named.strip() if isinstance(named, str) else ""
        if not named or (caller is not None and named in (caller.user_name, caller.user_id)):
            if caller is None:
                return "sign in first, or name a user with --user"
            return caller.user_id, caller.user_name, True
        # The operator's rights apply only when the server is not protected (decided from its configuration, not from the caller's absence)
        if caller is None and _protected(self.users):
            return "sign in first"
        if caller is not None and not has_permission(caller.permissions, permission):
            return f"forbidden: missing permission {permission}"
        user = await self.users.user_store.get_user(named)
        return (user.id, user.name, False) if user else f"user not found: {named}"


class _Providers(_Base):
    command = "providers"
    read_only = True
    description = "Lists the sign-in providers: id, title, configured, enabled"
    parameters: list = []

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        providers = self.service.registered()
        if not providers:
            out.info("No sign-in providers are registered.")
            return 0
        out.table([[p.id, p.title, "yes" if p.configured() else "no", "yes" if p.enabled() else "no"] for p in providers],
                  [col.code("Id"), col.text("Title"), col.text("Configured"), col.text("Enabled")])
        return 0


class _Links(_Base):
    command = "links"
    read_only = True
    description = "Lists the accounts linked to you (or to --user)"
    parameters = [USER_PARAM]
    examples = [CliCommandExample("identity links", "Your linked sign-in accounts")]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        who = await self._subject(command, "users:read")
        if isinstance(who, str):
            return _fail(out, who)
        view = await self.service.links_view(who[0])
        out.key_value([{"key": "User", "value": who[1]}, {"key": "Password", "value": "set" if view["hasPassword"] else "not set"}])
        if not view["links"]:
            out.info("No linked accounts.")
            return 0
        out.table([[l["provider"], l.get("login", ""), l.get("email", ""), _when(l["createdAt"]), _when(l["lastUsedAt"])] for l in view["links"]],
                  [col.code("Provider"), col.text("Login"), col.text("Email"), col.text("Linked"), col.text("Last used")])
        return 0


class _Unlink(_Base):
    command = "unlink"
    destructive = True
    description = "Unlinks a provider from you (or from --user)"
    parameters = [USER_PARAM]
    examples = [CliCommandExample("identity unlink github", "Stop signing in with GitHub")]

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        positionals = get_positionals(command)
        if not positionals:
            return _fail(out, "name the provider: identity unlink <provider>")
        provider = positionals[0]
        who = await self._subject(command, "users:update")
        if isinstance(who, str):
            return _fail(out, who)
        caller = _caller()
        # Your own sign-in methods change with a session only, never with an API token
        if who[2] and caller is not None and caller.token_id:
            return _fail(out, "API tokens cannot change sign-in methods")
        context = AuthContext(user=User(id=caller.user_id, name=caller.user_name, email=""), groups=[], permissions=list(caller.permissions)) if caller else None
        try:
            await self.service.unlink(who[0], provider, caller.user_name if caller else "terminal", caller.user_id if caller else None, who[2], None, context)
        except UsersApiError as exc:
            return _fail(out, exc.message)
        except Exception as exc:  # noqa: BLE001
            return _fail(out, str(exc))
        out.success(f"Unlinked {provider} from {who[1]}.")
        return 0


class CliIdentityCommandProcessor(CliCommandProcessor):
    """``identity``: ``providers``, ``links``, ``unlink``."""

    command = "identity"
    description = "Sign-in providers and the accounts linked to a user"
    module = "identity"
    icon = "🪪"

    def __init__(self, service: IdentityService, users: Any) -> None:
        self._providers = _Providers(service, users)
        self._processors = [self._providers, _Links(service, users), _Unlink(service, users)]

    @property
    def processors(self) -> list:
        return self._processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return await self._providers.handle_output(command, out)
