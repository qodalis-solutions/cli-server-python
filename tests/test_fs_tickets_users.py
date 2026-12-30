"""Download tickets against the real users plugin (sign-in, sessions, API tokens), not a stub; ported from the Node server's
``src/__tests__/fs-tickets-users.test.ts`` (the three cases, in order), plus the API token cases of the contract (a ticket ends
with the token that minted it)."""

from __future__ import annotations

from fastapi.testclient import TestClient

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server_filesystem.providers.in_memory_provider import InMemoryFileStorageProvider

from .command_helpers import ROOT_PASS, V1, login, protect

FS = "/api/qd/fs"


def _start(client_cb) -> None:
    provider = InMemoryFileStorageProvider()
    result = create_qd_server(QdServerOptions(configure=lambda b: b.set_file_storage_provider(provider)))
    protect(result)
    with TestClient(result.app) as client:
        token = login(client, "root", ROOT_PASS)
        auth = {"Authorization": f"Bearer {token}"}
        client.portal.call(provider.write_file, "/a.txt", "alpha")
        client.portal.call(provider.write_file, "/b.pdf", "%PDF-1.4")

        def mint(headers: dict[str, str] = auth) -> str:
            res = client.post(f"{FS}/ticket", headers=headers)
            assert res.status_code == 200, res.text
            return res.json()["ticket"]

        client_cb(client, auth, mint)


def test_a_ticket_minted_by_a_signed_in_user_downloads_without_a_session_the_path_is_checked_on_every_use() -> None:
    def case(client: TestClient, auth, mint) -> None:
        ticket = mint()
        inline = client.get(f"{FS}/download?path=/a.txt&inline=1&ticket={ticket}")
        assert inline.status_code == 200
        assert inline.text == "alpha"
        assert inline.headers["content-disposition"] == "inline"
        assert inline.headers["cache-control"] == "private, max-age=300"
        # reusable, and a different path works with the same ticket (the ticket is not bound to a path)
        other = client.get(f"{FS}/download?path=/b.pdf&attachment=1&ticket={ticket}")
        assert other.status_code == 200
        assert other.headers["content-disposition"].startswith('attachment; filename="b.pdf"')
        assert other.headers["referrer-policy"] == "no-referrer"
        # wrong paths: missing file, outside the storage
        assert client.get(f"{FS}/download?path=/nope.txt&inline=1&ticket={ticket}").status_code == 404
        outside = client.get(f"{FS}/download?path=/../../etc/passwd&inline=1&ticket={ticket}")
        assert outside.status_code >= 400
        # without a session and without a ticket
        assert client.get(f"{FS}/download?path=/a.txt&inline=1").status_code == 401

    _start(case)


def test_needs_exactly_one_of_inline_or_attachment_before_any_file_access_and_works_only_on_download() -> None:
    def case(client: TestClient, auth, mint) -> None:
        ticket = mint()
        for q in ["", "&inline=0", "&inline=1&attachment=1"]:
            res = client.get(f"{FS}/download?path=/a.txt{q}&ticket={ticket}")
            assert res.status_code == 400, q
            assert res.json()["code"] == "invalid_request", q
        # even for a missing file the answer is 400, not 404: no file access happened
        assert client.get(f"{FS}/download?path=/missing&ticket={ticket}").status_code == 400
        for url in [f"{FS}/stat?path=/a.txt&inline=1&ticket={ticket}", f"{FS}/cat?path=/a.txt&attachment=1&ticket={ticket}"]:
            assert client.get(url).status_code == 401, url

    _start(case)


def test_an_unknown_ticket_is_401_invalid_ticket_and_a_ticket_ends_with_the_session_that_minted_it() -> None:
    def case(client: TestClient, auth, mint) -> None:
        bad = client.get(f"{FS}/download?path=/a.txt&inline=1&ticket={'0' * 64}")
        assert bad.status_code == 401
        assert bad.json()["code"] == "invalid_ticket"
        ticket = mint()
        assert client.get(f"{FS}/download?path=/a.txt&inline=1&ticket={ticket}").status_code == 200
        assert client.delete(f"{V1}/sessions/current", headers=auth).status_code < 300
        after = client.get(f"{FS}/download?path=/a.txt&inline=1&ticket={ticket}")
        assert after.status_code == 401
        assert after.json()["code"] == "invalid_ticket"

    _start(case)


def test_a_ticket_minted_with_an_api_token_ends_when_the_token_is_revoked() -> None:
    def case(client: TestClient, auth, mint) -> None:
        created = client.post(f"{V1}/tokens", headers=auth, json={"name": "ci", "expiresInDays": 1})
        assert created.status_code == 201, created.text
        api = {"Authorization": f"Bearer {created.json()['token']}"}
        ticket = mint(api)
        assert client.get(f"{FS}/download?path=/a.txt&inline=1&ticket={ticket}").status_code == 200
        revoked = client.delete(f"{V1}/tokens/{created.json()['apiToken']['id']}", headers=auth)
        assert revoked.status_code < 300, revoked.text
        after = client.get(f"{FS}/download?path=/a.txt&inline=1&ticket={ticket}")
        assert after.status_code == 401
        assert after.json()["code"] == "invalid_ticket"

    _start(case)
