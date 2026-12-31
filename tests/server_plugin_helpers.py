"""Server plugins in tests: the fixture plugin (``tests/fixtures/server_plugin_hello``) as an installed package or a
wheel, a fake pip that installs wheels by unzipping them, and the fake marketplace and PyPI of the server
marketplace (no network, no pip)."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import shutil
import sys
import zipfile
from typing import Any, Optional

from qodalis_server_admin import MarketplaceResponse, PipRunResult

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "server_plugin_hello")
HELLO_PACKAGE = "qd-hello-plugin"
HELLO_MODULE = "qd_hello_plugin"
HELLO_VERSION = "1.2.0"
MARKET = "https://market.test"
API = f"{MARKET}/api/v1/qd/marketplace"
PYPI = "https://pypi.test"
FILES = "https://files.test"
SERVER_VERSION = "1.0.0b31"


def metadata_text(version: str = HELLO_VERSION, requires: Optional[list[str]] = None, name: str = HELLO_PACKAGE) -> str:
    """The fixture's METADATA with another version or other requirements."""
    lines = [
        "Metadata-Version: 2.1", f"Name: {name}", f"Version: {version}",
        "Summary: A tiny server plugin installed at runtime (loader tests)",
    ]
    reqs = ["qodalis-server-abstractions>=1.0.0b7", "fastapi>=0.100"] if requires is None else requires
    lines += [f"Requires-Dist: {r}" for r in reqs]
    return "\n".join(lines) + "\n"


def entry_points_text() -> str:
    with open(os.path.join(FIXTURE, "entry_points.txt"), encoding="utf-8") as f:
        return f.read()


def install_fixture(plugins_dir: str, version: str = HELLO_VERSION, entry_points: Optional[str] = None) -> None:
    """The fixture package as ``pip install --target`` leaves it: the module and its ``.dist-info`` (with RECORD)."""
    os.makedirs(plugins_dir, exist_ok=True)
    target = os.path.join(plugins_dir, HELLO_MODULE)
    shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(os.path.join(FIXTURE, HELLO_MODULE), target, ignore=shutil.ignore_patterns("__pycache__"))
    info = os.path.join(plugins_dir, f"{HELLO_MODULE}-{version}.dist-info")
    os.makedirs(info, exist_ok=True)
    files = {
        "METADATA": metadata_text(version),
        "entry_points.txt": entry_points_text() if entry_points is None else entry_points,
    }
    for name, text in files.items():
        with open(os.path.join(info, name), "w", encoding="utf-8") as f:
            f.write(text)
    record = [f"{HELLO_MODULE}/{n},," for n in os.listdir(target) if n.endswith(".py")]
    record += [f"{HELLO_MODULE}-{version}.dist-info/{n},," for n in (*files, "RECORD")]
    with open(os.path.join(info, "RECORD"), "w", encoding="utf-8") as f:
        f.write("\n".join(record) + "\n")


def write_installed(plugins_dir: str, records: list[dict[str, Any]]) -> None:
    os.makedirs(plugins_dir, exist_ok=True)
    with open(os.path.join(plugins_dir, "installed.json"), "w", encoding="utf-8") as f:
        json.dump({"plugins": records}, f)


def read_installed(plugins_dir: str) -> list[dict[str, Any]]:
    with open(os.path.join(plugins_dir, "installed.json"), encoding="utf-8") as f:
        return json.load(f)["plugins"]


def hello_record(**extra: Any) -> dict[str, Any]:
    return {"name": "hello", "package": HELLO_PACKAGE, "version": HELLO_VERSION, "integrity": "sha256-x", **extra}


#: The modules of the plugins of the dependency tests (``qd-deps-<name>``).
DEPS_MODULE_PREFIX = "qd_deps_"


def forget_fixture_modules() -> None:
    """Drops the fixture's imported modules and the plugins directories from ``sys.path`` (each test has its own)."""
    for name in [
        m for m in sys.modules
        if m == HELLO_MODULE or m.startswith(HELLO_MODULE + ".") or m.startswith(DEPS_MODULE_PREFIX)
    ]:
        del sys.modules[name]
    sys.path[:] = [p for p in sys.path if not p.endswith("server-plugins")]


def make_wheel(
    version: str = HELLO_VERSION, *, requires: Optional[list[str]] = None, entry_points: Optional[str] = None,
    name: str = HELLO_PACKAGE,
) -> bytes:
    """A wheel of the fixture plugin."""
    out = io.BytesIO()
    info = f"{HELLO_MODULE}-{version}.dist-info"
    with zipfile.ZipFile(out, "w") as z:
        module_dir = os.path.join(FIXTURE, HELLO_MODULE)
        names: list[str] = []
        for n in sorted(os.listdir(module_dir)):
            if n.endswith(".py"):
                with open(os.path.join(module_dir, n), encoding="utf-8") as f:
                    z.writestr(f"{HELLO_MODULE}/{n}", f.read())
                names.append(f"{HELLO_MODULE}/{n}")
        z.writestr(f"{info}/METADATA", metadata_text(version, requires, name))
        z.writestr(f"{info}/entry_points.txt", entry_points_text() if entry_points is None else entry_points)
        z.writestr(f"{info}/WHEEL", "Wheel-Version: 1.0\nGenerator: tests\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        names += [f"{info}/METADATA", f"{info}/entry_points.txt", f"{info}/WHEEL", f"{info}/RECORD"]
        z.writestr(f"{info}/RECORD", "\n".join(f"{n},," for n in names) + "\n")
    return out.getvalue()


def deps_package(name: str) -> str:
    """The PyPI distribution of a plugin of the dependency tests."""
    return f"qd-deps-{name}"


def make_deps_wheel(name: str, version: str) -> bytes:
    """A wheel of a small server plugin ``qd-deps-<name>`` (module ``qd_deps_<name>``, entry point ``<name>``,
    no requirements) whose ``create_plugin`` registers nothing."""
    module = DEPS_MODULE_PREFIX + name.replace("-", "_").replace(".", "_")
    info = f"{module}-{version}.dist-info"
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr(f"{module}/__init__.py", "def create_plugin(context):\n    return None\n")
        z.writestr(f"{info}/METADATA", f"Metadata-Version: 2.1\nName: {deps_package(name)}\nVersion: {version}\nSummary: The {name} plugin\n")
        z.writestr(f"{info}/entry_points.txt", f"[qodalis_server.plugins]\n{name} = {module}:create_plugin\n")
        z.writestr(f"{info}/WHEEL", "Wheel-Version: 1.0\nGenerator: tests\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        names = [f"{module}/__init__.py", f"{info}/METADATA", f"{info}/entry_points.txt", f"{info}/WHEEL", f"{info}/RECORD"]
        z.writestr(f"{info}/RECORD", "\n".join(f"{n},," for n in names) + "\n")
    return out.getvalue()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sri(data: bytes) -> str:
    return "sha256-" + base64.b64encode(hashlib.sha256(data).digest()).decode()


def response(status: int, body: Any) -> MarketplaceResponse:
    data = body if isinstance(body, bytes) else body.encode() if isinstance(body, str) else json.dumps(body).encode()
    return MarketplaceResponse(status, data, {"content-length": str(len(data))})


def write_dist(directory: str, name: str, version: str, requires: Optional[list[str]] = None) -> None:
    """A distribution as ``pip install --target`` leaves it: its module (``VERSION``) and ``.dist-info``."""
    module = name.replace("-", "_").lower()
    os.makedirs(os.path.join(directory, module), exist_ok=True)
    with open(os.path.join(directory, module, "__init__.py"), "w") as f:
        f.write(f"VERSION = {version!r}\n")
    info = os.path.join(directory, f"{module}-{version}.dist-info")
    os.makedirs(info, exist_ok=True)
    meta = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n" + "".join(f"Requires-Dist: {r}\n" for r in requires or [])
    with open(os.path.join(info, "METADATA"), "w") as f:
        f.write(meta)
    with open(os.path.join(info, "RECORD"), "w") as f:
        f.write(f"{module}/__init__.py,,\n{module}-{version}.dist-info/METADATA,,\n{module}-{version}.dist-info/RECORD,,\n")


class FakePip:
    """``pip install --target <dir> --no-deps <wheel>`` unzips the wheel there; other installs are recorded (and
    leave a ``.dist-info`` per requirement)."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.fail: Optional[str] = None
        #: The requirements file of the last hash-checked install.
        self.requirements: Optional[str] = None
        #: Extra distributions a dependency install brings (``name``), as pip resolving a tree would.
        self.brings: list[str] = []
        #: Install each pinned requirement at its version (``name==1.2``) with a module saying it, instead of 9.9.9.
        self.exact_versions = False

    async def __call__(self, args: list[str]) -> PipRunResult:
        self.calls.append(list(args))
        if self.fail:
            return PipRunResult(1, "", f"ERROR: {self.fail}")
        target = args[args.index("--target") + 1]
        os.makedirs(target, exist_ok=True)
        wheels = [a for a in args if a.endswith(".whl")]
        if wheels:
            with zipfile.ZipFile(wheels[0]) as z:
                z.extractall(target)
            return PipRunResult(0, "", "")
        reqs = [a for a in args[args.index("--target") + 2:] if not a.startswith("-") and a != ":all:"]
        if "-r" in args:
            path = args[args.index("-r") + 1]
            with open(path, encoding="utf-8") as f:
                self.requirements = f.read()
            reqs = [line.split(" ")[0].replace("==", ">=") for line in self.requirements.splitlines() if line.strip()]
        if self.exact_versions and "-r" in args:
            for line in self.requirements.splitlines():
                if line.strip():
                    name, version = line.split(" ")[0].split("==")
                    write_dist(target, name, version)
            return PipRunResult(0, "", "")
        for req in reqs:
            dist = req.split(">")[0].split("=")[0].split("<")[0].split("[")[0].strip().replace("-", "_")
            os.makedirs(os.path.join(target, f"{dist}-9.9.9.dist-info"), exist_ok=True)
            with open(os.path.join(target, f"{dist}-9.9.9.dist-info", "METADATA"), "w") as f:
                f.write(f"Metadata-Version: 2.1\nName: {dist}\nVersion: 9.9.9\n")
            with open(os.path.join(target, f"{dist}-9.9.9.dist-info", "RECORD"), "w") as f:
                f.write(f"{dist}-9.9.9.dist-info/METADATA,,\n")
        for dist in self.brings:
            os.makedirs(os.path.join(target, f"{dist}-9.9.9.dist-info"), exist_ok=True)
            with open(os.path.join(target, f"{dist}-9.9.9.dist-info", "RECORD"), "w") as f:
                f.write(f"{dist}-9.9.9.dist-info/RECORD,,\n")
        return PipRunResult(0, "", "")


class FakeServerNet:
    """The marketplace's server plugins, PyPI's JSON API and its files, in memory."""

    def __init__(self) -> None:
        self.plugins: dict[str, dict[str, Any]] = {}
        self.releases: dict[tuple[str, str], dict[str, Any]] = {}
        self.files: dict[str, bytes] = {}
        self.calls: list[str] = []
        self.marketplace_down = False
        #: As cli-marketplace PR #6: ``platform`` leaves out the plugins without a package for it (off: the older
        #: marketplace, which lists them all)
        self.platform_filter = False

    def add_pypi(self, name: str, version: str, requires: Optional[list[str]] = None, wheel: bool = True) -> str:
        """A release of a dependency on PyPI (a wheel, or only an sdist): its ``Requires-Dist``; the wheel's sha256."""
        data = f"{name}-{version}".encode()
        module = name.replace("-", "_")
        filename = f"{module}-{version}-py3-none-any.whl" if wheel else f"{module}-{version}.tar.gz"
        self.files[f"{FILES}/{filename}"] = data
        self.releases[(name, version)] = {
            "info": {"name": name, "version": version, "requires_dist": requires or None},
            "urls": [{
                "filename": filename, "url": f"{FILES}/{filename}", "packagetype": "bdist_wheel" if wheel else "sdist",
                "digests": {"sha256": sha256_hex(data)},
            }],
        }
        return sha256_hex(data)

    def publish(
        self, name: str = "hello", *, versions: Optional[list[str]] = None, package: str = HELLO_PACKAGE,
        verified: bool = True, platforms: Optional[list[str]] = None, server_range: Optional[str] = ">=1.0.0b7",
        wheel: Optional[Any] = None, marketplace_integrity: Any = "same", auto_install: Optional[bool] = None,
        needs_configuration: Optional[list[str]] = None, dependencies: Optional[list[dict[str, Any]]] = None,
        marketplace_files: Any = "same",
    ) -> None:
        """A plugin with a Python package (and others listed); each version's wheel on PyPI (``wheel(version)``)."""
        versions = versions or [HELLO_VERSION]
        platforms = platforms or ["node", "python"]
        item: dict[str, Any] = {
            "name": name, "kind": "server", "title": name.title(), "description": f"The {name} plugin", "icon": "👋",
            "publisher": {"name": "acme", "verified": verified},
            "platforms": {
                p: {"package": package if p == "python" else f"@acme/{name}", "registry": p, "latest": versions[-1]}
                for p in platforms
            },
            "versions": [],
        }
        for v in versions:
            data = wheel(v) if wheel else make_wheel(v)
            filename = f"{package.replace('-', '_')}-{v}-py3-none-any.whl"
            url = f"{FILES}/{filename}"
            self.files[url] = data
            self.releases[(package, v)] = {"info": {"name": package, "version": v}, "urls": [{
                "filename": filename, "url": url, "packagetype": "bdist_wheel", "digests": {"sha256": sha256_hex(data)},
            }]}
            for p in platforms:
                record: dict[str, Any] = {"version": v, "platform": p, "status": "listed", "serverRange": server_range}
                if p == "python":
                    record["integrity"] = sri(data) if marketplace_integrity == "same" else marketplace_integrity
                    # As the marketplace: every file of the PyPI release with its hash (``None``: an older one, without)
                    if marketplace_files == "same":
                        record["files"] = [{"path": filename, "integrity": record["integrity"], "size": len(data)}]
                    elif marketplace_files is not None:
                        record["files"] = marketplace_files
                    if auto_install is not None:
                        record["autoInstall"] = auto_install
                        if not auto_install:
                            record["autoInstallReason"] = "needs the host's code"
                    if needs_configuration:
                        record["needsConfiguration"] = needs_configuration
                    if dependencies is not None:
                        record["dependencies"] = dependencies
                item["versions"].append(record)
        self.plugins[name] = item

    def publish_deps(self, name: str, versions: list[dict[str, Any]]) -> None:
        """A plugin of the dependency tests (``qd-deps-<name>``) whose versions declare dependencies as the
        marketplace lists them (``requires``, ``optional``, ``requiresCapability``, ``provides``, ``capabilities``); ``tampered``: the
        wheel served is not the one hashed; ``autoInstall: False``: needs the host's code."""
        from packaging.version import Version

        package = deps_package(name)
        latest = max((v["version"] for v in versions), key=Version)
        item: dict[str, Any] = {
            "name": name, "kind": "server", "title": name.title(), "description": f"The {name} plugin", "icon": "🧩",
            "publisher": {"name": "acme", "verified": True},
            "platforms": {
                "node": {"package": f"@acme/server-plugin-{name}", "registry": "node", "latest": latest},
                "python": {"package": package, "registry": "python", "latest": latest},
            },
            "versions": [],
        }
        for v in versions:
            version = v["version"]
            declared = {k: v[k] for k in ("requires", "optional", "requiresCapability", "provides", "capabilities") if k in v}
            data = make_deps_wheel(name, version)
            filename = f"{DEPS_MODULE_PREFIX}{name.replace('-', '_')}-{version}-py3-none-any.whl"
            url = f"{FILES}/{filename}"
            self.files[url] = data + b"tampered" if v.get("tampered") else data
            self.releases[(package, version)] = {"info": {"name": package, "version": version}, "urls": [{
                "filename": filename, "url": url, "packagetype": "bdist_wheel", "digests": {"sha256": sha256_hex(data)},
            }]}
            for p in ("node", "python"):
                record: dict[str, Any] = {"version": version, "platform": p, "status": "listed", "serverRange": ">=1.0.0b7", **declared}
                if p == "python":
                    record["integrity"] = sri(data)
                    record["files"] = [{"path": filename, "integrity": record["integrity"], "size": len(data)}]
                if v.get("autoInstall") is False:
                    record["autoInstall"] = False
                    record["autoInstallReason"] = "set up in code"
                item["versions"].append(record)
        self.plugins[name] = item

    async def fetch(self, url: str, headers: Any, timeout: float) -> MarketplaceResponse:
        self.calls.append(url)
        if url.startswith(MARKET):
            if self.marketplace_down:
                return response(503, "down")
            from urllib.parse import parse_qs, unquote, urlsplit

            parts = urlsplit(url)
            path = parts.path[len("/api/v1/qd/marketplace"):]
            if path == "/plugins":
                q = parse_qs(parts.query).get("query", [""])[0]
                platform = parse_qs(parts.query).get("platform", [None])[0]

                def view(p: dict[str, Any]) -> dict[str, Any]:
                    # The marketplace's view of the platform asked for (none without one)
                    if not platform:
                        return {}
                    own = p["platforms"].get(platform)
                    if own is None:
                        return {"latest": None, "version": None, "compatible": False, "reason": f"not available for {platform}"}
                    return {"latest": own["latest"], "version": own["latest"], "compatible": True}

                provides = parse_qs(parts.query).get("provides", [None])[0]

                def providing(p: dict[str, Any]) -> bool:
                    # ``provides=``: the plugins whose newest version provides the capability
                    if not provides:
                        return True
                    from packaging.version import Version

                    listed = sorted((v for v in p["versions"] if v.get("status") == "listed"), key=lambda v: Version(v["version"]), reverse=True)
                    return bool(listed) and provides in (listed[0].get("provides") or [])

                items = [
                    {**{k: v for k, v in p.items() if k != "versions"}, **view(p)}
                    for p in self.plugins.values()
                    if (not q or q in p["name"]) and providing(p)
                    and (not platform or not self.platform_filter or platform in p["platforms"])
                ]
                return response(200, {"items": items, "total": len(items), "page": 1, "pageSize": 50})
            if path.startswith("/plugins/"):
                plugin = self.plugins.get(unquote(path[len("/plugins/"):]))
                # As the marketplace: a lookup names the plugin's kind, else 404
                kind = parse_qs(parts.query).get("kind", [None])[0]
                return response(200, plugin) if plugin and kind == plugin["kind"] else response(404, {"error": "not found"})
            return response(404, {"error": "not found"})
        if url.startswith(PYPI):
            parts = url[len(PYPI) + len("/pypi/"):].split("/")
            if len(parts) == 2:  # /pypi/<name>/json: every release's files
                releases = {v: r["urls"] for (n, v), r in self.releases.items() if n == parts[0]}
                return response(200, {"info": {"name": parts[0]}, "releases": releases}) if releases else response(404, {"message": "Not Found"})
            release = self.releases.get((parts[0], parts[1]))
            return response(200, release) if release else response(404, {"message": "Not Found"})
        if url in self.files:
            return response(200, self.files[url])
        return response(404, "not found")
