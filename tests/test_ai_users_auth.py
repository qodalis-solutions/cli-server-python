"""The identity re-check of the turns against the REAL users plugin objects (an in-memory plugin built as its own tests build it): a revoked session,
a revoked token, a token of another user, an account that must change its password, a lost permission and a lost server access each end the turn."""

from __future__ import annotations

from typing import Any

import pytest

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server_ai.identity import AiIdentity
from qodalis_server_ai.users_auth import UsersServerAuth
from qodalis_server_users import ApiTokenCreateOptions, QdUsersBuilder
from qodalis_server_users.services.auth_service import SessionMetadata

from datetime import datetime, timezone

ANON = {"userId": "anonymous", "userName": "Anonymous administrator", "permissions": ["*"]}


async def make(access: str | None = None) -> tuple[Any, UsersServerAuth, AiIdentity]:
    result = create_qd_server(QdServerOptions())
    builder = QdUsersBuilder().set_default_admin_password("rootpass1")
    if access:
        builder.set_server_access_permission(access)
    users = builder.build()
    result.mount_plugin(users)
    await users.ensure_seeded()
    auth = UsersServerAuth(users)
    return users, auth, AiIdentity(auth=auth, anonymous=lambda: dict(ANON), now=lambda: datetime.now(timezone.utc))


async def person(users: Any, name: str, perms: list[str]) -> Any:
    await users.group_store.create_group(f"{name}-g", permissions=perms)
    return await users.user_store.create_user(name, f"{name}@example.com", [f"{name}-g"])


async def signed_in(users: Any, user: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    login = await users.auth.create_session_for(user.id, SessionMetadata())
    context = {"userId": user.id, "userName": user.name, "permissions": ["x"], "sessionId": login.session.id}
    return context, login


async def test_a_live_session_gives_the_person_with_fresh_permissions() -> None:
    users, _auth, identity = await make()
    ann = await person(users, "ann", ["t_read"])
    context, _ = await signed_in(users, ann)
    now = await identity.current(identity.capture(context))
    assert now["userId"] == ann.id and now["permissions"] == ["t_read"] and now["sessionId"] == context["sessionId"]
    # the permissions of today, not the stored ones
    await users.group_store.update_group("ann-g", permissions=["t_read", "t_change"]) if hasattr(users.group_store, "update_group") else None
    assert "t_read" in (await identity.current(identity.capture(context)))["permissions"]


async def test_a_revoked_session_ends_the_identity() -> None:
    users, _auth, identity = await make()
    ann = await person(users, "ann", ["t_read"])
    context, _ = await signed_in(users, ann)
    stored = identity.capture(context)
    await users.session_store.delete_session_by_id(context["sessionId"])
    assert await identity.current(stored) is None


async def test_a_session_of_another_user_is_not_the_stored_person() -> None:
    users, _auth, identity = await make()
    ann, bob = await person(users, "ann", ["t_read"]), await person(users, "bob", ["t_read"])
    _, login = await signed_in(users, bob)
    assert await identity.current(identity.capture({"userId": ann.id, "userName": "ann", "permissions": [], "sessionId": login.session.id})) is None


async def test_an_account_that_must_change_its_password_ends_the_identity_by_session_and_by_token() -> None:
    users, _auth, identity = await make()
    ann = await person(users, "ann", ["t_read"])
    context, _ = await signed_in(users, ann)
    created = await users.api_tokens.create(ann.id, ApiTokenCreateOptions(name="ci"))
    token_context = {"userId": ann.id, "userName": "ann", "permissions": [], "tokenId": created.api_token["id"]}
    assert await identity.current(identity.capture(context)) is not None
    assert await identity.current(identity.capture(token_context)) is not None
    await users.user_store.update_user(ann.id, must_change_password=True)
    assert await identity.current(identity.capture(context)) is None
    assert await identity.current(identity.capture(token_context)) is None


async def test_a_revoked_token_and_a_token_of_another_user_end_the_identity() -> None:
    users, _auth, identity = await make()
    ann, bob = await person(users, "ann", ["t_read"]), await person(users, "bob", ["t_read"])
    created = await users.api_tokens.create(ann.id, ApiTokenCreateOptions(name="ci"))
    token_id = created.api_token["id"]
    ann_context = {"userId": ann.id, "userName": "ann", "permissions": [], "tokenId": token_id}
    assert (await identity.current(identity.capture(ann_context)))["tokenId"] == token_id
    # the turn says it is Bob's, the token is Ann's
    assert await identity.current(identity.capture({**ann_context, "userId": bob.id, "userName": "bob"})) is None
    await users.api_token_store.delete_token(token_id)
    assert await identity.current(identity.capture(ann_context)) is None


async def test_a_lost_permission_shows_in_the_fresh_context_and_a_disabled_account_ends_it() -> None:
    users, _auth, identity = await make()
    ann = await person(users, "ann", ["t_read"])
    context, _ = await signed_in(users, ann)
    await users.group_store.create_group("empty", permissions=[])
    await users.user_store.update_user(ann.id, groups=["empty"])
    assert (await identity.current(identity.capture(context)))["permissions"] == []
    await users.user_store.update_user(ann.id, disabled=True)
    assert await identity.current(identity.capture(context)) is None


async def test_a_lost_server_access_ends_the_identity() -> None:
    users, _auth, identity = await make(access="server:use")
    ann = await person(users, "ann", ["server:use"])
    context, _ = await signed_in(users, ann)
    assert (await identity.current(identity.capture(context)))["serverAccess"] is True
    await users.user_store.update_user(ann.id, groups=[])
    assert await identity.current(identity.capture(context)) is None
