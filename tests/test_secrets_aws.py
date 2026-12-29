"""The AWS Secrets Manager backend (spec 1b.8) against a fake service that checks the SigV4 signature of every request: listing in pages, typed content,
versions, writes, throttling and every way the service fails.  Ported from cli-server-node ``src/__tests__/secrets-aws.test.ts``."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from urllib.parse import quote

import pytest
from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_secrets_aws import AWS_BACKEND_ID, aws_secrets_backend, aws_setting_definitions, sign_v4
from qodalis_cli_server_abstractions import CliSecretBackendContext

from .fake_http import FakeHttp

ACCESS = "AKIAQODALISEXAMPLE"
SECRET = "qodalis/Example+SecretAccessKey0123456789"
SESSION = "FwoGZXIvYXdzEXAMPLE//////////token=="
NOW = int(datetime(2026, 12, 28, 10, 15, tzinfo=timezone.utc).timestamp() * 1000)
FIXTURE = json.load(open(os.path.join(os.path.dirname(__file__), "fixtures", "2026-12-28-connections-and-secrets-vectors.json"), encoding="utf-8"))


@pytest.mark.parametrize("case", FIXTURE["sigv4"]["cases"], ids=lambda c: c["name"])
def test_signs_like_the_fixture(case):
    url = f"https://{case['host']}{case['path']}"
    if case["query"]:
        url += "?" + "&".join(f"{quote(k, safe='')}={quote(v, safe='')}" for k, v in case["query"].items())
    out = sign_v4(
        method=case["method"], url=url, headers=case["headers"], body=case["body"], region=case["region"], service=case["service"], access_key=case["accessKey"],
        secret_key=case["secretKey"], session_token=case.get("sessionToken"), amz_date=case["amzDate"],
    )
    assert out == case["expected"]


class Fake:
    def __init__(self) -> None:
        self.secrets: dict[str, dict] = {}
        self.state = {"page_size": 100, "throttle": 0, "non_json": False, "status": None, "leak": False, "calls": [], "session_seen": None}
        self.http = FakeHttp(self.handle)

    @property
    def url(self) -> str:
        return self.http.url

    def close(self) -> None:
        self.http.close()

    def add(self, name: str, string: str | None = None, binary: str | None = None, versions: int = 1) -> None:
        lst = []
        for i in range(1, versions + 1):
            last = i == versions
            lst.append({"id": f"v{i}", "created": 1_800_000_000 + i, **({"string": string, "binary": binary} if last else {"string": f"old-{i}"})})
        self.secrets[name] = {"versions": lst}

    def handle(self, method, path, query, headers, raw):
        h = {k.lower(): v for k, v in headers.items()}
        st = self.state
        if st["non_json"]:
            return 200, "<html>gateway</html>", "text/html"
        target = str(h.get("x-amz-target", "")).replace("secretsmanager.", "")
        st["calls"].append(target)
        st["session_seen"] = h.get("x-amz-security-token")
        expected = sign_v4(method="POST", url=f"http://{h['host']}{path}", headers={"content-type": h["content-type"], "x-amz-target": h["x-amz-target"]}, body=raw, region="eu-north-1",
                           service="secretsmanager", access_key=ACCESS, secret_key=SECRET, session_token=SESSION if st["session_seen"] else None, amz_date=h.get("x-amz-date", ""))
        if h.get("authorization") != expected["authorization"]:
            return 400, {"__type": "InvalidSignatureException", "message": f"The request signature does not match for {ACCESS} {SECRET}"}, None
        if st["status"]:
            return st["status"], ({"__type": "InternalFailure", "message": f"boom {SECRET}"} if st["leak"] else {}), None
        if st["throttle"] > 0:
            st["throttle"] -= 1
            return 400, {"__type": "ThrottlingException", "message": "Rate exceeded"}, None
        body = json.loads(raw) if raw else {}
        live = lambda n: self.secrets.get(n) if self.secrets.get(n) and not self.secrets[n].get("deleted") else None  # noqa: E731
        if target == "ListSecrets":
            prefix = ((body.get("Filters") or [{}])[0].get("Values") or [""])[0]
            names = sorted(n for n, s in self.secrets.items() if n.startswith(prefix) and not s.get("deleted"))
            start = int(body["NextToken"]) if body.get("NextToken") else 0
            size = min(st["page_size"], body.get("MaxResults", 100))
            page = names[start:start + size]
            return 200, {"SecretList": [{"Name": n} for n in page], **({"NextToken": str(start + size)} if start + size < len(names) else {})}, None
        if target == "GetSecretValue":
            s = live(body["SecretId"])
            if not s:
                return 400, {"__type": "ResourceNotFoundException", "message": "Secrets Manager can't find the specified secret."}, None
            v = next((x for x in s["versions"] if x["id"] == body["VersionId"]), None) if body.get("VersionId") else s["versions"][-1]
            if not v:
                return 400, {"__type": "ResourceNotFoundException", "message": "version"}, None
            return 200, {"Name": body["SecretId"], "VersionId": v["id"], "CreatedDate": v["created"], **({"SecretBinary": v["binary"]} if v.get("binary") else {"SecretString": v["string"]})}, None
        if target == "ListSecretVersionIds":
            s = live(body["SecretId"])
            if not s:
                return 400, {"__type": "ResourceNotFoundException", "message": "x"}, None
            n = len(s["versions"])
            return 200, {"Versions": [{"VersionId": v["id"], "CreatedDate": v["created"], "VersionStages": ["AWSCURRENT"] if i == n - 1 else ["AWSPREVIOUS"]} for i, v in enumerate(s["versions"])]}, None
        if target == "PutSecretValue":
            s = live(body["SecretId"])
            if not s:
                return 400, {"__type": "ResourceNotFoundException", "message": "x"}, None
            s["versions"].append({"id": f"v{len(s['versions']) + 1}", "string": body.get("SecretString"), "binary": body.get("SecretBinary"), "created": 1_800_000_000 + len(s["versions"])})
            return 200, {}, None
        if target == "CreateSecret":
            self.secrets[body["Name"]] = {"versions": [{"id": "v1", "string": body.get("SecretString"), "binary": body.get("SecretBinary"), "created": 1_800_000_000}]}
            return 200, {"Name": body["Name"]}, None
        if target == "DeleteSecret":
            s = live(body["SecretId"])
            if not s:
                return 400, {"__type": "ResourceNotFoundException", "message": "x"}, None
            s["deleted"] = True
            return 200, {"Name": body["SecretId"]}, None
        return 400, {"__type": "UnknownOperationException"}, None


@pytest.fixture
def fake():
    made: list[Fake] = []

    def make() -> Fake:
        f = Fake()
        made.append(f)
        return f

    yield make
    for f in made:
        f.close()


sleeps: list[float] = []


async def _sleep(seconds: float) -> None:
    sleeps.append(seconds)


def context(**over) -> CliSecretBackendContext:
    return CliSecretBackendContext(**{"mount": "aws", "read_only": False, "timeout_ms": 2000, **over})


def connect(f: Fake, settings: dict | None = None, ctx: dict | None = None, env: dict | None = None):
    s = {"region": "eu-north-1", "endpoint": f.url, "accessKeyId": ACCESS, "secretAccessKey": SECRET, **(settings or {})}
    return aws_secrets_backend(now=lambda: NOW, sleep=_sleep, env=env or {}).connect({k: v for k, v in s.items() if v is not None}, context(**(ctx or {})))


class TestTheAwsSecretsManagerBackend:
    def test_describes_itself_an_id_a_form_with_hints_what_it_can_do(self):
        backend = aws_secrets_backend()
        assert backend.id == AWS_BACKEND_ID == "aws-secrets-manager"
        assert backend.capabilities.to_dict() == {"write": True, "versions": True, "list": True}
        by = {s.key: s for s in backend.settings}
        assert list(by) == ["region", "accessKeyId", "useServerCredentials", "secretAccessKey", "sessionToken", "namePrefix", "endpoint"]
        assert by["secretAccessKey"].type == "secret" and by["sessionToken"].type == "secret"
        assert by["region"].validation.required is True and by["region"].placeholder == "eu-north-1" and by["endpoint"].advanced is True
        assert [s.key for s in aws_setting_definitions()] == list(by)

    async def test_refuses_settings_it_cannot_use_with_no_credential_in_the_message_the_environment_variables_stand_in_for_missing_keys(self, fake):
        backend = aws_secrets_backend(env={})
        for settings, pattern in [({"accessKeyId": ACCESS, "secretAccessKey": SECRET}, "region"), ({"region": "mars", "accessKeyId": ACCESS, "secretAccessKey": SECRET}, "region"),
                                  ({"region": "eu-north-1"}, "no credentials: enter keys or turn on"), ({"region": "eu-north-1", "accessKeyId": ACCESS}, "secretAccessKey")]:
            with pytest.raises(Exception, match=pattern):
                backend.connect(settings, context())
        with pytest.raises(Exception) as e:
            backend.connect({"region": "eu-north-1", "accessKeyId": ACCESS, "endpoint": "ftp://x"}, context())
        assert ACCESS not in str(e.value)
        f = fake()
        f.add("one", string="plain-text-value")
        via_env = connect(f, {"accessKeyId": None, "secretAccessKey": None, "useServerCredentials": True}, None, {"AWS_ACCESS_KEY_ID": ACCESS, "AWS_SECRET_ACCESS_KEY": SECRET, "AWS_SESSION_TOKEN": SESSION})
        assert [i.name for i in await via_env.list("")] == ["one"]
        assert f.state["session_seen"] == SESSION

    async def test_health_a_good_signature_is_ok_a_wrong_key_is_told_apart_without_echoing_the_key(self, fake):
        f = fake()
        assert (await connect(f).health()).ok is True
        wrong = await connect(f, {"secretAccessKey": "a-wrong-secret-key-1234567"}).health()
        assert wrong.ok is False and "InvalidSignature" in wrong.message
        assert "a-wrong-secret-key-1234567" not in wrong.message and ACCESS not in wrong.message

    async def test_lists_in_pages_maps_the_content_to_types_and_applies_the_name_prefix(self, fake):
        f = fake()
        f.state["page_size"] = 2
        f.add("prod/db", string='{"user":"svc","password":"aws-pass-1","port":5432}')
        f.add("prod/token", string="plain-token-value")
        f.add("prod/nested/cert", binary="AQIDBA==")
        f.add("prod/list", string="[1,2,3]")
        f.add("other/x", string="not-under-the-prefix")
        items = await connect(f, {"namePrefix": "prod/"}).list("")
        assert sorted(i.name for i in items) == ["db", "list", "nested/cert", "token"]
        by = {i.name: i for i in items}
        assert (by["db"].type, by["db"].fields) == ("keyvalue", {"user": "svc", "password": "aws-pass-1", "port": "5432"})
        assert (by["token"].type, by["token"].value) == ("text", "plain-token-value")
        assert (by["list"].type, by["list"].value) == ("text", "[1,2,3]")
        assert (by["nested/cert"].type, by["nested/cert"].fields["content"], by["nested/cert"].fields["fileName"]) == ("file", "AQIDBA==", "cert")
        assert f.state["calls"].count("ListSecrets") > 1
        assert [i.name for i in await connect(f, {"namePrefix": "prod/"}).list("nested")] == ["nested/cert"]

    async def test_gets_one_secret_none_for_a_missing_one_versions_are_numbered_by_age_and_an_old_one_can_be_read(self, fake):
        f = fake()
        f.add("app/pass", string="newest-value-3", versions=3)
        client = connect(f)
        got = await client.get("app/pass")
        assert (got.type, got.value, got.created_at) == ("text", "newest-value-3", datetime.fromtimestamp(1_800_000_003, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"))
        assert await client.get("app/none") is None
        assert [(v.version, v.current or False) for v in await client.versions("app/pass")] == [(1, False), (2, False), (3, True)]
        assert (await client.get_version("app/pass", 1)).value == "old-1"
        assert await client.get_version("app/pass", 9) is None
        assert await client.versions("app/none") == []

    async def test_writes_a_new_version_or_a_new_secret_and_deletes_a_read_only_mount_has_no_put_or_delete(self, fake):
        f = fake()
        client = connect(f, {"namePrefix": "prod/"})
        await client.put("new", {"type": "text", "value": "created-value-1"})
        assert f.secrets["prod/new"]["versions"][0]["string"] == "created-value-1"
        await client.put("new", {"type": "keyvalue", "fields": {"user": "u", "pass": "p-1"}})
        assert [v["string"] for v in f.secrets["prod/new"]["versions"]] == ["created-value-1", '{"user":"u","pass":"p-1"}']
        assert await client.delete("new") is True
        assert await client.delete("new") is False
        read_only = connect(f, None, {"read_only": True})
        assert getattr(read_only, "put", None) is None and getattr(read_only, "delete", None) is None

    async def test_retries_throttling_with_a_growing_wait_and_gives_up_with_a_clear_message_after_a_few_tries(self, fake):
        f = fake()
        f.add("a", string="abcdef123456")
        sleeps.clear()
        f.state["throttle"] = 2
        assert len(await connect(f).list("")) == 1
        assert len(sleeps) == 2 and sleeps[1] > sleeps[0]
        f.state["throttle"] = 10
        with pytest.raises(Exception, match="ThrottlingException"):
            await connect(f).list("")

    async def test_a_5xx_answer_a_response_that_is_not_json_and_a_closed_port_are_errors_the_message_holds_no_key(self, fake):
        f = fake()
        f.state["status"], f.state["leak"] = 500, True
        with pytest.raises(Exception, match="InternalFailure") as e:
            await connect(f).list("")
        assert SECRET not in str(e.value)
        f.state["status"], f.state["non_json"] = None, True
        with pytest.raises(Exception, match="not JSON"):
            await connect(f).list("")
        url = f.url
        f.close()
        with pytest.raises(Exception, match="cannot be reached") as e:
            await aws_secrets_backend(now=lambda: NOW).connect({"region": "eu-north-1", "endpoint": url, "accessKeyId": ACCESS, "secretAccessKey": SECRET}, context()).list("")
        assert SECRET not in str(e.value)

    async def test_a_slow_service_hits_the_timeout(self, fake):
        f = fake()
        f.http.delay = 0.4
        started = time.time()
        with pytest.raises(Exception, match="timed out"):
            await connect(f, None, {"timeout_ms": 100}).list("")
        assert time.time() - started < 0.38


class TestThePluginEntry:
    async def test_registers_the_backend_on_the_server(self, tmp_path):
        from fastapi.testclient import TestClient
        from qodalis_cli_secrets_aws import plugin as entry

        cli = create_cli_server(CliServerOptions(data_dir=str(tmp_path)))
        cli.builder.add_plugin(entry)
        with TestClient(cli.app):
            assert cli.builder.secret_backends["aws-secrets-manager"].title
