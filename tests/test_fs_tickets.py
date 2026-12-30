"""Download tickets of the filesystem API (cases ``ticket-1`` ... ``ticket-9`` of the Node server's
``plugins/filesystem/CONTRACT.md``, ported from ``src/__tests__/fs-tickets.test.ts``).

The Node test drives a stub sign-in provider; here the real users plugin is the provider (one user ``ann`` who holds ``files:read``;
the permissions change by updating her group, the session ends with ``DELETE /sessions/current``) and the clock of
``DownloadTickets`` is replaced by a fake one (``result.download_tickets._now``)."""

from __future__ import annotations

import re

from fastapi.testclient import TestClient

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server_filesystem.providers.in_memory_provider import InMemoryFileStorageProvider

from .command_helpers import V1, add_users, protect

URL = "/api/qd/fs/download?path=/pic.txt&inline=1"
HEX64 = re.compile(r"^[0-9a-f]{64}$")


class Rig:
    def __init__(self, client: TestClient, result, provider, tokens: dict[str, str]) -> None:
        self.client = client
        self.result = result
        self.provider = provider
        self.tokens = tokens
        self.clock = [1_700_000_000_000.0]
        if result.download_tickets is not None:
            result.download_tickets._now = lambda: self.clock[0]

    @property
    def ann(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.tokens['ann']}"}

    @property
    def root(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.tokens['root']}"}

    def write(self, path: str, content: str) -> None:
        self.client.portal.call(self.provider.write_file, path, content)

    def mkdir(self, path: str) -> None:
        self.client.portal.call(self.provider.mkdir, path, True)

    def issue(self) -> str:
        res = self.client.post("/api/qd/fs/ticket", headers=self.ann)
        assert res.status_code == 200, res.text
        return res.json()["ticket"]

    def permissions(self, *permissions: str) -> None:
        res = self.client.put(f"{V1}/groups/anns", headers=self.root, json={"permissions": list(permissions)})
        assert res.status_code == 200, res.text

    def advance(self, ms: float) -> None:
        self.clock[0] += ms


def _make(protected: bool = True):
    provider = InMemoryFileStorageProvider()
    result = create_qd_server(QdServerOptions(configure=lambda b: b.set_file_storage_provider(provider)))
    if protected:
        protect(result)
    return result, provider


def _rig(protected: bool = True):
    result, provider = _make(protected)
    with TestClient(result.app) as client:
        tokens = add_users(client, {"ann": ["files:read"]}) if protected else {}
        yield Rig(client, result, provider, tokens)


def _with_rig(test, protected: bool = True) -> None:
    for s in _rig(protected):
        test(s)


def test_ticket_1_post_ticket_answers_ticket_and_expires_in_and_needs_read_permission_and_sign_in() -> None:
    def case(s: Rig) -> None:
        res = s.client.post("/api/qd/fs/ticket", headers=s.ann)
        assert res.status_code == 200
        assert HEX64.match(res.json()["ticket"])
        assert res.json()["expiresIn"] == 300
        assert s.issue() != res.json()["ticket"]
        assert s.client.post("/api/qd/fs/ticket").status_code == 401
        s.permissions("files:write")
        assert s.client.post("/api/qd/fs/ticket", headers=s.ann).status_code == 403

    _with_rig(case)


def test_ticket_2_the_ticket_opens_download_inline_without_sign_in_with_the_sandbox_headers_and_is_reusable() -> None:
    def case(s: Rig) -> None:
        s.write("/pic.txt", "hello")
        ticket = s.issue()
        for _ in range(3):
            res = s.client.get(f"{URL}&ticket={ticket}")
            assert res.status_code == 200
            assert res.text == "hello"
            assert res.headers["content-disposition"] == "inline"
            assert res.headers["content-security-policy"] == "default-src 'none'; style-src 'unsafe-inline'; sandbox"
            assert res.headers["x-content-type-options"] == "nosniff"
            assert res.headers["cache-control"] == "private, max-age=300"
            assert res.headers["referrer-policy"] == "no-referrer"
        # a normal sign-in download carries neither
        plain = s.client.get(URL, headers=s.ann)
        assert plain.status_code == 200
        assert "cache-control" not in plain.headers
        assert "referrer-policy" not in plain.headers

    _with_rig(case)


def test_ticket_3_a_wrong_malformed_or_empty_ticket_is_401_invalid_ticket() -> None:
    def case(s: Rig) -> None:
        s.write("/pic.txt", "x")
        for t in ["nope", "a" * 64, "a" * 300]:
            res = s.client.get(f"{URL}&ticket={t}")
            assert res.status_code == 401, t
            assert res.json()["code"] == "invalid_ticket"
        # empty: no ticket at all, so the normal sign-in applies
        assert s.client.get(f"{URL}&ticket=").status_code == 401

    _with_rig(case)


def test_ticket_4_the_ticket_expires_after_300_s_fake_clock() -> None:
    def case(s: Rig) -> None:
        s.write("/pic.txt", "x")
        ticket = s.issue()
        s.advance(299_000)
        assert s.client.get(f"{URL}&ticket={ticket}").status_code == 200
        s.advance(2_000)
        res = s.client.get(f"{URL}&ticket={ticket}")
        assert res.status_code == 401
        assert res.json()["code"] == "invalid_ticket"

    _with_rig(case)


def test_ticket_5_a_ticket_on_any_other_route_or_method_is_ignored_and_download_needs_exactly_one_of_inline_attachment() -> None:
    def case(s: Rig) -> None:
        s.write("/pic.txt", "x")
        ticket = s.issue()
        for url in [
            f"/api/qd/fs/stat?path=/pic.txt&inline=1&ticket={ticket}",
            f"/api/qd/fs/ls?path=/&ticket={ticket}",
            f"/api/qd/fs/cat?path=/pic.txt&inline=1&ticket={ticket}",
        ]:
            res = s.client.get(url)
            assert res.status_code == 401, url
            assert "code" not in res.json(), url
        assert s.client.post(f"/api/qd/fs/ticket?inline=1&ticket={ticket}").status_code == 401
        for q in ["", "&inline=0", "&inline=1&attachment=1"]:
            res = s.client.get(f"/api/qd/fs/download?path=/pic.txt{q}&ticket={ticket}")
            assert res.status_code == 400, q
            assert res.json()["code"] == "invalid_request", q

    _with_rig(case)


def test_ticket_5b_attachment_with_a_ticket_forces_content_disposition_attachment_without_the_inline_headers() -> None:
    def case(s: Rig) -> None:
        s.write("/pic.txt", "hello")
        ticket = s.issue()
        res = s.client.get(f"/api/qd/fs/download?path=/pic.txt&attachment=1&ticket={ticket}")
        assert res.status_code == 200
        assert res.text == "hello"
        assert res.headers["content-disposition"] == 'attachment; filename="pic.txt"'
        assert "content-security-policy" not in res.headers
        assert res.headers["cache-control"] == "private, max-age=300"
        assert res.headers["referrer-policy"] == "no-referrer"

    _with_rig(case)


def test_ticket_6_the_read_permission_is_rechecked_on_every_request() -> None:
    def case(s: Rig) -> None:
        s.write("/pic.txt", "x")
        ticket = s.issue()
        assert s.client.get(f"{URL}&ticket={ticket}").status_code == 200
        s.permissions()
        assert s.client.get(f"{URL}&ticket={ticket}").status_code == 403

    _with_rig(case)


def test_ticket_7_an_ended_session_or_a_disabled_user_ends_its_tickets() -> None:
    def case(s: Rig) -> None:
        s.write("/pic.txt", "x")
        ticket = s.issue()
        # the session ends
        assert s.client.delete(f"{V1}/sessions/current", headers=s.ann).status_code < 300
        res = s.client.get(f"{URL}&ticket={ticket}")
        assert res.status_code == 401
        assert res.json()["code"] == "invalid_ticket"

    _with_rig(case)


def test_ticket_7b_a_disabled_user_ends_its_tickets() -> None:
    def case(s: Rig) -> None:
        s.write("/pic.txt", "x")
        ticket = s.issue()
        assert s.client.get(f"{URL}&ticket={ticket}").status_code == 200
        res = s.client.put(f"{V1}/users/ann", headers=s.root, json={"disabled": True})
        assert res.status_code == 200, res.text
        res = s.client.get(f"{URL}&ticket={ticket}")
        assert res.status_code == 401
        assert res.json()["code"] == "invalid_ticket"

    _with_rig(case)


def test_ticket_8_a_range_request_with_a_ticket_is_206_and_the_path_is_still_validated() -> None:
    def case(s: Rig) -> None:
        s.write("/pic.txt", "0123456789")
        s.mkdir("/d")
        ticket = s.issue()
        r = s.client.get(f"{URL}&ticket={ticket}", headers={"Range": "bytes=2-4"})
        assert r.status_code == 206
        assert r.headers["content-range"] == "bytes 2-4/10"
        assert r.text == "234"
        assert r.headers["cache-control"] == "private, max-age=300"
        assert s.client.get(f"/api/qd/fs/download?path=/missing&inline=1&ticket={ticket}").status_code == 404
        d = s.client.get(f"/api/qd/fs/download?path=/d&inline=1&ticket={ticket}")
        assert d.status_code == 400
        assert "cache-control" not in d.headers

    _with_rig(case)


def test_ticket_9_an_unprotected_server_has_the_route_and_the_ticket_is_simply_accepted() -> None:
    def case(s: Rig) -> None:
        s.write("/pic.txt", "x")
        res = s.client.post("/api/qd/fs/ticket")
        assert res.status_code == 200
        assert HEX64.match(res.json()["ticket"])
        assert res.json()["expiresIn"] == 300
        dl = s.client.get(f"{URL}&ticket={res.json()['ticket']}")
        assert dl.status_code == 200
        assert dl.headers["cache-control"] == "private, max-age=300"

    _with_rig(case, protected=False)
