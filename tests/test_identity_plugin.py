"""Identity plugin wiring: the plugin entries (users, identity, identity-github added with ``builder.add_plugin``), a provider added
after the plugin was mounted, guard-only and external-auth modes (no routes), the ``identity`` terminal command, the store contract
and the pyproject blocks following the entries (ported from ``identity-plugin.test.ts``)."""

from __future__ import annotations

import logging
import os
import tomllib
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_identity import CliIdentityBuilder, IdentityLinkConflictError, InMemoryIdentityStore
from qodalis_cli_identity import plugin as identity_entry
from qodalis_cli_identity_github import github_identity_provider
from qodalis_cli_identity_github import plugin as github_entry
from qodalis_cli_users import CliUsersBuilder
from qodalis_cli_users import plugin as users_entry

from .command_helpers import run_command
from .identity_helpers import IDENTITY, ROOT_PASS, FakeGitHub, FakeProfile, Harness, StubProvider, email, link

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OCTOCAT = FakeProfile(583231, "octocat", emails=[email("octo@example.com")])


@pytest.fixture()
def make():
    made: list[Harness] = []

    def build(**o):
        h = Harness(**o)
        made.append(h)
        return h

    yield build
    for h in made:
        h.close()


def states(result: Any) -> list[tuple[str, str]]:
    return [(s.name, s.status) for s in result.server_plugins.states()]


class TestPluginEntries:
    def test_users_identity_and_identity_github_load_in_that_order_and_the_providers_routes_are_public_on_the_protected_server(self, tmp_path):
        fake = FakeGitHub()

        def configure(b: Any) -> None:
            b.add_plugin(users_entry, {"defaultAdminPassword": ROOT_PASS})
            b.add_plugin(identity_entry, {"secret": "entry-secret", "signUp": True})
            b.add_plugin(github_entry, {"clientId": "client-id", "clientSecret": "client-secret", "base_url": "https://github.test", "api_url": "https://api.github.test",
                                        "http_client": fake.client})

        cli = create_cli_server(CliServerOptions(data_dir=str(tmp_path / "data"), allow_anonymous_admin=True, configure=configure))
        with TestClient(cli.app) as client:
            assert states(cli) == [("users", "loaded"), ("identity", "loaded"), ("identity-github", "loaded")]
            assert client.get(f"{IDENTITY}/providers").json() == {"providers": [{"id": "github", "title": "GitHub", "icon": "github"}], "signUp": True, "password": True}
            # the provider loaded after identity was mounted: its start is public all the same
            start = client.get(f"{IDENTITY}/github/start", follow_redirects=False)
            assert start.status_code == 302 and start.headers["location"].startswith("https://github.test/login/oauth/authorize?")
            assert client.get(f"{IDENTITY}/github/callback?state=x", follow_redirects=False).status_code == 302
            # while everything else of the plugin needs a sign-in
            assert client.get(f"{IDENTITY}/links").status_code == 401
            assert client.get(f"{IDENTITY}/other/start", follow_redirects=False).status_code == 401
            assert cli.builder.config_registry.has("identity") and cli.builder.config_registry.has("identity-github")
            st = {s.name: s.to_dict() for s in cli.server_plugins.states()}
            assert st["identity"]["package"] == "qodalis-cli-server-plugin-identity" and "users" in st["identity"]["requires"]
            assert st["identity"]["provides"] == ["identity"]
            assert st["identity-github"]["package"] == "qodalis-cli-server-plugin-identity-github"

    def test_identity_without_the_users_plugin_does_not_load(self, tmp_path):
        cli = create_cli_server(CliServerOptions(data_dir=str(tmp_path / "data"), allow_anonymous_admin=True, configure=lambda b: b.add_plugin(identity_entry)))
        with TestClient(cli.app):
            assert dict(states(cli))["identity"] != "loaded"

    def test_the_environment_and_option_names(self, tmp_path, monkeypatch):
        monkeypatch.setenv("QCLI_IDENTITY_PUBLIC_URL", "https://plugins.example.com")
        monkeypatch.setenv("QCLI_IDENTITY_SECRET", "env-secret")
        monkeypatch.setenv("QCLI_IDENTITY_RETURN_ORIGINS", "https://a.example.com, https://b.example.com")
        fake = FakeGitHub()

        def configure(b: Any) -> None:
            b.add_plugin(users_entry, {"defaultAdminPassword": ROOT_PASS})
            b.add_plugin(identity_entry)
            b.add_plugin(github_entry, {"clientId": "client-id", "clientSecret": "client-secret", "http_client": fake.client})

        cli = create_cli_server(CliServerOptions(data_dir=str(tmp_path / "data"), allow_anonymous_admin=True, configure=configure))
        with TestClient(cli.app) as client:
            res = client.get(f"{IDENTITY}/github/start?returnTo=https%3A%2F%2Fb.example.com%2Fx", follow_redirects=False)
            assert res.status_code == 302 and res.headers["set-cookie"].endswith("; Secure")
            assert "redirect_uri=https%3A%2F%2Fplugins.example.com%2Fapi%2Fv1%2Fqcli%2Fidentity%2Fgithub%2Fcallback" in res.headers["location"]
            assert client.get(f"{IDENTITY}/github/start?returnTo=https%3A%2F%2Fevil.example.com%2Fx", follow_redirects=False).status_code == 400

    def test_the_pyproject_blocks_follow_the_entries(self):
        versions = set()
        for directory, entry, module in (("identity", identity_entry, "qodalis_cli_identity"), ("identity-github", github_entry, "qodalis_cli_identity_github")):
            with open(os.path.join(ROOT, "plugins", directory, "pyproject.toml"), "rb") as f:
                project = tomllib.load(f)["project"]
            assert project["name"] == entry.plugin.package
            assert project["entry-points"]["qodalis_cli.plugins"] == {entry.plugin.id: f"{module}.plugin:create_plugin"}
            versions.add(project["version"])
        with open(os.path.join(ROOT, "plugins", "users", "pyproject.toml"), "rb") as f:
            assert versions == {tomllib.load(f)["project"]["version"]}


class TestAProviderAddedAfterThePluginWasMounted:
    def test_opens_its_start_and_callback_routes_through_the_server(self, make):
        h = make(github=False)
        assert h.begin().res.status_code == 401
        h.identity.add_provider(github_identity_provider("client-id", "client-secret", base_url="https://github.test", api_url="https://api.github.test", http_client=h.fake.client))
        assert h.begin().res.status_code == 302
        assert h.callback(None, "?state=x").status_code == 302
        assert len(h.get(f"{IDENTITY}/providers").json()["providers"]) == 1
        assert h.get(f"{IDENTITY}/github/start/extra").status_code in (401, 404)

    def test_refuses_an_invalid_provider_id_and_a_second_provider_with_the_same_id(self):
        users = CliUsersBuilder().build()
        identity = CliIdentityBuilder().build(users)
        with pytest.raises(ValueError, match="invalid provider id"):
            identity.add_provider(StubProvider("Bad Id"))
        identity.add_provider(StubProvider("acme"))
        with pytest.raises(ValueError, match="already registered"):
            identity.add_provider(StubProvider("acme"))
        identity.dispose()

    def test_a_provider_added_before_mounting_is_opened_at_the_mount(self):
        users = CliUsersBuilder().build()
        identity = CliIdentityBuilder().add_provider(StubProvider("acme")).build(users)
        assert identity.public_routes == [f"{IDENTITY}/providers", f"{IDENTITY}/acme/start", f"{IDENTITY}/acme/callback"]
        server = create_cli_server(CliServerOptions())
        server.mount_plugin(users)
        server.mount_plugin(identity)
        assert all(r in server.public_cli_routes for r in identity.public_routes)
        identity.add_provider(StubProvider("late"))
        assert f"{IDENTITY}/late/callback" in server.public_cli_routes


class TestModesWhereTheHostOwnsSignIn:
    @pytest.mark.parametrize("name", ["guard-only", "external-auth"])
    def test_no_routes_no_command_one_warning(self, name, caplog):
        builder = CliUsersBuilder()
        if name == "guard-only":
            builder.set_guard_only()
        else:
            async def adapter(request):
                return None

            builder.set_auth_adapter(adapter)
        users = builder.build()
        with caplog.at_level(logging.WARNING, logger="qcli.plugin.identity"):
            identity = CliIdentityBuilder().add_provider(StubProvider("acme")).build(users)
        assert identity.active is False and identity.public_routes == [] and identity.module is None
        assert len([r for r in caplog.records if r.getMessage().startswith("[identity]")]) == 1
        app = FastAPI()
        app.include_router(identity.router, prefix=identity.prefix)
        client = TestClient(app)
        assert client.get(f"{IDENTITY}/providers").status_code == 404
        assert client.get(f"{IDENTITY}/acme/start").status_code == 404
        # nothing registered a sign-in policy on the users plugin, and a provider added later opens nothing
        assert users.auth_service.sign_in_policy is None
        identity.add_provider(StubProvider("later"))
        assert identity.public_routes == []
        identity.dispose()


class TestTheTerminalCommand:
    def test_providers_links_and_unlink_for_yourself_and_with_the_permissions_for_others(self, make):
        h = make(sign_up=True, extra_providers=[StubProvider("acme", configured=False)])
        h.add_user("mona")
        mona = h.login_as("mona")
        mona_id = h.user("mona").id
        h.run(h.store.add, link("l1", mona_id, "github", "1", "monagh"))

        providers = run_command(h.client, h.cli, "identity providers", mona)
        assert providers.status == 200
        assert "github | GitHub | yes | yes" in providers.plain and "acme | Acme | no | yes" in providers.plain
        assert "github | GitHub | yes | yes" in run_command(h.client, h.cli, "identity", mona).plain

        links = run_command(h.client, h.cli, "identity links", mona)
        assert "monagh" in links.plain and "Password: set" in links.plain and "User: mona" in links.plain
        # someone else's links need users:read
        assert "forbidden: missing permission users:read" in run_command(h.client, h.cli, "identity links --user root", mona).plain
        h.add_user("lisa")
        assert "monagh" in run_command(h.client, h.cli, "identity links --user mona", h.root).plain
        assert "No linked accounts." in run_command(h.client, h.cli, "identity links --user lisa", h.root).plain
        assert "user not found: nobody" in run_command(h.client, h.cli, "identity links --user nobody", h.root).plain

        assert "name the provider" in run_command(h.client, h.cli, "identity unlink", mona).plain
        assert "not linked" in run_command(h.client, h.cli, "identity unlink acme", mona).plain
        assert "forbidden: missing permission users:update" in run_command(h.client, h.cli, "identity unlink github --user lisa", mona).plain
        done = run_command(h.client, h.cli, "identity unlink github", mona)
        assert "Unlinked github from mona." in done.plain and done.exit_code in (0, None)
        assert h.run(h.store.count_for_user, mona_id) == 0

    def test_refuses_the_last_way_to_sign_in_for_yourself_and_lets_an_administrator_remove_it(self, make):
        h = make(sign_up=True)
        token = h.token_of(h.sign_in(OCTOCAT).location)
        refused = run_command(h.client, h.cli, "identity unlink github", token)
        assert "only way to sign in" in refused.plain and refused.exit_code == 1
        admin = run_command(h.client, h.cli, "identity unlink github --user octocat", h.root)
        assert "Unlinked github from octocat." in admin.plain

    def test_a_server_without_sign_in_needs_user(self):
        users = CliUsersBuilder().build()
        # (the executor of a server without the users plugin runs commands without a caller)
        cli = create_cli_server(CliServerOptions())
        identity = CliIdentityBuilder().build(users)
        cli.mount_plugin(identity)
        with TestClient(cli.app) as client:
            res = run_command(client, cli, "identity links")
            assert "sign in first, or name a user with --user" in res.plain


class TestTheInMemoryStore:
    def test_keeps_the_store_contract(self):
        import asyncio

        asyncio.run(store_contract(InMemoryIdentityStore(), ("u-a", "u-b")))

    def test_remove_all_for_user(self):
        import asyncio

        async def go():
            store = InMemoryIdentityStore()
            await store.add(link("1", "a", "github", "1"))
            await store.remove_all_for_user("a")
            assert await store.count_for_user("a") == 0

        asyncio.run(go())


async def store_contract(store: Any, users: tuple[str, str]) -> None:
    """The contract every ``ICliIdentityStore`` keeps."""
    a, b = users
    first = "11111111-1111-4111-8111-111111111111"
    await store.add(link(first, a, "github", "1", "1-login", 10, 10))
    await store.add(link("22222222-2222-4222-8222-222222222222", a, "gitlab", "7", "7-login", 10, 10))
    with pytest.raises(IdentityLinkConflictError):
        await store.add(link("33333333-3333-4333-8333-333333333333", b, "github", "1", "x", 10, 10))
    with pytest.raises(IdentityLinkConflictError):
        await store.add(link("44444444-4444-4444-8444-444444444444", a, "github", "2", "x", 10, 10))
    found = await store.find("github", "1")
    assert (found.user_id, found.login, found.created_at) == (a, "1-login", 10)
    assert await store.find("github", "2") is None
    assert sorted(l.provider for l in await store.list_for_user(a)) == ["github", "gitlab"]
    assert await store.count_for_user(a) == 2 and await store.count_for_user(b) == 0
    # touch keeps what it is not given
    await store.touch(first, None, "e@x.io", 99)
    found = await store.find("github", "1")
    assert (found.login, found.email, found.last_used_at) == ("1-login", "e@x.io", 99)
    await store.touch(first, "new", None, 100)
    found = await store.find("github", "1")
    assert (found.login, found.email, found.last_used_at) == ("new", "e@x.io", 100)
    assert await store.remove(a, "github") is True
    assert await store.remove(a, "github") is False
    assert await store.count_for_user(a) == 1
