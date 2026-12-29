"""Azure Key Vault secrets as an external backend of the secrets vault (spec 1b.8).  Plain HTTPS calls with ``httpx``; the token is an OAuth2 client
credentials token of an app registration (tenant, client id and secret), cached and renewed before it expires.  Key Vault names hold only letters, digits
and ``-``, so a folder separator (default ``--``) stands for ``/``: the secret ``prod--db`` appears as ``prod/db``.  Messages never hold a client secret
or a token."""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Optional
from urllib.parse import quote, unquote, urlencode, urlsplit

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

AZURE_BACKEND_ID = "azure-key-vault"
API_VERSION = "7.4"
MAX_SECRETS = 5000
READ_PARALLEL = 8
MAX_BODY = 4 * 1024 * 1024
MAX_PAGES = 200


def azure_setting_definitions() -> list[CliConfigSettingDefinition]:
    D = CliConfigSettingDefinition
    settings = [
        D(key="vaultUrl", label="Vault URL", description="The address of the Key Vault (https://<name>.vault.azure.net)", type="string", default="", validation={"required": True, "max": 300}),
        D(key="tenantId", label="Tenant id", description="The Microsoft Entra tenant of the app registration", type="string", default="", validation={"required": True, "max": 100}),
        D(key="clientId", label="Client id", description="The application (client) id of the app registration. It needs get and list on the vault secrets (set and delete for a writable mount)", type="string", default="", validation={"required": True, "max": 100}),
        D(key="clientSecret", label="Client secret", description="A client secret of the app registration. Kept as a managed secret, never returned", type="secret", default=None),
        D(key="separator", label="Folder separator", description="What stands for `/` in the secret names (Key Vault names have no `/`): prod--db appears as prod/db", type="string", default="--", validation={"max": 10}),
        D(key="authorityHost", label="Sign-in address", description="The sign-in server of the cloud (https://login.microsoftonline.com; another for sovereign clouds)", type="string", default="https://login.microsoftonline.com", validation={"max": 300}),
        D(key="scope", label="Token scope", description="The scope of the token (https://vault.azure.net/.default; another for sovereign clouds)", type="string", default="https://vault.azure.net/.default", validation={"max": 300}),
    ]
    return add_config_hints(settings, {
        "vaultUrl": {"placeholder": "https://my-vault.vault.azure.net", "endpoint": True},
        "tenantId": {"placeholder": "00000000-0000-0000-0000-000000000000"},
        "clientId": {"placeholder": "00000000-0000-0000-0000-000000000000"},
        "separator": {"advanced": True, "group": "advanced"},
        "authorityHost": {"advanced": True, "group": "advanced", "endpoint": True},
        "scope": {"advanced": True, "group": "advanced"},
    })


@dataclass
class _Config:
    vault: str  # origin + path without a trailing slash
    vault_origin: str
    tenant: str
    client_id: str
    client_secret: str
    separator: str
    authority: str
    scope: str


def _origin_of(url: str) -> str:
    p = urlsplit(url)
    host = p.hostname or ""
    host = f"[{host}]" if ":" in host else host
    default = {"https": 443, "http": 80}.get(p.scheme)
    return f"{p.scheme}://{host}{':' + str(p.port) if p.port and p.port != default else ''}"


def _text(settings: Mapping[str, Any], key: str) -> str:
    v = settings.get(key)
    return v.strip() if isinstance(v, str) else ""


def _config_of(settings: Mapping[str, Any]) -> _Config:
    def url(key: str, fallback: str = "") -> tuple[str, str]:
        raw = _text(settings, key) or fallback
        if not raw:
            raise ValueError(f"{key} is required")
        try:
            p = urlsplit(raw)
            p.port  # noqa: B018 - raises on a bad port
            host = p.hostname
        except ValueError:
            raise ValueError(f"{key} is not a valid URL") from None
        if not p.scheme or not host:
            raise ValueError(f"{key} is not a valid URL")
        if p.scheme not in ("https", "http"):
            raise ValueError(f"{key} must be an https:// URL")
        return _origin_of(raw), p.path.rstrip("/")

    vault_origin, vault_path = url("vaultUrl")
    authority_origin, authority_path = url("authorityHost", "https://login.microsoftonline.com")
    tenant = _text(settings, "tenantId")
    if not tenant:
        raise ValueError("tenantId is required")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", tenant):
        raise ValueError("tenantId is a GUID or a domain name")
    client_id = _text(settings, "clientId")
    if not client_id:
        raise ValueError("clientId is required")
    client_secret = _text(settings, "clientSecret")
    if not client_secret:
        raise ValueError("clientSecret is required")
    separator = settings["separator"] if isinstance(settings.get("separator"), str) else "--"
    if separator != "" and not re.fullmatch(r"[A-Za-z0-9-]+", separator):
        raise ValueError("separator holds letters, digits and - only")
    return _Config(
        vault=f"{vault_origin}{vault_path}", vault_origin=vault_origin, tenant=tenant, client_id=client_id, client_secret=client_secret, separator=separator,
        authority=f"{authority_origin}{authority_path}", scope=_text(settings, "scope") or "https://vault.azure.net/.default",
    )


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


class _TooLarge(Exception):
    pass


class _AzureClient:
    def __init__(self, config: _Config, context: CliSecretBackendContext, now: Callable[[], float]) -> None:
        self._c = config
        self._ctx = context
        self._now = now
        self._token: Optional[str] = None
        self._token_from = 0.0
        self._token_for = 0.0
        self._signing: Optional[asyncio.Future] = None
        if not context.read_only:
            self.put = self._write
            self.delete = self._remove

    def _scrub(self, message: str) -> str:
        out = message
        for s in (self._c.client_secret, self._token or ""):
            if s:
                out = out.replace(s, "••••")
        out = re.sub(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_.-]+", "••••", out)
        return re.sub(r"\s+", " ", out)[:300]

    def _vault_name(self, name: str) -> str:
        """The vault name of a secret of the mount (``prod/db`` -> ``prod--db``); raises for characters a Key Vault name cannot hold."""
        v = self._c.separator.join(name.split("/")) if self._c.separator else name
        if not re.fullmatch(r"[A-Za-z0-9-]{1,127}", v):
            raise RuntimeError(f"the name {name} cannot be a Key Vault name (letters, digits and - only, 127 characters at most; / is written {self._c.separator or 'nothing'})")
        return v

    def _mount_name(self, vault_name: str) -> str:
        return "/".join(s for s in vault_name.split(self._c.separator) if s != "") if self._c.separator else vault_name

    async def _send(self, method: str, url: str, headers: dict[str, str], body: Optional[str] = None) -> tuple[int, dict[str, Any]]:
        seconds = self._ctx.timeout_ms / 1000
        origin = _origin_of(url)

        async def go() -> tuple[int, str]:
            async with httpx.AsyncClient(timeout=httpx.Timeout(seconds), follow_redirects=False, trust_env=False) as client:
                async with client.stream(method, url, headers=headers, content=body.encode("utf-8") if body is not None else None) as res:
                    size, chunks = 0, []
                    async for chunk in res.aiter_bytes():
                        size += len(chunk)
                        if size > MAX_BODY:
                            raise _TooLarge()
                        chunks.append(chunk)
                    return res.status_code, b"".join(chunks).decode("utf-8", errors="replace")

        try:
            status, raw = await asyncio.wait_for(go(), seconds)
        except (asyncio.TimeoutError, httpx.TimeoutException):
            raise RuntimeError(f"Azure at {origin} timed out after {round(seconds)} s") from None
        except _TooLarge:
            raise RuntimeError("Azure answered with more than 4 MB") from None
        except Exception as err:  # noqa: BLE001
            code = "ECONNREFUSED" if isinstance(err.__cause__, ConnectionRefusedError) or isinstance(getattr(err, "__context__", None), ConnectionRefusedError) else "connection error"
            raise RuntimeError(f"Azure at {origin} cannot be reached ({code})") from None
        data: dict[str, Any] = {}
        if raw.strip() != "":
            try:
                parsed = json.loads(raw)
                data = parsed if isinstance(parsed, dict) else {}
            except ValueError:
                raise RuntimeError(f"Azure at {origin} answered something that is not JSON (HTTP {status})") from None
        return status, data

    async def _bearer(self) -> str:
        """The access token, from the cache until 80% of its life (and never in the last minute), else a new one."""
        due = self._token is None or self._now() >= self._token_from + min(self._token_for * 800, self._token_for * 1000 - 60_000)
        if due:
            if self._signing is None:
                async def run() -> None:
                    try:
                        await self._sign_in()
                    finally:
                        self._signing = None

                self._signing = asyncio.ensure_future(run())
            await asyncio.shield(self._signing)
        return self._token or ""

    async def _sign_in(self) -> None:
        url = f"{self._c.authority}/{quote(self._c.tenant, safe='')}/oauth2/v2.0/token"
        form = urlencode({"grant_type": "client_credentials", "client_id": self._c.client_id, "client_secret": self._c.client_secret, "scope": self._c.scope})
        status, data = await self._send("POST", url, {"content-type": "application/x-www-form-urlencoded", "accept": "application/json"}, form)
        token = data.get("access_token")
        if status != 200 or not isinstance(token, str):
            if isinstance(data.get("error_description"), str):
                why = re.split(r"\r?\n", data["error_description"])[0]
            else:
                why = data["error"] if isinstance(data.get("error"), str) else f"HTTP {status}"
            raise RuntimeError(f"Azure refused the sign-in of the app registration: {self._scrub(why)}")
        self._token = token
        self._token_from = self._now()
        expires = data.get("expires_in")
        try:
            self._token_for = float(expires) if expires not in (None, "", 0, "0") else 3600
        except (TypeError, ValueError):
            self._token_for = 3600

    async def _call(self, method: str, path: str, *, query: Optional[dict[str, str]] = None, body: Any = None, absolute: Optional[str] = None,
                    retry: bool = True) -> tuple[int, dict[str, Any]]:
        """A Key Vault call; a 401 gets one new token.  ``status`` 404 is the answer for a missing secret, anything else that is not 2xx raises."""
        if absolute:
            url = absolute
        else:
            url = f"{self._c.vault}{path}?{urlencode({'api-version': API_VERSION, **(query or {})})}"
        headers = {"authorization": f"Bearer {await self._bearer()}", "accept": "application/json"}
        if body is not None:
            headers["content-type"] = "application/json"
        status, data = await self._send(method, url, headers, None if body is None else json.dumps(body, ensure_ascii=False, separators=(",", ":")))
        if status == 401 and retry:
            self._token = None
            return await self._call(method, path, query=query, body=body, absolute=absolute, retry=False)
        if 200 <= status < 300 or status == 404:
            return status, data
        err = data.get("error") if isinstance(data.get("error"), dict) else {}
        detail = f": {self._scrub(err['message'])}" if err.get("message") else ""
        if status == 403:
            raise RuntimeError(f"Azure Key Vault refused the request ({err.get('code') or 'Forbidden'}){detail}: give the app registration the permission")
        if status in (429, 503):
            raise RuntimeError(f"Azure Key Vault is busy or unavailable (HTTP {status}): try again")
        raise RuntimeError(f"Azure Key Vault answered HTTP {status}{' (' + err['code'] + ')' if err.get('code') else ''}{detail}")

    def _same_origin(self, link: str) -> str:
        if _origin_of(link) != self._c.vault_origin:
            raise RuntimeError("Azure answered a page link of another host: refused")
        return link

    async def health(self) -> CliSecretBackendHealth:
        try:
            await self._call("GET", "/secrets", query={"maxresults": "1"})
            return CliSecretBackendHealth(ok=True)
        except Exception as err:  # noqa: BLE001
            return CliSecretBackendHealth(ok=False, message=self._scrub(str(err)))

    async def list(self, prefix: str) -> list[CliSecretBackendItem]:
        names: list[str] = []
        nxt: Optional[str] = None
        for _ in range(MAX_PAGES):
            _, r = await (self._call("GET", "", absolute=nxt) if nxt else self._call("GET", "/secrets", query={"maxresults": "25"}))
            for s in r.get("value") or []:
                if not isinstance(s, dict) or not isinstance(s.get("id"), str) or (isinstance(s.get("attributes"), dict) and s["attributes"].get("enabled") is False):
                    continue
                tail = s["id"].split("/secrets/", 1)
                vault_name = unquote(tail[1].split("/")[0]) if len(tail) > 1 else ""
                if not vault_name:
                    continue
                name = self._mount_name(vault_name)
                if name and (prefix == "" or name == prefix or name.startswith(f"{prefix}/")):
                    names.append(name)
            if len(names) > MAX_SECRETS:
                raise RuntimeError(f"more than {MAX_SECRETS} secrets: use a vault of its own for the mount")
            if not isinstance(r.get("nextLink"), str) or not r["nextLink"]:
                break
            nxt = self._same_origin(r["nextLink"])
        items: list[Optional[CliSecretBackendItem]] = [None] * len(names)
        at = 0

        async def worker() -> None:
            nonlocal at
            while at < len(names):
                i = at
                at += 1
                items[i] = await self.get(names[i])

        await asyncio.gather(*(worker() for _ in range(min(READ_PARALLEL, len(names)))))
        return [i for i in items if i is not None]

    async def get(self, name: str) -> Optional[CliSecretBackendItem]:
        return await self._read(name)

    async def _read(self, name: str, version_id: Optional[str] = None) -> Optional[CliSecretBackendItem]:
        status, data = await self._call("GET", f"/secrets/{quote(self._vault_name(name), safe='')}{'/' + quote(version_id, safe='') if version_id else ''}")
        if status == 404 or not isinstance(data.get("value"), str):
            return None
        return self._item(name, data)

    def _item(self, name: str, j: dict[str, Any]) -> CliSecretBackendItem:
        attr = j.get("attributes") if isinstance(j.get("attributes"), dict) else {}
        if attr.get("enabled") is False:
            return CliSecretBackendItem(name=name, type="text", value="")
        item = CliSecretBackendItem(name=name)
        if _number(attr.get("created")):
            item.created_at = _iso(attr["created"])
        if _number(attr.get("updated")):
            item.updated_at = _iso(attr["updated"])
        if _number(attr.get("exp")):
            item.expires_at = _iso(attr["exp"])
        value = j["value"]
        if j.get("contentType") == "application/json":
            try:
                parsed = json.loads(value)
                if isinstance(parsed, dict) and parsed:
                    item.type = "keyvalue"
                    item.fields = {k: v if isinstance(v, str) else "" if v is None else json.dumps(v, ensure_ascii=False, separators=(",", ":")) if isinstance(v, (dict, list))
                                   else "true" if v is True else "false" if v is False else (str(int(v)) if isinstance(v, float) and v.is_integer() else str(v)) for k, v in parsed.items()}
                    return item
            except ValueError:
                pass  # plain text
        item.type, item.value = "text", value
        return item

    async def _write(self, name: str, item: Any) -> None:
        get = (lambda k: item.get(k)) if isinstance(item, dict) else (lambda k: getattr(item, k, None))
        typ, value, fields = get("type"), get("value"), get("fields")
        as_json = typ != "text" and fields is not None
        body = {"value": json.dumps(fields, ensure_ascii=False, separators=(",", ":")) if as_json else (value or ""), **({"contentType": "application/json"} if as_json else {})}
        status, _ = await self._call("PUT", f"/secrets/{quote(self._vault_name(name), safe='')}", body=body)
        if status == 404:
            raise RuntimeError("Azure Key Vault has no such vault")

    async def _remove(self, name: str) -> bool:
        status, _ = await self._call("DELETE", f"/secrets/{quote(self._vault_name(name), safe='')}")
        # The vault soft-deletes it: it can be recovered there until it is purged
        return status != 404

    async def versions(self, name: str) -> list[CliSecretBackendVersion]:
        listed = await self._version_list(name)
        return [CliSecretBackendVersion(version=i + 1, created_at=v.get("createdAt"), current=True if i == len(listed) - 1 else None) for i, v in enumerate(listed)]

    async def get_version(self, name: str, version: int) -> Optional[CliSecretBackendItem]:
        listed = await self._version_list(name)
        vid = listed[version - 1]["id"] if 1 <= version <= len(listed) else None
        return await self._read(name, vid) if vid else None

    async def _version_list(self, name: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        nxt: Optional[str] = None
        for _ in range(MAX_PAGES):
            status, r = await (self._call("GET", "", absolute=nxt) if nxt else self._call("GET", f"/secrets/{quote(self._vault_name(name), safe='')}/versions", query={"maxresults": "25"}))
            if status == 404:
                return []
            for v in r.get("value") or []:
                vid = v.get("id").split("/")[-1] if isinstance(v, dict) and isinstance(v.get("id"), str) else None
                if not vid:
                    continue
                created = (v.get("attributes") or {}).get("created") or 0
                out.append({"id": vid, "created": created, **({"createdAt": _iso(created)} if created else {})})
            if not isinstance(r.get("nextLink"), str) or not r["nextLink"]:
                break
            nxt = self._same_origin(r["nextLink"])
        return sorted(out, key=lambda v: v["created"])


class _AzureBackend(ICliSecretBackend):
    id = AZURE_BACKEND_ID
    title = "Azure Key Vault"
    description = "The secrets of an Azure Key Vault, read with an app registration (client credentials)"
    capabilities = CliSecretBackendCapabilities(write=True, versions=True, list=True)

    def __init__(self, now: Callable[[], float]) -> None:
        self.settings = azure_setting_definitions()
        self._now = now

    def connect(self, settings: dict[str, Any], context: CliSecretBackendContext) -> Any:
        return _AzureClient(_config_of(settings), context, self._now)


def azure_key_vault_backend(now: Optional[Callable[[], float]] = None) -> ICliSecretBackend:
    """The backend ``azure-key-vault``.  ``now`` is the clock, in ms (a test's own)."""
    return _AzureBackend(now or (lambda: time.time() * 1000))
