"""The Plugin store client other plugins use (``services.get("plugin-store")``): the download guard, the store's JSON, the integrity and the strict reader.
Ported from Node's ``site-themes-from-store.test.ts`` (downloads, redirects, private addresses, env proxies).  The local server lives only inside a test, on
127.0.0.1 and an ephemeral port, and is stopped at the end; nothing leaves the machine."""
from __future__ import annotations

import base64
import hashlib
import http.server
import json
import threading
from types import SimpleNamespace
from typing import Any

import pytest

from qodalis_server_admin.services.console_marketplace import ConsoleMarketplaceError, MarketplaceResponse
from qodalis_server_admin.services.npm_tarball import TarballError
from qodalis_server_admin.services.plugin_store_api import (
    PluginStoreApi,
    env_proxy_configured,
    is_private_address,
    parse_download_address,
)
from qodalis_server_admin.services.server_plugin_marketplace import (
    ServerPluginMarketplace,
    ServerPluginMarketplaceDeps,
    ServerPluginMarketplaceOptions,
)

STORE = "https://market.test"
REG = "https://registry.test"
TARBALL = f"{REG}/-/tarballs/x.tgz"


# ------------------------------------------------------------------------ a fake network (the injected fetch)


class FakeNet:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.routes: dict[str, MarketplaceResponse] = {}

    async def __call__(self, url: str, headers: Any, timeout: float) -> MarketplaceResponse:
        self.calls.append(url)
        return self.routes.get(url, MarketplaceResponse(404))

    def redirect(self, frm: str, to: str, status: int = 302) -> None:
        self.routes[frm] = MarketplaceResponse(status, b"<html>moved</html>", {"Location": to})

    def serve(self, url: str, body: bytes = b"tar", headers: Any = None) -> None:
        self.routes[url] = MarketplaceResponse(200, body, headers or {})


def api(net: FakeNet, **kw: Any) -> PluginStoreApi:
    return PluginStoreApi(kw.pop("url", STORE), "verified", kw.pop("registry", REG), kw.pop("download_hosts", ()), fetch=net, **kw)


async def refused(client: PluginStoreApi, url: str, max_bytes: int = 1024, **kw: Any) -> str:
    with pytest.raises(ConsoleMarketplaceError) as err:
        await client.download(url, max_bytes, **kw)
    assert err.value.status == 502
    return str(err.value)


# ------------------------------------------------------------------------ downloads through an injected client


async def test_download_from_the_registry_the_store_and_configured_hosts():
    net = FakeNet()
    for url in (TARBALL, f"{STORE}/t.tgz", "https://cdn.test:8443/t.tgz"):
        net.serve(url, b"bytes")
    client = api(net, download_hosts=["cdn.test:8443"])
    for url in (TARBALL, f"{STORE}/t.tgz", "https://cdn.test:8443/t.tgz"):
        assert await client.download(url, 1024) == b"bytes"
    assert "download refused" in await refused(client, "https://cdn.test/t.tgz")  # another port is another host
    net.serve("https://extra.test/t.tgz")
    assert "download refused" in await refused(client, "https://extra.test/t.tgz")
    assert await client.download("https://extra.test/t.tgz", 1024, extra_hosts=["extra.test"]) == b"tar"


async def test_the_default_port_is_the_same_host():
    net = FakeNet()
    net.serve(f"{REG}:443/t.tgz")
    assert await api(net).download(f"{REG}:443/t.tgz", 1024) == b"tar"


@pytest.mark.parametrize("url", [
    "https://evil.test/x.tgz",
    "http://registry.test/x.tgz",
    "https://127.0.0.1/x.tgz",
    "https://[::1]/x.tgz",
    "https://10.0.0.5/theme.tgz",
    "https://2130706433/x.tgz",
    "https://0x7f.1/x.tgz",
    "https://user:pw@registry.test/x.tgz",
    "https://@registry.test/x.tgz",
    "https://registry.test\\@evil.test/x.tgz",
    "https://registry.test./x.tgz",
    "ftp://registry.test/x.tgz",
    "file:///etc/passwd",
    "https://registry.test/a b.tgz",
    "https://registry.test/\u00e9.tgz",
    "https://registry.test:99999/x.tgz",
    "//registry.test/x.tgz",
    "registry.test/x.tgz",
    "",
])
async def test_first_address_refused_without_a_request(url):
    net = FakeNet()
    assert "download refused" in await refused(api(net), url)
    assert net.calls == []


async def test_redirects_to_an_allowed_https_host_are_followed():
    net = FakeNet()
    net.redirect(f"{REG}/hop1", f"{REG}/hop2")
    net.redirect(f"{REG}/hop2", "/hop3")
    net.redirect(f"{REG}/hop3", f"{STORE}/real.tgz")
    net.serve(f"{STORE}/real.tgz", b"ok")
    assert await api(net).download(f"{REG}/hop1", 1024) == b"ok"
    assert len(net.calls) == 4


async def test_redirects_to_another_host_http_ip_credentials_or_too_many_are_refused_and_never_requested():
    net = FakeNet()
    bad = {
        "elsewhere": "https://evil.test/x.tgz",
        "plain-http": "http://registry.test/x.tgz",
        "ip": "https://127.0.0.1/x.tgz",
        "ipv6": "https://[::1]/x.tgz",
        "credentials": "https://user:pw@registry.test/x.tgz",
        "backslash": "https://registry.test\\@evil.test/",
    }
    for name, to in bad.items():
        net.redirect(f"{REG}/start-{name}", to)
    for i in range(6):
        net.redirect(f"{REG}/loop{i}", f"{REG}/loop{i + 1}")
    client = api(net)
    for name in bad:
        message = await refused(client, f"{REG}/start-{name}")
        assert "download refused" in message
        assert "302" not in message and "<html" not in message
    assert "too many redirects" in await refused(client, f"{REG}/loop0")
    assert not [c for c in net.calls if "evil.test" in c or "127.0.0.1" in c or c.startswith("http:") or "::1" in c]
    # a redirect without a location is refused too
    net.routes[f"{REG}/nowhere"] = MarketplaceResponse(301)
    assert "download refused" in await refused(client, f"{REG}/nowhere")


async def test_exactly_three_redirects_are_followed():
    net = FakeNet()
    net.redirect(f"{REG}/a", f"{REG}/b")
    net.redirect(f"{REG}/b", f"{REG}/c")
    net.redirect(f"{REG}/c", f"{REG}/d")
    net.serve(f"{REG}/d", b"four requests")
    assert await api(net).download(f"{REG}/a", 1024) == b"four requests"
    net.redirect(f"{REG}/d", f"{REG}/e")
    net.serve(f"{REG}/e")
    assert "too many redirects" in await refused(api(net), f"{REG}/a")


async def test_http_is_allowed_for_the_first_address_of_an_http_store_only():
    net = FakeNet()
    store = "http://market.test:8120"
    net.serve(f"{store}/t.tgz", b"plain")
    client = api(net, url=store)
    assert await client.download(f"{store}/t.tgz", 1024) == b"plain"
    net.redirect(f"{store}/r", f"{store}/t.tgz")
    assert "download refused" in await refused(client, f"{store}/r")  # a hop must be https
    assert "download refused" in await refused(api(net, url=STORE), f"{store}/t.tgz")


async def test_an_ip_literal_store_is_refused_for_downloads():
    net = FakeNet()
    net.serve("http://127.0.0.1:8120/t.tgz")
    assert "download refused" in await refused(api(net, url="http://127.0.0.1:8120"), "http://127.0.0.1:8120/t.tgz")
    assert net.calls == []


async def test_errors_carry_no_upstream_status_or_body():
    net = FakeNet()
    net.routes[TARBALL] = MarketplaceResponse(500, b"secret internal detail")
    message = await refused(api(net), TARBALL)
    assert message == "download failed: tarball"
    assert "500" not in message and "secret" not in message
    net.routes[TARBALL] = MarketplaceResponse(404)
    assert await refused(api(net), TARBALL) == "download failed: tarball"

    async def boom(url: str, headers: Any, timeout: float) -> MarketplaceResponse:
        raise RuntimeError("connection to 10.1.2.3 failed")

    assert await refused(PluginStoreApi(STORE, "verified", REG, fetch=boom), TARBALL) == "download failed: tarball"


async def test_size_caps():
    net = FakeNet()
    net.serve(TARBALL, b"x" * 100, {"Content-Length": "100"})
    client = api(net)
    assert len(await client.download(TARBALL, 100)) == 100
    assert await refused(client, TARBALL, 99) == "tarball too large"
    net.serve(TARBALL, b"x" * 100, {"content-length": "5000000"})
    assert await refused(client, TARBALL, 1000) == "tarball too large"
    net.serve(TARBALL, b"x" * 100)  # no length: the body itself is counted
    assert await refused(client, TARBALL, 99) == "tarball too large"


# ------------------------------------------------------------------------ the store's JSON through an injected client


async def test_json():
    net = FakeNet()
    base = f"{STORE}/api/v1/qd/marketplace"
    net.serve(f"{base}/resolve?name=a", json.dumps({"matches": []}).encode())
    client = api(net)
    assert await client.json("/resolve?name=a") == {"matches": []}
    assert await client.json("/nothing") is None
    net.routes[f"{base}/moved"] = MarketplaceResponse(302, b"", {"Location": "http://evil.test/"})
    net.serve(f"{base}/html", b"<html>")
    net.routes[f"{base}/err"] = MarketplaceResponse(503)
    for path in ("/moved", "/html", "/err"):
        with pytest.raises(ConsoleMarketplaceError) as err:
            await client.json(path)
        assert (err.value.status, str(err.value)) == (502, "plugin store unreachable")
    for path in ("nopath", "/a b", "/a\\b", "/\u00e9"):
        with pytest.raises(ConsoleMarketplaceError) as err:
            await client.json(path)
        assert err.value.status == 400
    assert "evil.test" not in "".join(net.calls)


# ------------------------------------------------------------------------ private addresses and proxies


@pytest.mark.parametrize("address", [
    "64:ff9b::7f00:1", "64:ff9b::a00:1", "64:ff9b:1::1", "::7f00:1", "::10.0.0.1", "2002:7f00:1::1", "2002:a00:1::", "2001:0:4136:e378:8000:63bf:3fff:fdd2",
    "::ffff:7f00:1", "::ffff:a00:1", "198.18.0.1", "198.19.255.255", "192.0.2.1", "203.0.113.5", "fec0::1", "fe80::1%en0", "2001:db8::1", "zzz",
    "127.0.0.1", "10.1.2.3", "172.16.0.1", "172.31.255.255", "192.168.1.1", "169.254.169.254", "0.0.0.0", "100.64.0.1", "224.0.0.1", "::1", "::",
    "fe80::1", "fd00::1", "fc00::1", "::ffff:127.0.0.1", "::ffff:10.0.0.1", "[::1]", "",
])
def test_private_addresses(address):
    assert is_private_address(address) is True


#: One address inside every special-purpose range of the shared list (the same on all three servers), the embedded IPv4 of the IPv6 forms checked again
SPECIAL_RANGES = [
    "0.1.2.3", "10.255.255.255", "100.127.255.255", "127.255.255.254", "169.254.0.1", "172.20.1.1", "192.0.0.9", "192.0.2.200", "192.88.99.1", "192.168.255.1",
    "198.18.5.5", "198.51.100.7", "203.0.113.250", "239.255.255.255", "240.0.0.1", "255.255.255.255",
    "::", "::1", "::ffff:7f00:1", "::ffff:0:7f00:1", "::ffff:0:10.1.2.3", "::ffff:0:a9fe:a9fe", "64:ff9b::a00:1", "64:ff9b:1:0:0:0:c0a8:1", "100::1", "100:0:0:0:ffff::1",
    "2001::1", "2001:0:0:1::1", "2001:db8::5", "2002:c0a8:101::", "fc00::1", "fdff::1", "fe80::5", "febf::1", "ff02::1", "ffff::1",
]


@pytest.mark.parametrize("address", SPECIAL_RANGES)
def test_every_special_purpose_range_is_refused(address):
    assert is_private_address(address) is True, address


@pytest.mark.parametrize("address", ["::ffff:0:808:808", "::ffff:0:8.8.8.8", "100:1::1", "192.88.100.1", "192.88.98.255", "2606:4700::1"])
def test_neighbours_of_the_ranges_and_translated_public_addresses_stay_allowed(address):
    assert is_private_address(address) is False, address


@pytest.mark.parametrize("address", [
    "64:ff9b::808:808", "2002:808:808::1", "::ffff:808:808", "198.20.0.1", "2606:4700::1", "8.8.8.8", "172.32.0.1", "1.1.1.1", "2606:4700:4700::1111", "::ffff:8.8.8.8",
])
def test_public_addresses(address):
    assert is_private_address(address) is False


def test_env_proxy_configured():
    assert env_proxy_configured("https", "registry.test", {}) is False
    assert env_proxy_configured("https", "registry.test", {"HTTPS_PROXY": "http://p:3128"}) is True
    assert env_proxy_configured("https", "registry.test", {"https_proxy": "http://p:3128"}) is True
    assert env_proxy_configured("https", "registry.test", {"ALL_PROXY": "http://p:3128"}) is True
    assert env_proxy_configured("https", "registry.test", {"HTTP_PROXY": "http://p:3128"}) is False
    assert env_proxy_configured("http", "registry.test", {"HTTP_PROXY": "http://p:3128"}) is True
    assert env_proxy_configured("https", "registry.test", {"HTTPS_PROXY": "", "ALL_PROXY": ""}) is False
    assert env_proxy_configured("https", "registry.test", {"HTTPS_PROXY": "http://p:3128", "NO_PROXY": "registry.test"}) is False
    assert env_proxy_configured("https", "a.registry.test", {"HTTPS_PROXY": "http://p:3128", "NO_PROXY": ".registry.test"}) is False
    assert env_proxy_configured("https", "registry.test", {"HTTPS_PROXY": "http://p:3128", "NO_PROXY": "*"}) is False
    assert env_proxy_configured("https", "registry.test", {"HTTPS_PROXY": "http://p:3128", "NO_PROXY": "other.test"}) is True


def test_parse_download_address():
    t = parse_download_address("HTTPS://Registry.Test:443/a/b.tgz?x=1#frag")
    assert t is not None and (t.host, t.hostname, t.port, t.request) == ("registry.test", "registry.test", 443, "/a/b.tgz?x=1")
    t = parse_download_address("http://localhost:8120")
    assert t is not None and (t.host, t.request) == ("localhost:8120", "/")
    assert parse_download_address(None) is None


# ------------------------------------------------------------------------ the real transport against a local server


class Local:
    """A server on 127.0.0.1 and an ephemeral port: ``routes`` maps a path to ``(status, headers, body)``; ``hits`` are the paths asked for."""

    def __init__(self) -> None:
        self.routes: dict[str, tuple[int, dict[str, str], bytes]] = {}
        self.hits: list[str] = []
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                owner.hits.append(self.path)
                status, headers, body = owner.routes.get(self.path, (404, {}, b""))
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass

            def log_message(self, *args: Any) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> "Local":
        self.thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)


LOOPBACK = lambda host, port: ["127.0.0.1"]  # noqa: E731


def real(local: Local, **kw: Any) -> PluginStoreApi:
    return PluginStoreApi(f"http://store.test:{local.port}", "verified", REG, resolver=kw.pop("resolver", LOOPBACK), timeout=5.0, **kw)


async def test_real_transport_downloads_from_the_stores_own_host_through_the_checked_address():
    with Local() as local:
        local.routes["/t.tgz"] = (200, {"Content-Length": "5"}, b"bytes")
        client = real(local)  # store.test is not a real name: the connection goes to the address the resolver gave
        assert await client.download(f"http://store.test:{local.port}/t.tgz", 100) == b"bytes"
        assert local.hits == ["/t.tgz"]
        with pytest.raises(ConsoleMarketplaceError):
            await client.download(f"http://store.test:{local.port}/missing.tgz", 100)


async def test_real_transport_with_the_default_resolver_and_localhost():
    with Local() as local:
        local.routes["/t.tgz"] = (200, {}, b"bytes")
        client = PluginStoreApi(f"http://localhost:{local.port}", "verified", REG, timeout=5.0)
        assert await client.download(f"http://localhost:{local.port}/t.tgz", 100) == b"bytes"


async def test_real_transport_caps_by_content_length_before_reading_and_while_streaming():
    with Local() as local:
        local.routes["/big-length"] = (200, {"Content-Length": "999999999"}, b"tiny")
        local.routes["/stream"] = (200, {}, b"x" * 300_000)
        client = real(local)
        assert await refused(client, f"http://store.test:{local.port}/big-length", 1000) == "tarball too large"
        assert await refused(client, f"http://store.test:{local.port}/stream", 100_000) == "tarball too large"
        assert len(await client.download(f"http://store.test:{local.port}/stream", 400_000)) == 300_000


async def test_real_transport_never_follows_a_redirect_by_itself_and_checks_each_hop():
    with Local() as local:
        base = f"http://store.test:{local.port}"
        local.routes["/real.tgz"] = (200, {}, b"ok")
        local.routes["/hop"] = (302, {"Location": f"{base}/real.tgz"}, b"<html>")
        local.routes["/to-elsewhere"] = (302, {"Location": "https://evil.test/x.tgz"}, b"")
        local.routes["/to-ip"] = (302, {"Location": f"https://127.0.0.1:{local.port}/real.tgz"}, b"")
        client = real(local)
        for path in ("/hop", "/to-elsewhere", "/to-ip"):
            message = await refused(client, f"{base}{path}")
            assert "download refused" in message and "302" not in message and "<html" not in message
        assert local.hits == ["/hop", "/to-elsewhere", "/to-ip"]  # the targets were never asked for


async def test_real_transport_refuses_a_name_that_resolves_to_a_private_address_before_connecting():
    with Local() as local:
        local.routes["/t.tgz"] = (200, {}, b"bytes")
        calls: list[str] = []

        def resolver(host: str, port: int) -> list[str]:
            calls.append(host)
            return {"registry.test": ["127.0.0.1"], "mixed.test": ["8.8.8.8", "10.0.0.5"], "meta.test": ["169.254.169.254"], "v6.test": ["::1"]}[host]

        client = PluginStoreApi(f"http://store.test:{local.port}", "verified", "https://registry.test", ["mixed.test", "meta.test", "v6.test"], resolver=resolver, timeout=5.0)
        for host in ("registry.test", "mixed.test", "meta.test", "v6.test"):
            assert await refused(client, f"https://{host}/t.tgz") == "download refused: the host resolves to a private address"
        assert calls == ["registry.test", "mixed.test", "meta.test", "v6.test"]
        assert local.hits == []


async def test_real_transport_a_host_that_does_not_resolve_is_a_plain_failure():
    def resolver(host: str, port: int) -> list[str]:
        raise OSError("no such host")

    client = PluginStoreApi("https://market.test", "verified", REG, resolver=resolver, timeout=5.0)
    assert await refused(client, TARBALL) == "download failed: the host cannot be resolved"


async def test_real_transport_refuses_under_an_environment_proxy_except_for_the_stores_own_host(monkeypatch):
    with Local() as local:
        local.routes["/t.tgz"] = (200, {}, b"bytes")
        asked: list[str] = []

        def resolver(host: str, port: int) -> list[str]:
            asked.append(host)
            return ["127.0.0.1"]

        monkeypatch.setenv("HTTPS_PROXY", "http://proxy.test:3128")
        monkeypatch.setenv("HTTP_PROXY", "http://proxy.test:3128")
        client = PluginStoreApi(f"http://store.test:{local.port}", "verified", "https://registry.test", resolver=resolver, timeout=5.0)
        message = await refused(client, "https://registry.test/t.tgz")
        assert "environment proxy" in message
        assert asked == []
        assert await client.download(f"http://store.test:{local.port}/t.tgz", 100) == b"bytes"


async def test_real_transport_json():
    with Local() as local:
        base = "/api/v1/qd/marketplace"
        local.routes[f"{base}/resolve?name=a"] = (200, {"Content-Type": "application/json"}, b'{"matches": []}')
        local.routes[f"{base}/moved"] = (302, {"Location": "http://evil.test/"}, b"")
        local.routes[f"{base}/html"] = (200, {}, b"<html>")
        local.routes[f"{base}/err"] = (500, {}, b"internal detail")
        client = real(local)
        assert await client.json("/resolve?name=a") == {"matches": []}
        assert await client.json("/nothing") is None
        for path in ("/moved", "/html", "/err"):
            with pytest.raises(ConsoleMarketplaceError) as err:
                await client.json(path)
            assert (err.value.status, str(err.value)) == (502, "plugin store unreachable")
        assert not any("evil" in h for h in local.hits)


async def test_real_transport_unreachable_store():
    client = PluginStoreApi("http://store.test:1", "verified", REG, resolver=LOOPBACK, timeout=2.0)
    with pytest.raises(ConsoleMarketplaceError) as err:
        await client.json("/resolve")
    assert str(err.value) == "plugin store unreachable"


# ------------------------------------------------------------------------ bytes


def test_integrity_is_sha512_in_npms_form():
    digest = hashlib.sha512(b"abc").digest()
    assert PluginStoreApi.integrity(b"abc") == "sha512-" + base64.b64encode(digest).decode()
    assert PluginStoreApi.integrity(b"abc") == PluginStoreApi.integrity(bytearray(b"abc"))


def _vector(name: str) -> bytes:
    import os

    with open(os.path.join(os.path.dirname(__file__), "fixtures", "site", "npm-tarballs.json"), encoding="utf-8") as f:
        case = next(c for c in json.load(f)["cases"] if c["name"] == name)
    return base64.b64decode(case["gzipBase64"])


def test_unpack_uses_the_strict_reader():
    unpacked = PluginStoreApi.unpack(_vector("minimal"), 1024 * 1024)
    assert unpacked.root == "package/" and unpacked.files
    for name, code in (("pax path", "pax_path"), ("symbolic link", "link"), ("GNU long name (L)", "gnu_long_name"), ("not gzip", "bad_gzip")):
        with pytest.raises(TarballError) as err:
            PluginStoreApi.unpack(_vector(name), 1024 * 1024)
        assert err.value.code == code
    with pytest.raises(TarballError) as err:
        PluginStoreApi.unpack(_vector("minimal"), 100)
    assert err.value.code == "too_large"


# ------------------------------------------------------------------------ the marketplace shares it


def test_the_server_marketplace_builds_the_store_api_from_its_options():
    options = ServerPluginMarketplaceOptions(url="http://localhost:8120", install="listed", npm_registry="https://npm.example.test/", download_hosts=["cdn.example.test"], timeout=7.0)
    marketplace = ServerPluginMarketplace(options, ServerPluginMarketplaceDeps(plugins=SimpleNamespace(), installed_plugins=lambda: []))
    client = marketplace.store_api()
    assert marketplace.store_api() is client
    assert (client.url, client.install) == ("http://localhost:8120", "listed")
    assert marketplace.npm_registry == "https://npm.example.test"
    assert client._hosts == {"localhost:8120", "npm.example.test", "cdn.example.test"}
    with pytest.raises(ValueError):
        ServerPluginMarketplace(ServerPluginMarketplaceOptions(npm_registry="ftp://x"), ServerPluginMarketplaceDeps(plugins=SimpleNamespace(), installed_plugins=lambda: []))
