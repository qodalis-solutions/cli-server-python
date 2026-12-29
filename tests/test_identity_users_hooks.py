"""What the identity plugin builds on in the users plugin: create_session_for, has_password, the sign-in policy and error codes
(ported from the Node reference ``users-identity-hooks.test.ts``)."""

from __future__ import annotations

import pytest

from qodalis_server_users import UsersApiError

from .test_users_api import ROOT_PASS, Api, _make_api, assert_error


@pytest.fixture()
def api() -> Api:
    return _make_api()


def test_create_session_for_opens_the_session_a_password_login_opens(api: Api):
    root = api.login("root", ROOT_PASS)
    uid = api.create_user(root, "mona", None)["id"]
    from qodalis_server_users import SessionMetadata

    import asyncio

    result = asyncio.run(api.plugin.auth_service.create_session_for(uid, SessionMetadata(remote_address="10.0.0.1", user_agent="test"), "Login with GitHub"))
    assert len(result.token) == 64
    assert result.user.id == uid
    current = api.get("/sessions/current", result.token)
    assert current.status_code == 200 and current.json()["id"] == result.session.id
    assert result.session.metadata.remote_address == "10.0.0.1" and result.session.metadata.user_agent == "test"
    assert api.get("/users/mona", root).json()["lastLoginAt"] > 0
    entries = [e for e in api.get("/audit", root).json() if e["event"] == "login" and e.get("userId") == uid]
    assert entries[0]["details"] == "Login with GitHub"
    assert entries[0]["metadata"]["remoteAddress"] == "10.0.0.1" and entries[0]["metadata"]["sessionId"] == result.session.id


def test_password_login_still_audits_login_successful(api: Api):
    root = api.login("root", ROOT_PASS)
    api.create_user(root, "mona")
    api.login("mona", "pass1234")
    entries = [e for e in api.get("/audit", root).json() if e["event"] == "login" and e["username"] == "mona"]
    assert entries[0]["details"] == "Login successful"


def test_create_session_for_refuses_an_unknown_user_404_and_a_disabled_one_403(api: Api):
    import asyncio

    root = api.login("root", ROOT_PASS)
    uid = api.create_user(root, "mona", None)["id"]
    with pytest.raises(UsersApiError) as unknown:
        asyncio.run(api.plugin.auth_service.create_session_for("nobody"))
    assert unknown.value.status_code == 404
    assert api.put(f"/users/{uid}", root, json={"disabled": True}).status_code == 200
    with pytest.raises(UsersApiError) as disabled:
        asyncio.run(api.plugin.auth_service.create_session_for(uid))
    assert disabled.value.status_code == 403 and disabled.value.message == "account disabled"


def test_has_password_tells_a_user_with_a_password_from_one_without(api: Api):
    import asyncio

    root = api.login("root", ROOT_PASS)
    with_password = api.create_user(root, "a", "secret12")["id"]
    without = api.create_user(root, "b", None)["id"]
    assert asyncio.run(api.plugin.auth_service.has_password(with_password)) is True
    assert asyncio.run(api.plugin.auth_service.has_password(without)) is False


def test_the_sign_in_policy_refuses_a_verified_password_with_its_own_status_and_code_and_is_not_consulted_for_a_wrong_one(api: Api):
    root = api.login("root", ROOT_PASS)
    api.create_user(root, "mona", "monapass1")
    seen: list[str] = []

    def policy(user, method):
        seen.append(f"{user.name}:{method}")
        return {"code": "nope", "message": "not today", "status": 418} if user.name == "mona" else None

    api.plugin.auth_service.set_sign_in_policy(policy)
    refused = api.login_res("mona", "monapass1")
    assert refused.status_code == 418
    assert refused.json() == {"error": "not today", "code": "nope"}
    assert api.login_res("mona", "wrong").status_code == 401
    assert api.login_res("root", ROOT_PASS).status_code == 201
    assert seen == ["mona:password", "root:password"]
    api.plugin.auth_service.set_sign_in_policy(None)
    assert api.login_res("mona", "monapass1").status_code == 201


def test_errors_without_a_code_keep_the_old_shape(api: Api):
    res = api.login_res("root", "wrong")
    assert res.status_code == 401
    assert res.json() == {"error": "invalid credentials"}
    assert_error(api.login_res("nobody", "x"), 401)


def test_the_plugin_exposes_external_auth_and_options(api: Api):
    assert api.plugin.external_auth is False
    assert api.plugin.options.read_only_users is False
