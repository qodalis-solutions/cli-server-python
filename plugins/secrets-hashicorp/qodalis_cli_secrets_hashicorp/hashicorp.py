"""HashiCorp Vault as an external backend of the secrets vault (spec 1b.8): a KV engine (version 2, or 1) attached to a folder by a mount.

Plain HTTP calls with ``httpx`` (no SDK).  Auth by token or AppRole (the token of a login is replaced at 70% of its lease and after a 403).  Every error
message is short and holds neither a token, a role secret nor a response body that echoes one."""

from __future__ import annotations

import asyncio
import json
import re
import ssl
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional
from urllib.parse import quote, urlsplit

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

HASHICORP_BACKEND_ID = "hashicorp-vault"

#: Folders below this depth, or more secrets than this under a mount, are refused: mount a deeper folder (``pathPrefix``).
MAX_DEPTH = 12
MAX_SECRETS = 5000
READ_PARALLEL = 8
MAX_BODY = 4 * 1024 * 1024


def hashicorp_setting_definitions() -> list[CliConfigSettingDefinition]:
    """The form of a mount of this backend (key, type, default and meaning; the hints draw it)."""
    D = CliConfigSettingDefinition
    settings = [
        D(key="address", label="Address", description="The Vault server: scheme, host and port (https://vault.example.com:8200)", type="string", default="", validation={"required": True, "max": 500}),
        D(key="namespace", label="Namespace", description="A Vault Enterprise namespace (X-Vault-Namespace); empty for none", type="string", default="", validation={"max": 200}),
        D(key="mountPath", label="KV mount path", description="Where the KV secrets engine is mounted in Vault (`secret` by default)", type="string", default="secret", validation={"required": True, "max": 200}),
        D(key="kvVersion", label="KV version", description="The version of the KV engine: 2 (versioned) or 1", type="enum", default="2", validation={"options": ["2", "1"]}),
        D(key="pathPrefix", label="Folder in the engine", description="Only this folder of the engine appears under the mount; empty for all of it", type="string", default="", validation={"max": 500}),
        D(key="auth", label="Authentication", description="How the server signs in to Vault: a token, or an AppRole (a role id and a secret id)", type="enum", default="token", validation={"options": ["token", "approle"]}),
        D(key="token", label="Token", description="A Vault token that can read (and write, for a writable mount) the engine. Kept as a managed secret, never returned", type="secret", default=None),
        D(key="roleId", label="Role id", description="The role id of the AppRole", type="string", default="", validation={"max": 200}),
        D(key="secretId", label="Secret id", description="The secret id of the AppRole. Kept as a managed secret, never returned", type="secret", default=None),
        D(key="approleMount", label="AppRole mount", description="Where the AppRole auth method is mounted (`approle` by default)", type="string", default="approle", validation={"max": 200}),
        D(key="caCert", label="CA certificate", description="PEM of the certificate authority that signed the Vault certificate, for a private CA", type="string", default="", validation={"max": 20000}),
        D(key="skipTlsVerify", label="Skip TLS verification", description="Trust any certificate. For a test Vault only: it removes the protection of the connection", type="boolean", default=False),
    ]
    return add_config_hints(settings, {
        "address": {"placeholder": "https://vault.example.com:8200", "endpoint": True},
        "namespace": {"placeholder": "admin/team1", "advanced": True, "group": "advanced"},
        "mountPath": {"placeholder": "secret"},
        "pathPrefix": {"placeholder": "apps/prod", "group": "advanced"},
        "token": {"visible_when": {"key": "auth", "equals": "token"}},
        "roleId": {"visible_when": {"key": "auth", "equals": "approle"}},
        "secretId": {"visible_when": {"key": "auth", "equals": "approle"}},
        "approleMount": {"visible_when": {"key": "auth", "equals": "approle"}, "advanced": True, "group": "advanced"},
        "caCert": {"editor": "textarea", "advanced": True, "group": "advanced", "endpoint": True, "placeholder": "-----BEGIN CERTIFICATE-----"},
        "skipTlsVerify": {"advanced": True, "group": "advanced", "endpoint": True},
    })


@dataclass
class _Reply:
    status: int
    json: dict[str, Any]


@dataclass
class _Config:
    base: str
    base_path: str
    namespace: str
    mount: str
    kv: int
    prefix: str
    auth: str
    token: str
    role_id: str
    secret_id: str
    approle_mount: str
    ca: Optional[str]
    insecure: bool


def _trim(v: str) -> str:
    return v.strip("/")


def _encode(path: str) -> str:
    return "/".join(quote(p, safe="!'()*") for p in path.split("/"))


def _as_text(v: Any) -> str:
    if isinstance(v, str):
        return v
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False, separators=(",", ":"))
    return str(v)


def _config_of(settings: dict[str, Any]) -> _Config:
    """The settings of a mount as a validated config; raises a message about the setting (never its value)."""

    def text(key: str) -> str:
        v = settings.get(key)
        return v.strip() if isinstance(v, str) else ""

    address = text("address")
    if not address:
        raise ValueError("address is required")
    try:
        parts = urlsplit(address)
        host = parts.hostname
        parts.port  # noqa: B018 - raises on a bad port
    except ValueError:
        raise ValueError("address is not a valid URL") from None
    if not parts.scheme or not host:
        raise ValueError("address is not a valid URL")
    if parts.scheme not in ("http", "https"):
        raise ValueError("address must be an http:// or https:// URL")
    netloc = f"[{host}]" if ":" in host else host
    if parts.port:
        netloc += f":{parts.port}"
    kv_raw = str(settings.get("kvVersion") if settings.get("kvVersion") is not None else "2").strip()
    if kv_raw not in ("1", "2"):
        raise ValueError("kvVersion is 1 or 2")
    mount = _trim(text("mountPath") or "secret")
    if not mount:
        raise ValueError("mountPath is required")
    auth = text("auth") or "token"
    if auth not in ("token", "approle"):
        raise ValueError("auth is token or approle")
    token, role_id, secret_id = text("token"), text("roleId"), text("secretId")
    if auth == "token" and not token:
        raise ValueError("token is required with the authentication token")
    if auth == "approle" and not role_id:
        raise ValueError("roleId is required with the authentication approle")
    if auth == "approle" and not secret_id:
        raise ValueError("secretId is required with the authentication approle")
    return _Config(
        base=f"{parts.scheme}://{netloc}", base_path=parts.path.rstrip("/"), namespace=_trim(text("namespace")), mount=mount, kv=1 if kv_raw == "1" else 2,
        prefix=_trim(text("pathPrefix")), auth=auth, token=token, role_id=role_id, secret_id=secret_id, approle_mount=_trim(text("approleMount") or "approle"),
        ca=text("caCert") or None, insecure=settings.get("skipTlsVerify") is True,
    )


def _cause_of(err: BaseException, kind: type) -> Optional[BaseException]:
    seen = 0
    cur: Optional[BaseException] = err
    while cur is not None and seen < 8:
        if isinstance(cur, kind):
            return cur
        cur = cur.__cause__ or cur.__context__
        seen += 1
    return None


class _TooLarge(Exception):
    pass


class _VaultClient:
    def __init__(self, config: _Config, context: CliSecretBackendContext, now: Callable[[], float]) -> None:
        self._c = config
        self._ctx = context
        self._now = now
        self._token: Optional[str] = config.token if config.auth == "token" else None
        self._token_at = 0.0
        self._lease = 0
        self._login: Optional[asyncio.Task] = None
        self._hide = [v for v in (config.token, config.secret_id) if v]
        # The optional methods are set here (a read-only mount has no put and delete; KV 1 has no versions)
        if not context.read_only:
            self.put = self._write
            self.delete = self._remove
        if config.kv == 2:
            self.versions = self._version_list
            self.get_version = self._read

    # -- plumbing

    def _scrub(self, message: str) -> str:
        out = message
        for secret in self._hide:
            out = out.replace(secret, "••••")
        out = re.sub(r"\b(?:hv[sbr]\.|s\.)[A-Za-z0-9_-]{8,}", "••••", out)
        return re.sub(r"\s+", " ", out)[:300]

    def _verify(self) -> Any:
        c = self._c
        if not c.base.startswith("https"):
            return True
        if c.insecure:
            return False
        if c.ca:
            # Only this CA is trusted, like Node's ``ca`` option (``create_default_context`` would add it to the system roots); the host name and the certificate stay checked
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.load_verify_locations(cadata=c.ca)
            return ctx
        return True

    async def _send(self, method: str, path: str, headers: dict[str, str], body: Optional[str]) -> tuple[int, str]:
        c = self._c
        url = f"{c.base}{c.base_path}{path}"
        seconds = self._ctx.timeout_ms / 1000
        hdrs = {**headers, "accept": "application/json"}
        if body is not None:
            hdrs["content-type"] = "application/json"

        async def go() -> tuple[int, str]:
            async with httpx.AsyncClient(verify=self._verify(), timeout=httpx.Timeout(seconds), follow_redirects=False, trust_env=False) as client:
                async with client.stream(method, url, headers=hdrs, content=body.encode("utf-8") if body is not None else None) as res:
                    size, chunks = 0, []
                    async for chunk in res.aiter_bytes():
                        size += len(chunk)
                        if size > MAX_BODY:
                            raise _TooLarge()
                        chunks.append(chunk)
                    return res.status_code, b"".join(chunks).decode("utf-8", errors="replace")

        origin = c.base
        try:
            return await asyncio.wait_for(go(), seconds)
        except (asyncio.TimeoutError, httpx.TimeoutException):
            raise RuntimeError(f"Vault at {origin} timed out after {round(seconds)} s") from None
        except _TooLarge:
            raise RuntimeError("Vault answered with more than 4 MB") from None
        except Exception as err:  # noqa: BLE001
            tls = _cause_of(err, ssl.SSLCertVerificationError)
            if tls is not None:
                code = getattr(tls, "verify_message", None) or "certificate verify failed"
                raise RuntimeError(f"the TLS certificate of Vault at {origin} is not trusted ({code}): add its CA certificate") from None
            if _cause_of(err, ssl.SSLError) is not None:
                raise RuntimeError(f"the TLS certificate of Vault at {origin} is not trusted (TLS error): add its CA certificate") from None
            code = "ECONNREFUSED" if _cause_of(err, ConnectionRefusedError) is not None else "connection error"
            raise RuntimeError(f"Vault at {origin} cannot be reached ({code})") from None

    async def _call(self, method: str, path: str, *, body: Any = None, authed: bool = True, retry: bool = True) -> _Reply:
        headers: dict[str, str] = {}
        if self._c.namespace:
            headers["x-vault-namespace"] = self._c.namespace
        if authed:
            headers["x-vault-token"] = await self._ensure_token()
        status, text = await self._send(method, path, headers, None if body is None else json.dumps(body, separators=(",", ":")))
        data: dict[str, Any] = {}
        if text.strip() != "":
            try:
                parsed = json.loads(text)
                data = parsed if isinstance(parsed, dict) else {}
            except ValueError:
                raise RuntimeError(f"Vault at {self._c.base} answered something that is not JSON (HTTP {status}): is the address the Vault server?") from None
        errors = [e for e in data.get("errors", []) if isinstance(e, str)] if isinstance(data.get("errors"), list) else []
        if 200 <= status < 300 or status == 404:
            return _Reply(status, data)
        if status == 403 and authed and self._c.auth == "approle" and retry:
            # The token was revoked or expired early: sign in again once
            self._token = None
            return await self._call(method, path, body=body, authed=authed, retry=False)
        if status == 403:
            raise RuntimeError(f"Vault refused the request (HTTP 403): {self._scrub(errors[0] if errors else 'permission denied')}")
        if status == 503 or data.get("sealed") is True:
            raise RuntimeError("Vault is sealed or not ready (HTTP 503): unseal it first")
        raise RuntimeError(f"Vault answered HTTP {status}{': ' + self._scrub(errors[0]) if errors else ''}")

    async def _ensure_token(self) -> str:
        if self._c.auth == "token":
            return self._c.token
        due = self._token is None or (self._lease > 0 and self._now() >= self._token_at + self._lease * 700)
        if due:
            if self._login is None:
                async def run() -> None:
                    try:
                        await self._sign_in()
                    finally:
                        self._login = None

                self._login = asyncio.ensure_future(run())
            await asyncio.shield(self._login)
        return self._token or ""

    async def _sign_in(self) -> None:
        try:
            reply = await self._call("POST", f"/v1/auth/{_encode(self._c.approle_mount)}/login", body={"role_id": self._c.role_id, "secret_id": self._c.secret_id}, authed=False)
        except RuntimeError as err:
            raise RuntimeError(f"Vault refused the AppRole login: {self._scrub(str(err))}") from None
        auth = reply.json.get("auth") if isinstance(reply.json.get("auth"), dict) else {}
        if reply.status != 200 or not auth.get("client_token"):
            raise RuntimeError("Vault refused the AppRole login: no token in the answer")
        self._token = auth["client_token"]
        self._hide.append(auth["client_token"])
        self._token_at = self._now()
        lease = auth.get("lease_duration")
        self._lease = lease if isinstance(lease, (int, float)) and not isinstance(lease, bool) else 0

    def _full(self, name: str) -> str:
        return "/".join(p for p in (self._c.prefix, _trim(name)) if p)

    def _data_path(self, name: str, version: Optional[int] = None) -> str:
        c = self._c
        path = f"/v1/{_encode(c.mount)}/data/{_encode(self._full(name))}" if c.kv == 2 else f"/v1/{_encode(c.mount)}/{_encode(self._full(name))}"
        return f"{path}?version={version}" if version is not None else path

    # -- the client

    async def health(self) -> CliSecretBackendHealth:
        try:
            sys = await self._call("GET", "/v1/sys/health?standbyok=true&perfstandbyok=true", authed=False)
            if sys.json.get("sealed") is True:
                return CliSecretBackendHealth(ok=False, message="Vault is sealed: unseal it first")
            await self._call("GET", "/v1/auth/token/lookup-self")
            version = sys.json.get("version")
            return CliSecretBackendHealth(ok=True, server_version=version if isinstance(version, str) else None)
        except Exception as err:  # noqa: BLE001
            return CliSecretBackendHealth(ok=False, message=self._scrub(str(err)))

    async def _keys(self, folder: str) -> list[str]:
        c = self._c
        base = f"/v1/{_encode(c.mount)}/{'metadata/' if c.kv == 2 else ''}{_encode(folder) + '/' if folder else ''}?list=true"
        reply = await self._call("GET", base)
        if reply.status == 404:
            return []
        data = reply.json.get("data")
        keys = data.get("keys") if isinstance(data, dict) else None
        return [k for k in keys if isinstance(k, str) and k] if isinstance(keys, list) else []

    async def list(self, prefix: str) -> list[CliSecretBackendItem]:
        root = self._full(prefix)
        leaves: list[str] = []

        async def walk(folder: str, depth: int) -> None:
            if depth > MAX_DEPTH:
                raise RuntimeError(f"the Vault folders are nested deeper than {MAX_DEPTH} levels: mount a deeper folder")
            for key in await self._keys(folder):
                if key.endswith("/"):
                    await walk("/".join(p for p in (folder, key[:-1]) if p), depth + 1)
                else:
                    leaves.append("/".join(p for p in (folder, key) if p))
                if len(leaves) > MAX_SECRETS:
                    raise RuntimeError(f"the Vault folder holds more than {MAX_SECRETS} secrets: mount a deeper folder (the setting Folder in the engine)")

        await walk(root, 0)
        strip = len(self._c.prefix) + 1 if self._c.prefix else 0
        items: list[Optional[CliSecretBackendItem]] = [None] * len(leaves)
        nxt = 0

        async def worker() -> None:
            nonlocal nxt
            while nxt < len(leaves):
                at = nxt
                nxt += 1
                items[at] = await self._read(leaves[at][strip:])

        await asyncio.gather(*(worker() for _ in range(min(READ_PARALLEL, len(leaves)))))
        return [i for i in items if i is not None]

    async def get(self, name: str) -> Optional[CliSecretBackendItem]:
        return await self._read(name)

    async def _read(self, name: str, version: Optional[int] = None) -> Optional[CliSecretBackendItem]:
        reply = await self._call("GET", self._data_path(name, version))
        if reply.status == 404:
            return None
        data = reply.json.get("data")
        if self._c.kv == 1:
            return self._item(name, data, {}) if isinstance(data, dict) else None
        mp = data.get("data") if isinstance(data, dict) else None
        if not isinstance(mp, dict):
            return None
        meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
        if meta.get("destroyed") is True or (isinstance(meta.get("deletion_time"), str) and meta["deletion_time"] != ""):
            return None
        return self._item(name, mp, meta)

    def _item(self, name: str, mp: dict[str, Any], meta: dict[str, Any]) -> CliSecretBackendItem:
        """A KV map as a typed secret: only a ``value`` is ``text``; anything else is a ``keyvalue`` whose values are text."""
        item = CliSecretBackendItem(name=name)
        v = meta.get("version")
        if isinstance(v, int) and not isinstance(v, bool):
            item.version = v
        if isinstance(meta.get("created_time"), str) and meta["created_time"]:
            item.created_at = meta["created_time"]
        custom = meta.get("custom_metadata")
        if isinstance(custom, dict) and isinstance(custom.get("description"), str):
            item.description = custom["description"]
        if list(mp.keys()) == ["value"] and isinstance(mp["value"], str):
            item.type, item.value = "text", mp["value"]
        else:
            item.type, item.fields = "keyvalue", {k: _as_text(val) for k, val in mp.items()}
        return item

    async def _write(self, name: str, item: Any) -> None:
        get = (lambda k: item.get(k)) if isinstance(item, dict) else (lambda k: getattr(item, k, None))
        typ, value, fields = get("type"), get("value"), get("fields")
        data = {"value": value or ""} if typ == "text" or (fields is None and value is not None) else (fields or {})
        reply = await self._call("POST", self._data_path(name), body={"data": data} if self._c.kv == 2 else data)
        if reply.status == 404:
            raise RuntimeError(f"Vault has no engine at {self._c.mount}: check the KV mount path")

    async def _remove(self, name: str) -> bool:
        if await self._read(name) is None:
            return False
        # KV 2: deletes the latest version (it can be undeleted in Vault); KV 1 deletes the key
        await self._call("DELETE", self._data_path(name))
        return True

    async def _version_list(self, name: str) -> list[CliSecretBackendVersion]:
        reply = await self._call("GET", f"/v1/{_encode(self._c.mount)}/metadata/{_encode(self._full(name))}")
        if reply.status == 404:
            return []
        data = reply.json.get("data") if isinstance(reply.json.get("data"), dict) else {}
        out: list[CliSecretBackendVersion] = []
        for key, v in (data.get("versions") or {}).items():
            if not re.fullmatch(r"-?\d+", str(key)):
                continue
            version = int(key)
            v = v if isinstance(v, dict) else {}
            out.append(CliSecretBackendVersion(
                version=version, created_at=v.get("created_time") or None, current=True if version == data.get("current_version") else None,
                deleted=True if v.get("destroyed") is True or (isinstance(v.get("deletion_time"), str) and v["deletion_time"] != "") else None,
            ))
        return sorted(out, key=lambda x: x.version)


class _HashicorpVaultBackend(ICliSecretBackend):
    id = HASHICORP_BACKEND_ID
    title = "HashiCorp Vault"
    description = "A KV secrets engine (version 2 or 1) of a HashiCorp Vault server, signed in with a token or an AppRole"
    capabilities = CliSecretBackendCapabilities(write=True, versions=True, list=True)

    def __init__(self, now: Callable[[], float]) -> None:
        self.settings = hashicorp_setting_definitions()
        self._now = now

    def connect(self, settings: dict[str, Any], context: CliSecretBackendContext) -> Any:
        return _VaultClient(_config_of(settings), context, self._now)


def hashicorp_vault_backend(now: Optional[Callable[[], float]] = None) -> ICliSecretBackend:
    """The backend ``hashicorp-vault``.  ``now`` is the clock, in ms (a test's own)."""
    return _HashicorpVaultBackend(now or (lambda: time.time() * 1000))
