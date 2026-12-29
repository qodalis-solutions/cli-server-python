"""The HashiCorp Vault backend (spec 1b.8) against a fake Vault: KV v2 and v1, nested folders, versions, token and AppRole auth with renewal, and every way
the server fails.  Ported from cli-server-node ``src/__tests__/secrets-hashicorp.test.ts``."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from typing import Any

import pytest
from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_secrets_hashicorp import HASHICORP_BACKEND_ID, hashicorp_setting_definitions, hashicorp_vault_backend
from qodalis_cli_server_abstractions import CliSecretBackendContext

from .fake_http import FakeHttp

TOKEN = "s.the-root-token-0001"
SECRET_ID = "approle-secret-id-9999"


class Fake:
    def __init__(self, tls: tuple[str, str] | None = None) -> None:
        self.kv2: dict[str, list[dict[str, Any]]] = {}
        self.kv1: dict[str, dict[str, Any]] = {}
        self.tokens: dict[str, float] = {TOKEN: float("inf")}
        self.now = 1_000_000.0
        self.state: dict[str, Any] = {"sealed": False, "non_json": False, "ttl": 100, "logins": 0, "namespace": None, "leak": False, "last_token": None}
        self.http = FakeHttp(self.handle, tls)

    @property
    def url(self) -> str:
        return self.http.url

    def close(self) -> None:
        self.http.close()

    def put(self, key: str, data: dict[str, Any]) -> None:
        self.kv2.setdefault(key, []).append({"data": data, "created": "2026-12-01T10:00:00.000Z"})

    def _children(self, keys: Any, key: str) -> list[str]:
        prefix = f"{key}/" if key else ""
        out = set()
        for k in keys:
            if k.startswith(prefix):
                rest = k[len(prefix):]
                out.add(f"{rest.split('/')[0]}/" if "/" in rest else rest)
        return sorted(out)

    def handle(self, method: str, path: str, query: dict[str, str], headers: dict[str, str], raw: str):
        from urllib.parse import unquote

        h = {k.lower(): v for k, v in headers.items()}
        body = json.loads(raw) if raw else {}
        st = self.state
        st["namespace"] = h.get("x-vault-namespace")
        st["last_token"] = h.get("x-vault-token")
        if st["non_json"]:
            return 200, "<html>a proxy error page</html>", "text/html"
        if path == "/v1/sys/health":
            return (503, {"initialized": True, "sealed": True}, None) if st["sealed"] else (200, {"initialized": True, "sealed": False, "version": "1.15.2"}, None)
        if path in ("/v1/auth/approle/login", "/v1/auth/corp-approle/login"):
            if body.get("role_id") != "role-1" or body.get("secret_id") != SECRET_ID:
                return 400, {"errors": [f"invalid secret id {body.get('secret_id', '')}"]}, None
            st["logins"] += 1
            token = f"s.approle-{st['logins']}"
            self.tokens[token] = self.now + st["ttl"] * 1000
            return 200, {"auth": {"client_token": token, "lease_duration": st["ttl"], "renewable": True}}, None
        token = h.get("x-vault-token")
        expires = self.tokens.get(token) if token else None
        if expires is None or expires <= self.now:
            return 403, {"errors": ["permission denied"]}, None
        if st["leak"]:
            return 500, {"errors": [f"internal error for token {token}"]}, None
        if path == "/v1/auth/token/lookup-self":
            return 200, {"data": {"ttl": 0}}, None
        listing = query.get("list") == "true"
        import re

        m2 = re.match(r"^/v1/secret/(data|metadata)/(.*)$", path)
        if m2:
            key = unquote(m2.group(2)).rstrip("/")
            if m2.group(1) == "metadata" and listing:
                kids = self._children(self.kv2.keys(), key)
                return (200, {"data": {"keys": kids}}, None) if kids else (404, {"errors": []}, None)
            versions = self.kv2.get(key)
            if m2.group(1) == "metadata":
                if not versions:
                    return 404, {"errors": []}, None
                return 200, {"data": {"current_version": len(versions), "versions": {str(i + 1): {"created_time": v["created"], "deletion_time": v["created"] if v.get("deleted") else "", "destroyed": False} for i, v in enumerate(versions)}}}, None
            if method == "POST":
                lst = self.kv2.setdefault(key, [])
                lst.append({"data": body.get("data"), "created": "2026-12-01T10:00:00.000Z"})
                return 200, {"data": {"version": len(lst)}}, None
            if method == "DELETE":
                if versions:
                    versions[-1]["deleted"] = True
                return 204, "", None
            if not versions:
                return 404, {"errors": []}, None
            wanted = int(query.get("version") or len(versions))
            version = versions[wanted - 1] if 0 < wanted <= len(versions) else None
            if not version or version.get("deleted"):
                return 404, {"data": {"metadata": {"version": wanted, "deletion_time": version["created"] if version else ""}}}, None
            return 200, {"data": {"data": version["data"], "metadata": {"version": wanted, "created_time": version["created"], "deletion_time": "", "destroyed": False}}}, None
        m1 = re.match(r"^/v1/kv1/(.*)$", path)
        if m1:
            key = unquote(m1.group(1)).rstrip("/")
            if listing:
                kids = self._children(self.kv1.keys(), key)
                return (200, {"data": {"keys": kids}}, None) if kids else (404, {"errors": []}, None)
            if method == "POST":
                self.kv1[key] = body
                return 204, "", None
            if method == "DELETE":
                self.kv1.pop(key, None)
                return 204, "", None
            return (200, {"data": self.kv1[key]}, None) if key in self.kv1 else (404, {"errors": []}, None)
        return 404, {"errors": ["unsupported path"]}, None


@pytest.fixture
def fake():
    made: list[Fake] = []

    def make(tls=None) -> Fake:
        f = Fake(tls)
        made.append(f)
        return f

    yield make
    for f in made:
        f.close()


def context(**over: Any) -> CliSecretBackendContext:
    return CliSecretBackendContext(**{"mount": "prod", "read_only": False, "timeout_ms": 2000, **over})


def connect(f: Fake, settings: dict | None = None, ctx: dict | None = None):
    s = {"address": f.url, "token": TOKEN, **(settings or {})}
    return hashicorp_vault_backend(now=lambda: f.now).connect({k: v for k, v in s.items() if v is not None}, context(**(ctx or {})))


class TestTheHashicorpVaultBackend:
    def test_describes_itself_an_id_a_form_of_settings_with_hints_what_it_can_do(self):
        backend = hashicorp_vault_backend()
        assert backend.id == HASHICORP_BACKEND_ID == "hashicorp-vault"
        assert backend.capabilities.to_dict() == {"write": True, "versions": True, "list": True}
        keys = [s.key for s in backend.settings]
        assert keys == ["address", "namespace", "mountPath", "kvVersion", "pathPrefix", "auth", "token", "roleId", "secretId", "approleMount", "caCert", "skipTlsVerify"]
        by = {s.key: s for s in backend.settings}
        assert by["token"].type == "secret" and by["secretId"].type == "secret"
        assert by["address"].validation.required is True
        assert "https://" in by["address"].placeholder
        assert (by["token"].visible_when.key, by["token"].visible_when.equals) == ("auth", "token")
        assert (by["roleId"].visible_when.key, by["roleId"].visible_when.equals) == ("auth", "approle")
        assert by["caCert"].advanced is True
        assert [s.key for s in hashicorp_setting_definitions()] == keys

    def test_refuses_settings_it_cannot_use_without_echoing_a_credential(self):
        backend = hashicorp_vault_backend()
        for settings, pattern in [({"address": "ftp://x", "token": TOKEN}, "http"), ({"address": "not a url", "token": TOKEN}, "address"), ({"address": "http://x", "auth": "token"}, "token"),
                                  ({"address": "http://x", "auth": "approle", "roleId": "r"}, "secretId"), ({"address": "http://x", "token": TOKEN, "kvVersion": "3"}, "kvVersion")]:
            with pytest.raises(Exception, match=pattern) as e:
                backend.connect(settings, context())
            assert TOKEN not in str(e.value)
        for bad in ({"address": "ftp://x", "token": TOKEN}, {"address": "http://x", "token": TOKEN, "mountPath": ""}):
            try:
                backend.connect(bad, context())
            except Exception as err:  # noqa: BLE001
                assert TOKEN not in str(err)

    async def test_health_reads_the_vault_version_a_bad_token_and_a_sealed_vault_are_told_apart(self, fake):
        f = fake()
        assert (await connect(f).health()).__dict__ == {"ok": True, "message": None, "server_version": "1.15.2"}
        denied = await connect(f, {"token": "s.wrong"}).health()
        assert denied.ok is False and ("permission denied" in denied.message or "refused" in denied.message.lower()) and "s.wrong" not in denied.message
        f.state["sealed"] = True
        sealed = await connect(f).health()
        assert sealed.ok is False and "sealed" in sealed.message.lower()

    async def test_lists_nested_folders_and_maps_each_kv_map_to_a_typed_secret_versions_and_dates_come_with_it(self, fake):
        f = fake()
        f.put("app/db", {"username": "svc", "password": "p4ss-word-1"})
        f.put("app/db", {"username": "svc", "password": "p4ss-word-2"})
        f.put("app/api-key", {"value": "k-0123456789"})
        f.put("top", {"value": "x-top-secret"})
        f.put("deep/a/b/c/d", {"n": 5, "flag": True, "nested": {"x": 1}})
        items = await connect(f).list("")
        assert sorted(i.name for i in items) == ["app/api-key", "app/db", "deep/a/b/c/d", "top"]
        by = {i.name: i for i in items}
        assert (by["app/api-key"].type, by["app/api-key"].value) == ("text", "k-0123456789")
        db = by["app/db"]
        assert (db.type, db.fields, db.version, db.created_at) == ("keyvalue", {"username": "svc", "password": "p4ss-word-2"}, 2, "2026-12-01T10:00:00.000Z")
        assert by["deep/a/b/c/d"].fields == {"n": "5", "flag": "true", "nested": '{"x":1}'}
        assert sorted(i.name for i in await connect(f).list("app")) == ["app/api-key", "app/db"]
        assert await connect(f).list("nothing/here") == []

    async def test_gets_one_secret_none_for_a_missing_or_deleted_one_keeps_metadata_of_the_versions_and_reads_an_old_one(self, fake):
        f = fake()
        f.put("app/db", {"password": "old-pass-1234"})
        f.put("app/db", {"password": "new-pass-5678"})
        client = connect(f)
        got = await client.get("app/db")
        assert (got.name, got.fields, got.version) == ("app/db", {"password": "new-pass-5678"}, 2)
        assert await client.get("app/none") is None
        assert [(v.version, v.current or False) for v in await client.versions("app/db")] == [(1, False), (2, True)]
        assert "pass" not in repr(await client.versions("app/db"))
        old = await client.get_version("app/db", 1)
        assert old.fields == {"password": "old-pass-1234"} and old.version == 1
        assert await client.get_version("app/db", 9) is None
        await client.delete("app/db")
        assert await client.get("app/db") is None
        assert await client.versions("app/gone") == []

    async def test_sends_the_namespace_and_the_token_headers_and_reads_under_the_mount_path_and_a_path_prefix(self, fake):
        f = fake()
        f.put("team/web/key", {"value": "abcdef123456"})
        items = await connect(f, {"namespace": "admin/team1", "pathPrefix": "team/"}).list("")
        assert [i.name for i in items] == ["web/key"]
        assert f.state["namespace"] == "admin/team1" and f.state["last_token"] == TOKEN
        assert (await connect(f, {"pathPrefix": "team"}).get("web/key")).value == "abcdef123456"

    async def test_writes_and_deletes_through_the_mount_as_the_type_says_a_read_only_mount_has_no_put_or_delete(self, fake):
        f = fake()
        client = connect(f)
        await client.put("new/one", {"type": "text", "value": "text-value-1"})
        await client.put("new/two", {"type": "keyvalue", "fields": {"user": "u", "pass": "p-1234567"}})
        assert f.kv2["new/one"][0]["data"] == {"value": "text-value-1"}
        assert f.kv2["new/two"][0]["data"] == {"user": "u", "pass": "p-1234567"}
        assert await client.delete("new/one") is True
        assert await client.get("new/one") is None
        read_only = connect(f, None, {"read_only": True})
        assert getattr(read_only, "put", None) is None and getattr(read_only, "delete", None) is None

    async def test_reads_and_writes_kv_version_1(self, fake):
        f = fake()
        f.kv1["legacy/db"] = {"user": "u", "password": "p-0001-1234"}
        f.kv1["legacy/api"] = {"value": "v1-value-0000"}
        client = connect(f, {"mountPath": "kv1", "kvVersion": "1"})
        assert sorted((i.name, i.type) for i in await client.list("")) == [("legacy/api", "text"), ("legacy/db", "keyvalue")]
        assert (await client.get("legacy/db")).fields["password"] == "p-0001-1234"
        await client.put("legacy/new", {"type": "text", "value": "new-v1-value"})
        assert f.kv1["legacy/new"] == {"value": "new-v1-value"}
        assert await client.delete("legacy/new") is True
        assert "legacy/new" not in f.kv1
        assert getattr(client, "versions", None) is None

    async def test_encodes_awkward_names_in_the_url_and_lists_them_back(self, fake):
        f = fake()
        f.put("a b/ü ñ#1?x", {"value": "awkward-name-1"})
        client = connect(f)
        assert [i.name for i in await client.list("")] == ["a b/ü ñ#1?x"]
        assert (await client.get("a b/ü ñ#1?x")).value == "awkward-name-1"

    async def test_403_and_a_server_error_are_short_messages_without_the_token_the_body_of_an_error_is_not_echoed_with_a_credential(self, fake):
        f = fake()
        f.put("app/x", {"value": "abcdef123456"})
        with pytest.raises(Exception, match="permission denied") as e:
            await connect(f, {"token": "s.not-valid-token"}).list("")
        assert "s.not-valid-token" not in str(e.value)
        f.state["leak"] = True
        with pytest.raises(Exception, match="500") as e:
            await connect(f).list("")
        assert TOKEN not in str(e.value)

    async def test_a_sealed_vault_503_is_said_so_a_response_that_is_not_json_is_an_error_a_slow_server_hits_the_timeout(self, fake):
        f = fake()
        f.state["sealed"] = True
        f.put("a", {"value": "abcdef123456"})
        assert "sealed" in (await connect(f).health()).message.lower()
        f.state["sealed"] = False
        f.state["non_json"] = True
        with pytest.raises(Exception, match="not JSON"):
            await connect(f).list("")
        f.state["non_json"] = False
        f.http.delay = 0.4
        started = time.time()
        with pytest.raises(Exception, match="timed out"):
            await connect(f, None, {"timeout_ms": 100}).list("")
        assert time.time() - started < 0.38

    async def test_does_not_answer_for_a_closed_port_a_connection_error_names_the_address_not_a_credential(self, fake):
        f = fake()
        url = f.url
        f.close()
        with pytest.raises(Exception, match="cannot be reached") as e:
            await hashicorp_vault_backend().connect({"address": url, "token": TOKEN}, context()).list("")
        assert TOKEN not in str(e.value)

    async def test_approle_logs_in_with_the_role_uses_the_token_it_got_renews_before_it_expires_and_logs_in_again_after_a_403(self, fake):
        f = fake()
        f.put("app/x", {"value": "abcdef123456"})
        approle = {"auth": "approle", "token": None, "roleId": "role-1", "secretId": SECRET_ID}
        client = connect(f, approle)
        assert len(await client.list("")) == 1
        assert f.state["logins"] == 1 and f.state["last_token"] == "s.approle-1"
        await client.list("")
        assert f.state["logins"] == 1
        # 100 s lease: past 70% of it the token is replaced before the call
        f.now += 80_000
        await client.list("")
        assert f.state["logins"] == 2 and f.state["last_token"] == "s.approle-2"
        # revoked on the server: one 403, one new login, the call succeeds
        f.tokens.clear()
        assert len(await client.list("")) == 1
        assert f.state["logins"] == 3
        assert (await connect(f, {**approle, "approleMount": "corp-approle"}).health()).ok is True

    async def test_approle_with_a_wrong_secret_id_fails_with_a_message_that_holds_neither_the_secret_id_nor_the_token(self, fake):
        f = fake()
        client = connect(f, {"auth": "approle", "token": None, "roleId": "role-1", "secretId": "wrong-secret-id-1"})
        with pytest.raises(Exception, match="AppRole") as e:
            await client.list("")
        assert "wrong-secret-id-1" not in str(e.value)
        health = await client.health()
        assert health.ok is False and "wrong-secret-id-1" not in health.message

    @pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")
    async def test_tls_a_self_signed_vault_fails_by_default_works_with_its_ca_and_with_skip_tls_verify(self, fake, tmp_path):
        key, cert = str(tmp_path / "k.pem"), str(tmp_path / "c.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", cert, "-days", "2", "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1,DNS:localhost"],
                       check=True, capture_output=True)
        f = fake((key, cert))
        refused = await connect(f).health()
        assert refused.ok is False and any(w in refused.message.lower() for w in ("certificate", "tls", "self"))
        assert (await connect(f, {"caCert": open(cert).read()}).health()).ok is True
        assert (await connect(f, {"skipTlsVerify": True}).health()).ok is True


    @pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")
    async def test_tls_a_mount_with_its_own_ca_trusts_only_that_ca_not_the_system_ones(self, fake, tmp_path, monkeypatch):
        def sh(*args: str) -> None:
            subprocess.run(["openssl", *args], check=True, capture_output=True, cwd=tmp_path)

        for ca in ("own", "public"):  # two throwaway CAs; "public" stands in for a CA the system trusts
            sh("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{ca}.key", "-out", f"{ca}.pem", "-days", "2", "-subj", f"/CN={ca}-ca", "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign")
        sh("req", "-newkey", "rsa:2048", "-nodes", "-keyout", "srv.key", "-out", "srv.csr", "-subj", "/CN=localhost")
        (tmp_path / "ext.cnf").write_text("subjectAltName=IP:127.0.0.1,DNS:localhost\nauthorityKeyIdentifier=keyid,issuer\n")
        sh("x509", "-req", "-in", "srv.csr", "-CA", "public.pem", "-CAkey", "public.key", "-CAcreateserial", "-out", "srv.pem", "-days", "2", "-extfile", "ext.cnf")
        # the server certificate is signed by the "public" CA, which the system trusts (OpenSSL reads SSL_CERT_FILE for its default roots)
        monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "public.pem"))
        f = fake((str(tmp_path / "srv.key"), str(tmp_path / "srv.pem")))
        refused = await connect(f, {"caCert": (tmp_path / "own.pem").read_text()}).health()
        assert refused.ok is False and any(w in refused.message.lower() for w in ("certificate", "tls", "verify"))
        assert (await connect(f, {"caCert": (tmp_path / "public.pem").read_text()}).health()).ok is True


class TestThePluginEntry:
    async def test_registers_the_backend_on_the_server_a_mount_of_it_shows_the_vault_secrets_resolves_them_and_leaves_no_value_on_disk(self, fake, tmp_path):
        from qodalis_cli_secrets_hashicorp import plugin as entry
        from qodalis_cli_server_abstractions import CliSecretFilter

        f = fake()
        f.put("apps/db", {"username": "svc", "password": "vault-pass-777"})
        f.put("apps/key", {"value": "vault-api-key-42"})
        cli = create_cli_server(CliServerOptions(data_dir=str(tmp_path)))
        cli.builder.add_plugin(entry)
        from fastapi.testclient import TestClient

        with TestClient(cli.app):
            assert "hashicorp-vault" in cli.builder.secret_backends
            info = await cli.builder.secret_mounts.create({"id": "prod", "path": "vault/prod", "backend": "hashicorp-vault", "settings": {"address": f.url, "token": TOKEN, "pathPrefix": "apps"}, "readOnly": True})
            assert (info["state"], info["count"], info["writable"]) == ("ok", 2, False)
            secrets = cli.builder.secrets
            assert sorted(i.name for i in (await secrets.list(CliSecretFilter(managed=False)))["items"]) == ["vault/prod/db", "vault/prod/key"]
            assert secrets.get_sync("vault/prod/key") == "vault-api-key-42"
            assert await secrets.get("vault/prod/db", "password") == "vault-pass-777"
            for root, _, files in os.walk(tmp_path):
                for name in files:
                    text = open(os.path.join(root, name), encoding="utf-8", errors="replace").read()
                    for secret in ("vault-pass-777", "vault-api-key-42", TOKEN):
                        assert secret not in text, name
