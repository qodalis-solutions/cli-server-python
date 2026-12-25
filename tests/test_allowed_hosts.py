"""Hosts and origins (contract 21.2): a server without sign-in answers only the hosts it knows; DNS rebinding is not "same origin"."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketDenialResponse

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli.hosts import hostname_of, is_loopback_or_ip_host, parse_allowed_hosts
from qodalis_cli_users import CliUsersBuilder

V1 = "/api/v1/qcli"


@pytest.fixture(autouse=True)
def no_listed_hosts(monkeypatch):
    # The suite lists ``testserver`` for every server (tests/conftest.py); these tests name their own hosts
    monkeypatch.delenv("QCLI_ALLOWED_HOSTS", raising=False)


def status_of(client: TestClient, host: str) -> int:
    return client.get(f"{V1}/version", headers={"host": host}).status_code


def upgrade(client: TestClient, path: str, headers: dict[str, str]) -> int:
    """101 when the socket opens, else the HTTP status it is refused with."""
    try:
        with client.websocket_connect(path, headers=headers):
            return 101
    except WebSocketDenialResponse as err:
        return err.status_code
    except Exception as err:  # noqa: BLE001 - a close before the handshake is a refusal too
        return getattr(err, "code", 0) or 403


def test_host_names_parse_and_classify():
    assert hostname_of("Example.COM:8080") == "example.com"
    assert hostname_of("https://app.example.com/x") == "app.example.com"
    assert hostname_of("[::1]:8047") == "::1"
    assert all(is_loopback_or_ip_host(h) for h in ["localhost", "a.localhost", "127.0.0.1", "10.1.2.3", "::1"])
    assert not any(is_loopback_or_ip_host(h) for h in ["example.com", "localhost.evil.example", "xlocalhost"])
    assert parse_allowed_hosts(["A.example.com:80"], "b.example.com, *.c.example.com") == ["a.example.com", "b.example.com", "*.c.example.com"]


class TestAServerWithoutSignIn:
    def test_refuses_a_domain_host_with_403_host_not_allowed_and_loopback_names_and_ip_literals_pass(self):
        cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True))
        with TestClient(cli.app) as client:
            refused = client.get(f"{V1}/version", headers={"host": "evil.example:8047"})
            assert refused.status_code == 403 and refused.json()["code"] == "host_not_allowed"
            for host in ["localhost:8047", "app.localhost", "127.0.0.1:8047", "10.0.0.5", "[::1]:8047"]:
                assert status_of(client, host) == 200, host

    def test_the_option_the_environment_and_the_host_of_an_allowed_origin_admit_a_name(self, monkeypatch):
        monkeypatch.setenv("QCLI_ALLOWED_HOSTS", "env.example, *.wild.example")
        cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True, allowed_hosts=["opt.example"], allowed_origins=["https://origin.example"]))
        with TestClient(cli.app) as client:
            for host in ["opt.example", "env.example:80", "a.wild.example", "ORIGIN.example"]:
                assert status_of(client, host) == 200, host
            for host in ["wild.example", "x.evil.example", "opt.example.evil"]:
                assert status_of(client, host) == 403, host

    def test_a_star_accepts_every_name(self):
        cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True, allowed_hosts=["*"]))
        with TestClient(cli.app) as client:
            assert status_of(client, "anything.example") == 200

    def test_a_dns_rebinding_page_is_not_same_origin(self):
        cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True))
        with TestClient(cli.app) as client:
            assert upgrade(client, "/ws/v2/qcli/events", {"host": "evil.example:80", "origin": "http://evil.example:80"}) == 403
            assert upgrade(client, "/ws/v2/qcli/events", {"host": "evil.example:80"}) == 403
            assert upgrade(client, "/ws/v2/qcli/events", {"host": "127.0.0.1:80"}) == 101
            assert upgrade(client, "/ws/v2/qcli/events", {"host": "127.0.0.1:80", "origin": "http://127.0.0.1:80"}) == 101
            assert upgrade(client, "/ws/v2/qcli/events", {"host": "localhost:80", "origin": "http://localhost:80"}) == 101

    def test_the_origin_of_a_listed_host_is_own_origin_and_an_unlisted_one_that_matches_the_host_header_is_not(self):
        cli = create_cli_server(CliServerOptions(allow_anonymous_admin=True, allowed_hosts=["console.example"]))
        with TestClient(cli.app) as client:
            assert upgrade(client, "/ws/v2/qcli/events", {"host": "console.example:80", "origin": "http://console.example:80"}) == 101
            assert upgrade(client, "/ws/v2/qcli/events", {"host": "other.example:80", "origin": "http://other.example:80"}) == 403


def test_a_server_with_sign_in_is_not_affected():
    cli = create_cli_server()
    cli.mount_plugin(CliUsersBuilder().set_default_admin_password("rootpass1").set_rate_limit(10_000).build())
    with TestClient(cli.app) as client:
        assert status_of(client, "evil.example") != 403


def test_with_trust_proxy_both_the_host_and_the_forwarded_host_must_be_allowed_a_page_cannot_name_an_allowed_host_in_a_header_contract_23():
    from qodalis_cli.services.cli_shell_session_manager import CliShellOptions

    cli = create_cli_server(CliServerOptions(allowed_hosts=["app.example"], shell=CliShellOptions(trust_proxy=True)))
    with TestClient(cli.app) as c:
        def get(host: str, forwarded: str | None = None) -> int:
            headers = {"host": host, **({"x-forwarded-host": forwarded} if forwarded else {})}
            return c.get(f"{V1}/version", headers=headers).status_code

        assert get("app.example") == 200 and get("app.example", "app.example") == 200
        # a rebinding page that sets the header itself: its own Host is not allowed
        assert get("evil.example", "localhost") == 403 and get("evil.example", "app.example") == 403
        # a proxy that forwards an unknown name is refused too
        assert get("app.example", "evil.example") == 403
