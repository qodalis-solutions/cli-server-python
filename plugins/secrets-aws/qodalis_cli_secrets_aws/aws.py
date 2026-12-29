"""AWS Secrets Manager as an external backend of the secrets vault (spec 1b.8).  Plain HTTPS calls with ``httpx``, signed with AWS Signature Version 4 by
``hmac``/``hashlib`` (no SDK, no dependency besides ``httpx``).  The credentials are an access key id and secret (managed secrets of the mount) or, when the
mount has none, the standard environment variables.  Throttling is retried a few times; messages never hold a key."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Mapping, Optional
from urllib.parse import parse_qsl, quote, urlsplit

import httpx
from qodalis_cli_server_abstractions import (
    CliSecretBackendCapabilities,
    CliSecretBackendContext,
    CliSecretBackendHealth,
    CliSecretBackendItem,
    CliSecretBackendVersion,
    ICliSecretBackend,
    add_config_hints,
)
from qodalis_cli_server_abstractions.config import CliConfigSettingDefinition

AWS_BACKEND_ID = "aws-secrets-manager"
MAX_SECRETS = 5000
READ_PARALLEL = 8
MAX_BODY = 4 * 1024 * 1024
MAX_ATTEMPTS = 4


_NOT_SERVER_CREDENTIALS = {"key": "useServerCredentials", "anyOf": [{"key": "useServerCredentials", "equals": False}, {"key": "useServerCredentials", "equals": None}]}


def aws_setting_definitions() -> list[CliConfigSettingDefinition]:
    D = CliConfigSettingDefinition
    settings = [
        D(key="region", label="Region", description="The AWS region of the secrets (eu-north-1)", type="string", default="", validation={"required": True, "max": 40}),
        D(key="accessKeyId", label="Access key id", description="The access key of an IAM user or role. Leave it empty only with \"Use the server's AWS credentials\"", type="string", default="", validation={"max": 128}),
        D(key="useServerCredentials", label="Use the server's AWS credentials", description="Sign with the credentials the server itself runs with (the environment variables AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY), so this mount can reach everything the server's account can. Off: the keys above are required", type="boolean", default=False),
        D(key="secretAccessKey", label="Secret access key", description="Its secret. Kept as a managed secret, never returned", type="secret", default=None),
        D(key="sessionToken", label="Session token", description="The token of temporary credentials (STS). Kept as a managed secret, never returned", type="secret", default=None),
        D(key="namePrefix", label="Name prefix", description="Only the secrets whose name starts with this appear, and the prefix is dropped from the names (prod/)", type="string", default="", validation={"max": 200}),
        D(key="endpoint", label="Endpoint", description="A different endpoint (a VPC endpoint, LocalStack); empty for https://secretsmanager.<region>.amazonaws.com", type="string", default="", validation={"max": 500}),
    ]
    return add_config_hints(settings, {
        "region": {"placeholder": "eu-north-1", "endpoint": True},
        # The keys are for a mount that signs with its own: with the server's credentials on they are not asked (a switch never set counts as off)
        "accessKeyId": {"placeholder": "AKIA…", "visible_when": _NOT_SERVER_CREDENTIALS},
        "secretAccessKey": {"visible_when": _NOT_SERVER_CREDENTIALS},
        "sessionToken": {"advanced": True, "group": "advanced"},
        "namePrefix": {"placeholder": "prod/", "group": "advanced"},
        "endpoint": {"advanced": True, "group": "advanced", "endpoint": True, "placeholder": "https://secretsmanager.eu-north-1.amazonaws.com"},
    })


# ---- SigV4 ----------------------------------------------------------------------------------------------------------------------------


def _sha256(data: str) -> str:
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _hmac(key: bytes, data: str) -> bytes:
    return hmac.new(key, data.encode("utf-8"), hashlib.sha256).digest()


def _rfc3986(v: str) -> str:
    """RFC 3986 percent-encoding of UTF-8, uppercase hex."""
    return quote(v, safe="")


def _host_of(parts: Any) -> str:
    host = parts.hostname or ""
    host = f"[{host}]" if ":" in host else host
    port = parts.port
    default = {"https": 443, "http": 80}.get(parts.scheme)
    return f"{host}:{port}" if port and port != default else host


def sign_v4(*, method: str, url: str, headers: Mapping[str, str], body: str, region: str, service: str, access_key: str, secret_key: str,
            amz_date: str, session_token: Optional[str] = None) -> dict[str, str]:
    """The AWS Signature Version 4 of a request: the headers it signs are ``host``, ``x-amz-date``, the session token when given and those in ``headers``.
    ``amz_date`` is ``YYYYMMDDTHHMMSSZ``."""
    parts = urlsplit(url)
    hdrs: dict[str, str] = {}
    for k, v in headers.items():
        hdrs[k.lower()] = re.sub(r"\s+", " ", v.strip())
    hdrs["host"] = _host_of(parts)
    hdrs["x-amz-date"] = amz_date
    if session_token:
        hdrs["x-amz-security-token"] = session_token
    names = sorted(hdrs)
    signed_headers = ";".join(names)
    payload_hash = _sha256(body)
    query = "&".join(f"{k}={v}" for k, v in sorted((_rfc3986(k), _rfc3986(v)) for k, v in parse_qsl(parts.query, keep_blank_values=True)))
    canonical = "\n".join([method, parts.path or "/", query, "".join(f"{n}:{hdrs[n]}\n" for n in names), signed_headers, payload_hash])
    date = amz_date[:8]
    scope = f"{date}/{region}/{service}/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, _sha256(canonical)])
    key = _hmac(f"AWS4{secret_key}".encode("utf-8"), date)
    for part in (region, service, "aws4_request"):
        key = _hmac(key, part)
    signature = hmac.new(key, to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    return {
        "signedHeaders": signed_headers, "payloadHash": payload_hash, "canonicalRequest": canonical, "signature": signature,
        "authorization": f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, SignedHeaders={signed_headers}, Signature={signature}",
    }


def _amz_date_of(ms: float) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _iso_of(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# ---- the backend ------------------------------------------------------------------------------------------------------------------------


@dataclass
class _Config:
    region: str
    endpoint: str
    access_key: str
    secret_key: str
    session_token: str
    prefix: str


def _text(settings: Mapping[str, Any], key: str) -> str:
    v = settings.get(key)
    return v.strip() if isinstance(v, str) else ""


def _config_of(settings: Mapping[str, Any], env: Mapping[str, Optional[str]]) -> _Config:
    region = _text(settings, "region")
    if not region:
        raise ValueError("region is required")
    if not re.fullmatch(r"[a-z]{2}(-[a-z]+)+-\d", region):
        raise ValueError("region is not an AWS region (eu-north-1)")
    # The server's own credentials are used only when the form says so: empty keys never fall back to them silently
    use_server = settings.get("useServerCredentials") is True and not _text(settings, "accessKeyId")
    access_key = _text(settings, "accessKeyId") or ((env.get("AWS_ACCESS_KEY_ID") or "").strip() if use_server else "")
    secret_key = _text(settings, "secretAccessKey") if _text(settings, "accessKeyId") else ((env.get("AWS_SECRET_ACCESS_KEY") or "").strip() if use_server else "")
    if not access_key:
        # A mount stored before "Use the server's credentials" existed has no keys: it says so, it never signs with the server's own
        raise ValueError("the server has no AWS_ACCESS_KEY_ID" if use_server else "no credentials: enter keys or turn on 'Use the server's credentials'")
    if not secret_key:
        raise ValueError("the server has no AWS_SECRET_ACCESS_KEY" if use_server else "secretAccessKey is required")
    raw = _text(settings, "endpoint") or f"https://secretsmanager.{region}.amazonaws.com"
    try:
        parts = urlsplit(raw)
        parts.port  # noqa: B018 - raises on a bad port
        host = parts.hostname
    except ValueError:
        raise ValueError("endpoint is not a valid URL") from None
    if not parts.scheme or not host:
        raise ValueError("endpoint is not a valid URL")
    if parts.scheme not in ("http", "https"):
        raise ValueError("endpoint must be an http:// or https:// URL")
    endpoint = f"{parts.scheme}://{_host_of(parts)}{parts.path or '/'}"
    return _Config(
        region=region, endpoint=endpoint, access_key=access_key, secret_key=secret_key,
        session_token=_text(settings, "sessionToken") or ((env.get("AWS_SESSION_TOKEN") or "").strip() if use_server else ""), prefix=_text(settings, "namePrefix"),
    )


class _AwsError(Exception):
    def __init__(self, message: str, aws_type: str = "") -> None:
        super().__init__(message)
        self.aws_type = aws_type


class _TooLarge(Exception):
    pass


class _AwsClient:
    def __init__(self, config: _Config, context: CliSecretBackendContext, now: Callable[[], float], sleep: Callable[[float], Awaitable[None]]) -> None:
        self._c = config
        self._ctx = context
        self._now = now
        self._sleep = sleep
        if not context.read_only:
            self.put = self._write
            self.delete = self._remove

    def _scrub(self, message: str) -> str:
        out = message
        for s in (self._c.access_key, self._c.secret_key, self._c.session_token):
            if s:
                out = out.replace(s, "••••")
        out = re.sub(r"\b(?:AKIA|ASIA)[A-Z0-9]{12,}\b", "••••", out)
        return re.sub(r"\s+", " ", out)[:300]

    async def _post(self, url: str, headers: dict[str, str], payload: str) -> tuple[int, str]:
        seconds = self._ctx.timeout_ms / 1000

        async def go() -> tuple[int, str]:
            async with httpx.AsyncClient(timeout=httpx.Timeout(seconds), follow_redirects=False, trust_env=False) as client:
                async with client.stream("POST", url, headers=headers, content=payload.encode("utf-8")) as res:
                    size, chunks = 0, []
                    async for chunk in res.aiter_bytes():
                        size += len(chunk)
                        if size > MAX_BODY:
                            raise _TooLarge()
                        chunks.append(chunk)
                    return res.status_code, b"".join(chunks).decode("utf-8", errors="replace")

        try:
            return await asyncio.wait_for(go(), seconds)
        except (asyncio.TimeoutError, httpx.TimeoutException):
            raise _AwsError(f"AWS Secrets Manager timed out after {round(seconds)} s") from None
        except _TooLarge:
            raise _AwsError("AWS answered with more than 4 MB") from None
        except Exception as err:  # noqa: BLE001
            code = "ECONNREFUSED" if isinstance(err.__cause__, ConnectionRefusedError) or isinstance(getattr(err, "__context__", None), ConnectionRefusedError) else "connection error"
            parts = urlsplit(url)
            raise _AwsError(f"AWS Secrets Manager at {parts.scheme}://{_host_of(parts)} cannot be reached ({code})") from None

    async def _call(self, target: str, body: dict[str, Any]) -> dict[str, Any]:
        """One API call (``target``: ``ListSecrets``); throttling is retried; anything else that is not 200 raises a short message."""
        payload = json.dumps(body, separators=(",", ":"), ensure_ascii=False)
        c = self._c
        attempt = 0
        while True:
            attempt += 1
            headers = {"Content-Type": "application/x-amz-json-1.1", "X-Amz-Target": f"secretsmanager.{target}"}
            # one reading of the clock: the date that is signed is the date that is sent
            amz_date = _amz_date_of(self._now())
            signed = sign_v4(method="POST", url=c.endpoint, headers=headers, body=payload, region=c.region, service="secretsmanager", access_key=c.access_key,
                             secret_key=c.secret_key, session_token=c.session_token or None, amz_date=amz_date)
            sent = {**headers, "X-Amz-Date": amz_date, "Authorization": signed["authorization"]}
            if c.session_token:
                sent["X-Amz-Security-Token"] = c.session_token
            status, raw = await self._post(c.endpoint, sent, payload)
            data: dict[str, Any] = {}
            if raw.strip() != "":
                try:
                    parsed = json.loads(raw)
                    data = parsed if isinstance(parsed, dict) else {}
                except ValueError:
                    raise _AwsError(f"AWS Secrets Manager answered something that is not JSON (HTTP {status})") from None
            if 200 <= status < 300:
                return data
            type_ = str(data.get("__type") or data.get("code") or "").split("#")[-1]
            message = self._scrub(str(data.get("Message") or data.get("message") or ""))
            if (type_ in ("ThrottlingException", "TooManyRequestsException") or status in (429, 503)) and attempt < MAX_ATTEMPTS:
                await self._sleep(min(2000, 100 * 2 ** attempt) / 1000)
                continue
            raise _AwsError(f"AWS Secrets Manager refused the call ({type_ or f'HTTP {status}'}){': ' + message if message else ''}", type_)

    def _full(self, name: str) -> str:
        return f"{self._c.prefix}{name}"

    def _rel(self, vault_name: str) -> Optional[str]:
        return vault_name[len(self._c.prefix):] if vault_name.startswith(self._c.prefix) else None

    async def health(self) -> CliSecretBackendHealth:
        try:
            await self._call("ListSecrets", {"MaxResults": 1})
            return CliSecretBackendHealth(ok=True)
        except Exception as err:  # noqa: BLE001
            return CliSecretBackendHealth(ok=False, message=self._scrub(str(err)))

    async def list(self, prefix: str) -> list[CliSecretBackendItem]:
        wanted = self._full(prefix)
        names: list[str] = []
        token: Optional[str] = None
        while True:
            page = await self._call("ListSecrets", {"MaxResults": 100, **({"NextToken": token} if token else {}), **({"Filters": [{"Key": "name", "Values": [wanted]}]} if wanted else {})})
            for s in page.get("SecretList") or []:
                if not isinstance(s, dict) or not isinstance(s.get("Name"), str) or s.get("DeletedDate"):
                    continue
                rel = self._rel(s["Name"])
                if rel is None or rel == "" or not (rel == prefix or rel.startswith(f"{prefix}/" if prefix else "") or prefix == ""):
                    continue
                names.append(rel)
            if len(names) > MAX_SECRETS:
                raise _AwsError(f"more than {MAX_SECRETS} secrets: narrow the mount with a name prefix")
            token = page.get("NextToken") if isinstance(page.get("NextToken"), str) else None
            if not token:
                break
        items: list[Optional[CliSecretBackendItem]] = [None] * len(names)
        nxt = 0

        async def worker() -> None:
            nonlocal nxt
            while nxt < len(names):
                at = nxt
                nxt += 1
                items[at] = await self.get(names[at])

        await asyncio.gather(*(worker() for _ in range(min(READ_PARALLEL, len(names)))))
        return [i for i in items if i is not None]

    async def get(self, name: str) -> Optional[CliSecretBackendItem]:
        return await self._read(name)

    async def _read(self, name: str, version_id: Optional[str] = None) -> Optional[CliSecretBackendItem]:
        try:
            r = await self._call("GetSecretValue", {"SecretId": self._full(name), **({"VersionId": version_id} if version_id else {})})
            return self._item(name, r)
        except _AwsError as err:
            if err.aws_type == "ResourceNotFoundException":
                return None
            # A secret scheduled for deletion cannot be read: it is gone as far as the vault goes
            if err.aws_type == "InvalidRequestException" and re.search(r"marked for deletion|scheduled for deletion", str(err), re.I):
                return None
            raise

    def _item(self, name: str, r: dict[str, Any]) -> CliSecretBackendItem:
        item = CliSecretBackendItem(name=name)
        created = r.get("CreatedDate")
        if isinstance(created, (int, float)) and not isinstance(created, bool):
            item.created_at = _iso_of(created)
        if isinstance(r.get("SecretString"), str):
            s = r["SecretString"]
            try:
                parsed = json.loads(s)
                if isinstance(parsed, dict) and parsed:
                    item.type = "keyvalue"
                    item.fields = {k: v if isinstance(v, str) else "" if v is None else json.dumps(v, ensure_ascii=False, separators=(",", ":")) if isinstance(v, (dict, list))
                                   else "true" if v is True else "false" if v is False else (str(int(v)) if isinstance(v, float) and v.is_integer() else str(v)) for k, v in parsed.items()}
                    return item
            except ValueError:
                pass  # plain text
            item.type, item.value = "text", s
            return item
        if isinstance(r.get("SecretBinary"), str):
            item.type = "file"
            item.fields = {"content": r["SecretBinary"], "fileName": name.split("/")[-1] or "secret", "contentType": "application/octet-stream"}
            return item
        item.type, item.value = "text", ""
        return item

    async def _write(self, name: str, item: Any) -> None:
        get = (lambda k: item.get(k)) if isinstance(item, dict) else (lambda k: getattr(item, k, None))
        typ, value, fields = get("type"), get("value"), get("fields")
        if typ == "file" and isinstance(fields, dict) and isinstance(fields.get("content"), str):
            content: dict[str, Any] = {"SecretBinary": fields["content"]}
        else:
            content = {"SecretString": (value or "") if typ == "text" or fields is None else json.dumps(fields, ensure_ascii=False, separators=(",", ":"))}
        try:
            await self._call("PutSecretValue", {"SecretId": self._full(name), **content})
        except _AwsError as err:
            if err.aws_type != "ResourceNotFoundException":
                raise
            await self._call("CreateSecret", {"Name": self._full(name), **content})

    async def _remove(self, name: str) -> bool:
        if await self._read(name) is None:
            return False
        # With the default recovery window of Secrets Manager: it can be restored there for 30 days
        await self._call("DeleteSecret", {"SecretId": self._full(name)})
        return True

    async def versions(self, name: str) -> list[CliSecretBackendVersion]:
        return [
            CliSecretBackendVersion(version=i + 1, created_at=v.get("createdAt"), current=True if "AWSCURRENT" in v["stages"] else None)
            for i, v in enumerate(await self._version_ids(name))
        ]

    async def get_version(self, name: str, version: int) -> Optional[CliSecretBackendItem]:
        ids = await self._version_ids(name)
        vid = ids[version - 1]["id"] if 1 <= version <= len(ids) else None
        return await self._read(name, vid) if vid else None

    async def _version_ids(self, name: str) -> list[dict[str, Any]]:
        try:
            r = await self._call("ListSecretVersionIds", {"SecretId": self._full(name), "IncludeDeprecated": True})
        except _AwsError as err:
            if err.aws_type == "ResourceNotFoundException":
                return []
            raise
        versions = [v for v in (r.get("Versions") or []) if isinstance(v, dict) and isinstance(v.get("VersionId"), str)]
        versions.sort(key=lambda v: v.get("CreatedDate") or 0)
        return [{"id": v["VersionId"], "createdAt": _iso_of(v["CreatedDate"]) if isinstance(v.get("CreatedDate"), (int, float)) else None, "stages": v.get("VersionStages") or []} for v in versions]


class _AwsBackend(ICliSecretBackend):
    id = AWS_BACKEND_ID
    title = "AWS Secrets Manager"
    description = "The secrets of an AWS account and region, signed with an access key or the environment"
    capabilities = CliSecretBackendCapabilities(write=True, versions=True, list=True)

    def __init__(self, now: Callable[[], float], sleep: Callable[[float], Awaitable[None]], env: Mapping[str, Optional[str]]) -> None:
        self.settings = aws_setting_definitions()
        self._now, self._sleep, self._env = now, sleep, env

    def connect(self, settings: dict[str, Any], context: CliSecretBackendContext) -> Any:
        return _AwsClient(_config_of(settings, self._env), context, self._now, self._sleep)


def aws_secrets_backend(now: Optional[Callable[[], float]] = None, sleep: Optional[Callable[[float], Awaitable[None]]] = None,
                        env: Optional[Mapping[str, Optional[str]]] = None) -> ICliSecretBackend:
    """The backend ``aws-secrets-manager``.  ``now`` is the clock in ms, ``sleep`` waits seconds between the attempts of a throttled call, ``env`` the
    environment the standard variables are read from (all a test's own)."""
    return _AwsBackend(now or (lambda: time.time() * 1000), sleep or asyncio.sleep, os.environ if env is None else env)
