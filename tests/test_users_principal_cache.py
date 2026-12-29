"""The principal cache of the users plugin (contract sections 13 and 20.1): who a caller is is kept in process memory (``cache.local``) for
``principal_cache_seconds``, dropped at once by the changes made through the plugin's stores and by its events, never written to the mounted store."""

from __future__ import annotations

import asyncio
import hashlib
import time

import pytest

from qodalis_server import create_qd_server
from qodalis_server_users import QdUsersBuilder
from qodalis_server_users.models import ApiToken, SessionMetadata
from qodalis_server_users.stores.in_memory_api_token_store import InMemoryApiTokenStore
from qodalis_server_users.stores.in_memory_group_store import InMemoryGroupStore
from qodalis_server_users.stores.in_memory_session_store import InMemorySessionStore
from qodalis_server_users.stores.in_memory_user_store import InMemoryUserStore
from qodalis_server_abstractions.cache import MemoryCacheStore

pytestmark = pytest.mark.asyncio


class Counting:
    """Counts the calls of the read methods of a store."""

    def __init__(self, store, names):
        self._store, self.calls = store, {n: 0 for n in names}
        for name in names:
            original = getattr(store, name)

            def make(original=original, name=name):
                async def counted(*a, **k):
                    self.calls[name] += 1
                    return await original(*a, **k)

                return counted

            setattr(store, name, make())

    def reads(self) -> int:
        return sum(self.calls.values())


class Rig:
    pass


async def rig(**options) -> Rig:
    r = Rig()
    r.users, r.groups, r.sessions, r.tokens = InMemoryUserStore(), InMemoryGroupStore(), InMemorySessionStore(), InMemoryApiTokenStore()
    builder = QdUsersBuilder().set_user_store(r.users).set_group_store(r.groups).set_session_store(r.sessions).set_api_token_store(r.tokens).set_default_admin_password("pw123456")
    if "seconds" in options:
        builder.set_principal_cache_seconds(options["seconds"])
    r.plugin = builder.set_protect_server(False).build()
    r.cli = create_qd_server()
    r.cli.mount_plugin(r.plugin)
    r.auth = r.plugin.auth_service
    r.cli.cache.attach_bus(r.cli.event_bus)
    await r.auth.seed("pw123456")
    await r.groups.create_group("ops", "Operators", ["jobs:read"])
    r.alice = await r.users.create_user("alice", "alice@example.com", ["ops"])
    r.bob = await r.users.create_user("bob", "bob@example.com", ["ops"])
    r.reads = Counting(r.users, ["get_user"]), Counting(r.groups, ["get_group"]), Counting(r.sessions, ["get_session"])
    return r


async def session_for(r: Rig, user) -> str:
    # a session straight on the store (the password flow is not what is tested)
    token = "tok-" + user.name
    await r.sessions.create_session(user.id, hashlib.sha256(token.encode()).hexdigest(), SessionMetadata(), user_name=user.name)
    return token


def reads(r: Rig) -> int:
    return sum(c.reads() for c in r.reads)


async def test_the_second_request_reads_no_user_group_or_session_the_entry_is_tagged_and_lives_on_the_local_cache_of_the_namespace_users():
    r = await rig()
    token = await session_for(r, r.alice)
    first = await r.auth.authenticate_token(token)
    after_first = reads(r)
    assert after_first > 0
    second = await r.auth.authenticate_token(token)
    assert reads(r) == after_first
    assert first.user.name == second.user.name == "alice" and second.permissions == first.permissions and "jobs:read" in second.permissions
    h = hashlib.sha256(token.encode()).hexdigest()
    entry = await r.cli.cache.local.entry(f"users:principal:{h}")
    assert entry is not None and sorted(entry["tags"]) == sorted([f"users:user:{r.alice.id}", f"users:session:{first.session.id}"])
    assert await r.cli.cache.entry(f"users:principal:{h}") is None  # never on the mounted store


async def test_principal_cache_seconds_0_turns_it_off_every_request_reads_the_stores_and_it_is_0_to_60():
    r = await rig(seconds=0)
    token = await session_for(r, r.alice)
    await r.auth.authenticate_token(token)
    one = reads(r)
    await r.auth.authenticate_token(token)
    assert reads(r) == one * 2
    for value, expected in ((-5, 0), (90, 60), (12, 12), ("x", 10)):
        r.auth.principal_cache_seconds = value
        assert r.auth.principal_cache_seconds == expected


async def test_a_caller_never_gets_another_callers_identity_the_key_is_the_hash_of_the_callers_own_token():
    r = await rig()
    a, b = await session_for(r, r.alice), await session_for(r, r.bob)
    assert (await r.auth.authenticate_token(a)).user.name == "alice"
    assert (await r.auth.authenticate_token(b)).user.name == "bob"
    assert (await r.auth.authenticate_token(a)).user.name == "alice"
    with pytest.raises(Exception):
        await r.auth.authenticate_token("not-a-token")


async def test_a_permission_removed_from_a_group_a_user_moved_out_of_it_and_a_deleted_group_act_at_once():
    r = await rig()
    token = await session_for(r, r.alice)
    assert "jobs:read" in (await r.auth.authenticate_token(token)).permissions
    await r.groups.update_group("ops", permissions=["logs:read"])
    ctx = await r.auth.authenticate_token(token)
    assert "jobs:read" not in ctx.permissions and "logs:read" in ctx.permissions
    await r.users.update_user(r.alice.id, groups=[])
    assert (await r.auth.authenticate_token(token)).permissions == []
    await r.users.update_user(r.alice.id, groups=["ops"])
    assert "logs:read" in (await r.auth.authenticate_token(token)).permissions
    await r.groups.delete_group("ops")
    assert (await r.auth.authenticate_token(token)).permissions == []


async def test_a_session_deleted_or_a_user_disabled_or_deleted_is_refused_at_once():
    r = await rig()
    a, b, c = await session_for(r, r.alice), await session_for(r, r.bob), None
    for token in (a, b):
        await r.auth.authenticate_token(token)
    await r.sessions.delete_session(hashlib.sha256(a.encode()).hexdigest())
    with pytest.raises(Exception):
        await r.auth.authenticate_token(a)
    await r.users.update_user(r.bob.id, disabled=True)
    with pytest.raises(Exception):
        await r.auth.authenticate_token(b)
    await r.users.update_user(r.bob.id, disabled=False)
    assert (await r.auth.authenticate_token(b)).user.name == "bob"
    await r.users.delete_user(r.bob.id)
    with pytest.raises(Exception):
        await r.auth.authenticate_token(b)
    assert c is None


async def test_an_api_token_deleted_is_refused_at_once_and_an_expired_one_even_while_cached():
    r = await rig()
    raw = "qd_pat_" + "a" * 43
    h = hashlib.sha256(raw.encode()).hexdigest()
    await r.tokens.create_token(ApiToken(id="t1", user_id=r.alice.id, name="ci", token_hash=h, expires_at=int(time.time() * 1000) + 300))
    assert (await r.auth.authenticate_token(raw)).api_token.id == "t1"
    assert (await r.auth.authenticate_token(raw)).user.name == "alice"
    await asyncio.sleep(0.4)
    with pytest.raises(Exception):
        await r.auth.authenticate_token(raw)  # expired though cached
    raw2 = "qd_pat_" + "b" * 43
    await r.tokens.create_token(ApiToken(id="t2", user_id=r.alice.id, name="ci2", token_hash=hashlib.sha256(raw2.encode()).hexdigest()))
    assert (await r.auth.authenticate_token(raw2)).api_token.id == "t2"
    assert (await r.auth.authenticate_token(raw2)).api_token.id == "t2"
    await r.tokens.delete_token("t2")
    with pytest.raises(Exception):
        await r.auth.authenticate_token(raw2)


async def test_an_expired_session_is_refused_even_while_its_principal_is_cached():
    r = await rig()
    token = await session_for(r, r.alice)
    await r.auth.authenticate_token(token)
    r.auth.options.session_timeout_ms = 1
    await asyncio.sleep(0.05)
    with pytest.raises(Exception):
        await r.auth.authenticate_token(token)


async def test_many_requests_of_one_session_write_last_activity_at_most_once_per_interval():
    r = await rig()
    token = await session_for(r, r.alice)
    writes = Counting(r.sessions, ["update_last_activity"])
    for _ in range(20):
        await r.auth.authenticate_token(token)
    assert writes.calls["update_last_activity"] <= 1


async def test_the_entry_holds_no_password_hash_or_token_hash_and_nothing_of_a_principal_is_written_to_the_mounted_store():
    r = await rig()
    sets: list[str] = []
    store: MemoryCacheStore = r.cli.cache.store
    original = store.set

    async def spy(key, entry):
        sets.append(key)
        await original(key, entry)

    store.set = spy  # type: ignore[method-assign]
    token = await session_for(r, r.alice)
    await r.auth.authenticate_token(token)
    assert sets == []
    h = hashlib.sha256(token.encode()).hexdigest()
    entry = await r.cli.cache.local.entry(f"users:principal:{h}")
    assert h not in entry["value"] and "password_hash" not in entry["value"] and "salt" not in entry["value"] and "tokenHash" not in entry["value"] and "token_hash" not in entry["value"]


async def test_a_request_that_is_resolving_while_its_session_is_kicked_does_not_put_the_principal_back():
    r = await rig()
    token = await session_for(r, r.alice)
    h = hashlib.sha256(token.encode()).hexdigest()
    gate = asyncio.Event()
    read_started = asyncio.Event()
    original = r.groups.get_group

    async def slow(name):
        read_started.set()
        await gate.wait()
        return await original(name)

    r.groups.get_group = slow  # type: ignore[method-assign]
    pending = asyncio.ensure_future(r.auth.authenticate_token(token))
    await read_started.wait()
    # the session is kicked while the request is resolving
    await r.sessions.delete_session(h)
    gate.set()
    ctx = await pending
    assert ctx.user.name == "alice"
    assert await r.cli.cache.local.entry(f"users:principal:{h}") is None
    r.groups.get_group = original  # type: ignore[method-assign]
    with pytest.raises(Exception):
        await r.auth.authenticate_token(token)


async def test_a_handler_sees_an_identical_auth_on_the_first_stores_and_the_second_cache_request():
    r = await rig()
    token = await session_for(r, r.alice)
    first = await r.auth.authenticate_token(token)
    second = await r.auth.authenticate_token(token)
    assert second.user == first.user and second.groups == first.groups and second.permissions == first.permissions
    assert second.session.id == first.session.id and second.session.token_hash == first.session.token_hash == hashlib.sha256(token.encode()).hexdigest()
    assert second.token == token


async def test_a_principal_that_cannot_be_written_as_json_is_answered_uncached_never_an_error():
    r = await rig()
    token = await session_for(r, r.alice)
    original = r.auth._principal_dict
    r.auth._principal_dict = lambda ctx: {**original(ctx), "extra": object()}  # type: ignore[method-assign]
    first = await r.auth.authenticate_token(token)
    second = await r.auth.authenticate_token(token)
    assert first.user.name == second.user.name == "alice"
