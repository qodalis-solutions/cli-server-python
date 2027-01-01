#!/usr/bin/env python3
"""Builds and publishes every package of this repository to PyPI, and survives PyPI's limit on new projects.

    python scripts/publish_packages.py                   publish what is missing on PyPI (the release run and the scheduled backfill)
    python scripts/publish_packages.py --plan            print the publish order and check that every plugin with a build-time script is wired
    python scripts/publish_packages.py --plan --check-pypi    the same, and which packages PyPI already has at this version
    python scripts/publish_packages.py --dry-run --only qodalis-server-plugin-audit     build and check, upload nothing

Why a script and not one workflow step per package: PyPI answers ``429 Too many new projects created`` once an account has created
about four new projects within 24 hours.  Uploads to projects that already exist are not limited.  So the script

* goes through the packages dependencies first (the ones most packages depend on first), so the daily slots go to the packages
  others need,
* asks PyPI before building anything and skips what is already there (a run with nothing missing costs a few HTTP requests),
* after the first refusal for a new project builds and tries no other new project in that run (they are ``waiting``), but goes on
  with the projects that exist,
* exits 0 when the only thing left is packages waiting for the limit (a later run, ``publish-backfill.yml``, catches up).

Standard library only, plus ``python -m build``, ``python -m twine`` and ``npm`` for the packages that embed a web build.  Needs Python
3.11+ (``tomllib``) or the ``tomli`` package.  Credentials come from ``TWINE_PASSWORD`` (the API token; ``TWINE_USERNAME`` defaults to
``__token__``) and are never printed.
"""

from __future__ import annotations

import argparse
import dataclasses
import enum
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable, Iterable, Sequence

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10
    try:
        import tomli as tomllib  # type: ignore[no-redef]
    except ModuleNotFoundError:
        tomllib = None  # type: ignore[assignment]

ROOT = Path(__file__).resolve().parent.parent
CORE_DIRS = ("packages/abstractions", ".")
SITE_DIR = "plugins/site"
SITE_THEMES = ("harbor", "lumen", "quill", "atlas", "ember", "folio", "manual", "market", "summit", "verde")
BUILD_SCRIPTS = ("copy_console.py", "copy_portal.py", "pack_themes.py")
PYPI_JSON = "https://pypi.org/pypi/{name}/json"
NEW_PROJECT_LIMIT_HELP = "PyPI's limit on new projects"

# ---------------------------------------------------------------------------------------------------------------------------
# The preparation before a build, by package folder.  What `publish.yml` did step by step before it moved here.
# ---------------------------------------------------------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Prep:
    """What a package needs before ``python -m build`` and what its wheel must contain afterwards.

    ``npm_install``: npm packages installed into the plugin's folder (``--prefix``) that the script copies from.
    ``npm_ci``: ``npm ci`` in the plugin's folder (the version is pinned in its ``package.json``).
    ``script``: the script of the plugin's ``scripts/`` folder that copies the web build into the package.
    ``expect``: files (relative to the plugin folder) that must exist after the script.
    ``themes``: pack the ten site themes from ``@qodalis/site-engine@$SITE_ENGINE_VERSION`` (site plugin).
    ``wheel``: paths that must be in the wheel."""

    script: str
    npm_install: tuple[str, ...] = ()
    npm_ci: bool = False
    expect: tuple[str, ...] = ()
    themes: bool = False
    wheel: tuple[str, ...] = ()


def _console(plugin: str, module: str | None = None, *, wheel: bool = True) -> Prep:
    """A plugin that embeds one Console page: ``@qodalis/console-module-<module>`` copied to ``<package>/console/extension.js``."""
    package = "qodalis_server_" + plugin.replace("-", "_")
    extension = f"{package}/console/extension.js"
    return Prep(
        script="copy_console.py",
        npm_install=(f"@qodalis/console-module-{module or plugin}",),
        expect=(extension,),
        wheel=(extension,) if wheel else (),
    )


PREP: dict[str, Prep] = {
    # The wheels embed the Console's pages of their APIs (console/), from the npm packages of the Console modules
    "plugins/jobs": _console("jobs"),
    "plugins/audit": _console("audit"),
    "plugins/weather": _console("weather"),
    "plugins/docker": _console("docker"),
    "plugins/filesystem": _console("filesystem"),
    "plugins/data-explorer": _console("data-explorer"),
    "plugins/flows": _console("flows"),
    "plugins/tasks": _console("tasks"),
    "plugins/ai": _console("ai"),
    # The users plugin: API tokens, and Users + Account (one build, @qodalis/console-module-users)
    "plugins/users": Prep(
        script="copy_console.py",
        npm_install=("@qodalis/console-module-tokens", "@qodalis/console-module-users"),
        expect=("qodalis_server_users/console/extension.js", "qodalis_server_users/console_users/extension.js"),
        wheel=("qodalis_server_users/console/extension.js", "qodalis_server_users/console_users/extension.js"),
    ),
    "plugins/databases": _console("databases"),
    "plugins/content": _console("content"),
    "plugins/reports": _console("reports"),
    "plugins/messaging": _console("messaging"),
    # The site plugin: the Console's Site page, and the ten bundled themes packed by the engine's command line from the themes/
    # folder of its npm package
    "plugins/site": dataclasses.replace(_console("site"), themes=True),
    # The wheel embeds the Qodalis Console from the npm package pinned in plugins/admin/package.json
    # (@qodalis/console; copy_console.py also takes the old name)
    "plugins/admin": Prep(
        script="copy_console.py",
        npm_ci=True,
        expect=("qodalis_server_admin/console/index.html",),
        wheel=("qodalis_server_admin/console/index.html",),
    ),
    # The wheel embeds the portal site from the npm package @qodalis/server-portal
    "plugins/portal": Prep(
        script="copy_portal.py",
        npm_ci=True,
        expect=("qodalis_server_portal/site/index.html",),
        wheel=("qodalis_server_portal/site/index.html",),
    ),
}

# ---------------------------------------------------------------------------------------------------------------------------
# Packages and their order
# ---------------------------------------------------------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Package:
    name: str
    version: str
    directory: str  # relative to the repository root, "." for the server itself
    requires: tuple[str, ...] = ()  # normalised names of the packages it lists in `dependencies`

    @property
    def short(self) -> str:
        return self.directory.rsplit("/", 1)[-1] if self.directory != "." else self.name


class PublishError(Exception):
    """A step of one package failed (build, a check, npm)."""


class PyPIUnreachable(Exception):
    """PyPI's JSON API could not be reached after retries: the run cannot know what to publish."""


class CycleError(Exception):
    pass


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


_REQ_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def requirement_name(requirement: str) -> str | None:
    match = _REQ_NAME.match(requirement)
    return normalize(match.group(1)) if match else None


def read_package(root: Path, directory: str) -> Package:
    if tomllib is None:
        raise SystemExit("publish_packages.py needs Python 3.11+ or the 'tomli' package (pip install tomli)")
    path = root / directory / "pyproject.toml"
    project = tomllib.loads(path.read_text(encoding="utf-8")).get("project", {})
    if "version" not in project or "name" not in project:
        raise SystemExit(f"{path}: the project needs a static name and version (dynamic versions are not supported here)")
    requires = tuple(n for n in (requirement_name(r) for r in project.get("dependencies", [])) if n)
    return Package(normalize(project["name"]), str(project["version"]), directory, requires)


def discover(root: Path = ROOT) -> list[Package]:
    directories = ["packages/abstractions", "."]
    directories += sorted(f"plugins/{p.parent.name}" for p in (root / "plugins").glob("*/pyproject.toml"))
    return [read_package(root, d) for d in directories]


def order_packages(packages: Sequence[Package], core_dirs: Sequence[str] = CORE_DIRS) -> list[Package]:
    """Dependencies first.  The core packages and what they need come before anything else; among the packages that may go next,
    the one that most packages depend on (directly or not) first, then by name.  Raises :class:`CycleError`."""
    by_name = {p.name: p for p in packages}
    deps = {p.name: {d for d in p.requires if d in by_name and d != p.name} for p in packages}

    def closure(start: Iterable[str]) -> set[str]:
        seen: set[str] = set()
        stack = list(start)
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            stack.extend(deps[current])
        return seen

    dependents = {name: 0 for name in by_name}
    for name in by_name:
        for dep in closure(deps[name]):
            dependents[dep] += 1
    core = closure(p.name for p in packages if p.directory in core_dirs)

    placed: list[Package] = []
    done: set[str] = set()
    remaining = set(by_name)
    while remaining:
        ready = [n for n in remaining if deps[n] <= done]
        if not ready:
            raise CycleError("dependency cycle between: " + ", ".join(sorted(remaining)))
        chosen = min(ready, key=lambda n: (0 if n in core else 1, -dependents[n], n))
        placed.append(by_name[chosen])
        done.add(chosen)
        remaining.discard(chosen)
    return placed


# ---------------------------------------------------------------------------------------------------------------------------
# --plan: is every plugin with a build-time script wired into publishing?
# ---------------------------------------------------------------------------------------------------------------------------


def validate_prep(root: Path, packages: Sequence[Package], prep: dict[str, Prep] | None = None) -> list[str]:
    prep = PREP if prep is None else prep
    problems: list[str] = []
    directories = {p.directory for p in packages}
    for directory in sorted(prep):
        if directory not in directories:
            problems.append(f"PREP names {directory}, which is not a package folder of this repository")
    for package in packages:
        scripts_dir = root / package.directory / "scripts"
        present = [s for s in BUILD_SCRIPTS if (scripts_dir / s).is_file()]
        spec = prep.get(package.directory)
        if spec is None:
            for script in present:
                problems.append(
                    f"{package.directory}/scripts/{script} exists but {package.directory} has no entry in PREP of scripts/publish_packages.py "
                    "(a wheel published from CI would lack what the script copies)"
                )
            continue
        if not (scripts_dir / spec.script).is_file():
            problems.append(f"PREP runs {package.directory}/scripts/{spec.script}, which does not exist")
        wired = {spec.script} | ({"pack_themes.py"} if spec.themes else set())
        for script in present:
            if script not in wired:
                problems.append(f"{package.directory}/scripts/{script} exists but the PREP entry of {package.directory} does not run it")
        if spec.themes and not (scripts_dir / "pack_themes.py").is_file():
            problems.append(f"PREP of {package.directory} packs themes, but {package.directory}/scripts/pack_themes.py does not exist")
        for expected in spec.expect + spec.wheel:
            top = expected.split("/", 1)[0]
            if not (root / package.directory / top).is_dir():
                problems.append(f"PREP of {package.directory} expects {expected}, but the folder {package.directory}/{top} does not exist")
    return problems


def site_engine_version(root: Path = ROOT, env: dict[str, str] | None = None) -> str:
    """The version of ``@qodalis/site-engine`` whose themes are packed.  ``SITE_ENGINE_VERSION`` (the release manager's pin in
    publish.yml) when set, else ``engine_version.txt`` of the site plugin (the version its data came from; the backfill workflow
    sets nothing).  When both exist they must agree."""
    env = os.environ if env is None else env
    file = root / SITE_DIR / "qodalis_server_site" / "engine_version.txt"
    from_file = file.read_text(encoding="utf-8").strip() if file.is_file() else ""
    pinned = (env.get("SITE_ENGINE_VERSION") or "").strip()
    if pinned and from_file and pinned != from_file:
        raise PublishError(
            f"SITE_ENGINE_VERSION is {pinned} but {file.relative_to(root)} says {from_file}: run scripts/sync-site-engine.py for the "
            "pinned engine, or fix the pin in .github/workflows/publish.yml"
        )
    version = pinned or from_file
    if not re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?", version):
        raise PublishError(f"SITE_ENGINE_VERSION is not pinned to a version (got {version!r})")
    return version


# ---------------------------------------------------------------------------------------------------------------------------
# PyPI
# ---------------------------------------------------------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Lookup:
    project_exists: bool
    version_published: bool  # the version has BOTH a wheel and an sdist
    partial: bool = False  # the version has only one of the two (an upload that died half way)


_sleep: Callable[[float], None] = time.sleep


def pypi_lookup(name: str, version: str, *, attempts: int = 4, opener: Callable[..., object] = urllib.request.urlopen) -> Lookup:
    """Ask PyPI's JSON API.  404: the project does not exist.  Else whether *version* has files.  Retries network errors, 5xx and 429;
    raises :class:`PyPIUnreachable` when it keeps failing (the run must not guess)."""
    url = PYPI_JSON.format(name=name)
    last = "no attempt"
    for attempt in range(attempts):
        request = urllib.request.Request(url, headers={"User-Agent": "qodalis-server-publish-script", "Accept": "application/json"})
        try:
            with opener(request, timeout=20) as response:  # type: ignore[operator]
                data = json.loads(response.read().decode("utf-8"))  # type: ignore[attr-defined]
            files = (data.get("releases") or {}).get(version) or []
            kinds = {f.get("packagetype") for f in files if not f.get("yanked")}
            complete = {"bdist_wheel", "sdist"} <= kinds
            return Lookup(True, complete, partial=bool(files) and not complete)
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return Lookup(False, False)
            last = f"HTTP {error.code}"
        except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError, OSError) as error:
            last = f"{type(error).__name__}: {error}"
        if attempt < attempts - 1:
            _sleep(2 * 3**attempt)
    raise PyPIUnreachable(f"PyPI's JSON API for {name} failed {attempts} times ({last})")


class Outcome(enum.Enum):
    OK = "ok"
    NEW_PROJECT_LIMIT = "new-project-limit"  # 429 Too many new projects created
    RATE_LIMITED = "rate-limited"  # any other 429
    TRANSIENT = "transient"  # 5xx, network
    FAILED = "failed"  # 400, 401, 403, ...


@dataclasses.dataclass(frozen=True)
class UploadResult:
    outcome: Outcome
    output: str = ""
    retry_after: float | None = None
    inferred: bool = False  # NEW_PROJECT_LIMIT concluded from a bare 429 on a project that does not exist, not read from the response


_HTTP_ERROR = re.compile(r"HTTPError:\s*(\d{3})")
_STATUS_WORDS = re.compile(r"\b([45]\d\d)\s+(?:Too|Bad|Forbidden|Unauthorized|Not|Internal|Service|Gateway|Client|Server)", re.I)
_RETRY_AFTER = re.compile(r"Retry-After:\s*(\d+)", re.I)
_TRANSPORT = re.compile(r"ConnectionError|ConnectTimeout|ReadTimeout|Max retries exceeded|Connection aborted|RemoteDisconnected|Temporary failure", re.I)


def classify_twine_output(returncode: int, text: str) -> UploadResult:
    """Read what ``twine upload`` printed.  PyPI's refusal of a new project is an HTTP 429 whose reason is "Too many new projects created"."""
    if returncode == 0:
        return UploadResult(Outcome.OK, text)
    match = _HTTP_ERROR.search(text) or _STATUS_WORDS.search(text)
    status = int(match.group(1)) if match else None
    after = _RETRY_AFTER.search(text)
    retry_after = float(after.group(1)) if after else None
    if "too many new projects" in text.lower() and status in (429, None):
        return UploadResult(Outcome.NEW_PROJECT_LIMIT, text)
    if status == 429:
        return UploadResult(Outcome.RATE_LIMITED, text, retry_after)
    if status is not None and status >= 500:
        return UploadResult(Outcome.TRANSIENT, text, retry_after)
    if status is None and _TRANSPORT.search(text):
        return UploadResult(Outcome.TRANSIENT, text)
    return UploadResult(Outcome.FAILED, text)


def upload_with_retries(
    upload_once: Callable[[], UploadResult], *, project_exists: bool, retries: int = 2, sleep: Callable[[float], None] | None = None
) -> UploadResult:
    """Upload, retrying rate limits and transport errors with backoff (``Retry-After`` honoured, at most two minutes).  The refusal of a
    new project is final; for a project that exists the same words are just another 429 and are retried."""
    sleep = sleep or _sleep
    result = upload_once()
    if not project_exists:
        # Without twine's --verbose the body that names the limit is not printed; a bare 429 on a project that does not exist is
        # PyPI's limit on new projects.  One retry, so a passing rate limit is not mistaken for it, and not more: every new project
        # that burned retries would delay the run.
        if result.outcome in (Outcome.RATE_LIMITED, Outcome.TRANSIENT):
            sleep(min(120.0, result.retry_after if result.retry_after is not None else 15.0))
            result = upload_once()
        if result.outcome is Outcome.RATE_LIMITED:
            return UploadResult(Outcome.NEW_PROJECT_LIMIT, result.output, result.retry_after, inferred=True)
        return result
    for attempt in range(retries):
        retryable = result.outcome in (Outcome.RATE_LIMITED, Outcome.TRANSIENT) or (
            result.outcome is Outcome.NEW_PROJECT_LIMIT and project_exists
        )
        if not retryable:
            break
        sleep(min(120.0, result.retry_after if result.retry_after is not None else 15.0 * 3**attempt))
        result = upload_once()
    if result.outcome is Outcome.NEW_PROJECT_LIMIT and project_exists:
        return UploadResult(Outcome.RATE_LIMITED, result.output, result.retry_after)
    return result


# ---------------------------------------------------------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------------------------------------------------------


class Status(enum.Enum):
    PUBLISHED = "published"
    ON_PYPI = "already on PyPI"
    WAITING = "waiting for PyPI's new-project limit"
    FAILED = "failed"
    DRY_RUN = "dry run: would upload"


@dataclasses.dataclass
class Result:
    package: Package
    status: Status
    note: str = ""


def run_packages(
    ordered: Sequence[Package],
    *,
    lookup: Callable[[Package], Lookup],
    build: Callable[[Package], Path],
    upload: Callable[[Package, Path], UploadResult],
    dry_run: bool = False,
    max_new: int | None = None,
    log: Callable[[str], None] = print,
) -> list[Result]:
    """Go through *ordered* (dependencies first).  PyPI refuses new projects after the first few of a day: after the first refusal no
    other new project is built or tried (``waiting``); projects that exist still go."""
    results: list[Result] = []
    on_pypi: set[str] = set()
    names = {p.name for p in ordered}
    limit_hit = False
    new_tried = 0
    for package in ordered:
        label = f"{package.name} {package.version}"
        info = lookup(package)
        if info.version_published:
            log(f"{label}: already on PyPI")
            on_pypi.add(package.name)
            results.append(Result(package, Status.ON_PYPI))
            continue
        is_new = not info.project_exists
        if is_new and limit_hit:
            log(f"{label}: waiting (PyPI refused a new project earlier in this run)")
            results.append(Result(package, Status.WAITING, "a new project; PyPI refused one earlier in this run"))
            continue
        if is_new and max_new is not None and new_tried >= max_new:
            log(f"{label}: waiting (--max-new {max_new} reached)")
            results.append(Result(package, Status.WAITING, f"a new project; --max-new {max_new} reached"))
            continue
        missing = sorted(d for d in package.requires if d in names and d not in on_pypi)
        notes = []
        if info.partial:
            notes.append("completing a partial upload (PyPI has only one of the wheel and the sdist)")
        if missing and not is_new:
            notes.append("depends on " + ", ".join(missing) + ", not on PyPI at this version")
        note = "; ".join(notes)
        try:
            dist = build(package)
        except PublishError as error:
            log(f"{label}: FAILED: {error}")
            results.append(Result(package, Status.FAILED, str(error)))
            continue
        if dry_run:
            log(f"{label}: built, would upload from {dist}")
            results.append(Result(package, Status.DRY_RUN, note or ("a new project" if is_new else "")))
            continue
        if is_new:
            new_tried += 1
        result = upload_with_retries(lambda p=package, d=dist: upload(p, d), project_exists=not is_new)
        if result.outcome is Outcome.OK:
            log(f"{label}: published")
            on_pypi.add(package.name)
            results.append(Result(package, Status.PUBLISHED, note))
        elif result.outcome is Outcome.NEW_PROJECT_LIMIT:
            limit_hit = True
            log(f"{label}: PyPI refused a new project (429 Too many new projects created); no other new project is tried in this run")
            why = "PyPI refused this new project (429)"
            if result.inferred:
                why += "; the response did not name the limit, a 429 on a new project is taken for it"
            results.append(Result(package, Status.WAITING, why))
        else:
            reason = {
                Outcome.RATE_LIMITED: "429 from PyPI after retries",
                Outcome.TRANSIENT: "PyPI or the network kept failing after retries",
            }.get(result.outcome, "upload refused")
            log(f"{label}: FAILED: {reason}")
            results.append(Result(package, Status.FAILED, reason))
    return results


# ---------------------------------------------------------------------------------------------------------------------------
# The real steps: prepare, build, check, upload
# ---------------------------------------------------------------------------------------------------------------------------


def run_command(command: Sequence[str], *, cwd: Path, env: dict[str, str] | None = None, secrets: Sequence[str] = ()) -> tuple[int, str]:
    """Run, print the output (secrets masked) and return (exit code, output)."""
    try:
        process = subprocess.run(list(command), cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False)
    except FileNotFoundError as error:
        return 127, f"{command[0]}: command not found ({error})"
    output = process.stdout or ""
    for secret in secrets:
        if secret:
            output = output.replace(secret, "***")
    if output.strip():
        print(output.rstrip())
    return process.returncode, output


def _step(command: Sequence[str], *, cwd: Path, what: str) -> None:
    code, output = run_command(command, cwd=cwd)
    if code != 0:
        tail = "\n".join(output.strip().splitlines()[-8:])
        raise PublishError(f"{what} failed (exit {code})" + (f": {tail}" if tail else ""))


def prepare(package: Package, root: Path = ROOT, env: dict[str, str] | None = None) -> None:
    """The preparation of *package* from PREP, run only for a package that is about to be built."""
    spec = PREP.get(package.directory)
    if spec is None:
        return
    folder = root / package.directory
    if spec.npm_install:
        _step(["npm", "install", "--no-save", "--no-package-lock", "--ignore-scripts", "--prefix", str(folder), *spec.npm_install],
              cwd=root, what="npm install " + " ".join(spec.npm_install))
    if spec.npm_ci:
        _step(["npm", "ci", "--ignore-scripts", "--prefix", str(folder)], cwd=root, what=f"npm ci in {package.directory}")
    _step([sys.executable, str(folder / "scripts" / spec.script)], cwd=root, what=f"{package.directory}/scripts/{spec.script}")
    for expected in spec.expect:
        if not (folder / expected).is_file():
            raise PublishError(f"{package.directory}/{expected} is missing after {spec.script}")
    if spec.themes:
        version = site_engine_version(root, env)
        engine_dir = Path(tempfile.mkdtemp(prefix="site-engine-"))
        try:
            _step(["npm", "install", "--no-save", "--no-package-lock", "--ignore-scripts", "--prefix", str(engine_dir),
                   f"@qodalis/site-engine@{version}"], cwd=root, what=f"npm install @qodalis/site-engine@{version}")
            _step([sys.executable, str(folder / "scripts" / "pack_themes.py"), "--engine",
                   str(engine_dir / "node_modules" / "@qodalis" / "site-engine")], cwd=root, what="pack_themes.py")
        finally:
            shutil.rmtree(engine_dir, ignore_errors=True)


def check_wheel(package: Package, wheel: Path) -> None:
    """What the workflow did with ``python -m zipfile -l <wheel> | grep -q <path>`` (and the ten themes of the site plugin)."""
    spec = PREP.get(package.directory)
    if spec is None:
        return
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
    for path in spec.wheel:
        if not any(path in name for name in names):
            raise PublishError(f"{wheel.name} does not contain {path}")
    if spec.themes:
        for theme in SITE_THEMES:
            pattern = re.compile(rf"qodalis_server_site/bundled_themes/{theme}-[0-9][^/]*\.zip")
            if not any(pattern.search(name) for name in names):
                raise PublishError(f"theme {theme} is missing from the wheel")


def build_package(package: Package, root: Path = ROOT, env: dict[str, str] | None = None) -> Path:
    prepare(package, root, env)
    out = root / "dist-publish" / package.name
    shutil.rmtree(out, ignore_errors=True)
    _step([sys.executable, "-m", "build", str(root / package.directory), "--outdir", str(out)], cwd=root, what=f"python -m build {package.directory}")
    wheels = sorted(out.glob("*.whl"))
    if len(wheels) != 1 or not list(out.glob("*.tar.gz")):
        raise PublishError(f"the build of {package.name} left {[p.name for p in out.iterdir()]} (expected one wheel and one sdist)")
    check_wheel(package, wheels[0])
    return out


def twine_upload(package: Package, dist: Path, root: Path = ROOT, env: dict[str, str] | None = None) -> UploadResult:
    env = dict(os.environ if env is None else env)
    env.setdefault("TWINE_USERNAME", "__token__")
    password = env.get("TWINE_PASSWORD", "")
    if not password:
        return UploadResult(Outcome.FAILED, "TWINE_PASSWORD (the PyPI API token) is not set")
    files = sorted(str(p) for p in dist.iterdir() if p.suffix == ".whl" or p.name.endswith(".tar.gz"))
    code, output = run_command([sys.executable, "-m", "twine", "upload", "--non-interactive", "--skip-existing", "--verbose", *files],
                               cwd=root, env=env, secrets=[password])
    return classify_twine_output(code, output)


# ---------------------------------------------------------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------------------------------------------------------


def render_table(results: Sequence[Result]) -> str:
    rows = ["| Package | Version | Status | Note |", "| --- | --- | --- | --- |"]
    for r in results:
        rows.append(f"| {r.package.name} | {r.package.version} | {r.status.value} | {r.note} |")
    counts: dict[Status, int] = {}
    for r in results:
        counts[r.status] = counts.get(r.status, 0) + 1
    totals = ", ".join(f"{n} {s.value}" for s, n in counts.items())
    return "\n".join(rows) + f"\n\n{len(results)} packages: {totals}\n"


def report(results: Sequence[Result], *, core_published: bool, env: dict[str, str] | None = None) -> None:
    env = os.environ if env is None else env
    table = render_table(results)
    print("\n" + table)
    waiting = [r.package.name for r in results if r.status is Status.WAITING]
    failed = [r for r in results if r.status is Status.FAILED]
    if waiting:
        print(f"::warning::{len(waiting)} packages wait for PyPI's limit on new projects; the scheduled 'Publish backfill' uploads them: " + ", ".join(waiting))
    for r in failed:
        print(f"::error::{r.package.name} {r.package.version} was not published: {r.note}")
    summary = env.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write("## Publish to PyPI\n\n" + table)
            if waiting:
                handle.write(f"\n**Waiting for PyPI's limit on new projects ({len(waiting)}):** " + ", ".join(waiting) + "\n")
    write_core_output(core_published, env)


def write_core_output(core_published: bool, env: dict[str, str] | None = None) -> None:
    env = os.environ if env is None else env
    path = env.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"core_published={'true' if core_published else 'false'}\n")


# ---------------------------------------------------------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------------------------------------------------------


def select(ordered: Sequence[Package], only: Sequence[str]) -> list[Package]:
    if not only:
        return list(ordered)
    wanted = {normalize(o) for o in only}
    chosen = [p for p in ordered if p.name in wanted or normalize(p.short) in wanted or normalize("qodalis-server-plugin-" + p.short) in wanted]
    unknown = wanted - {n for p in chosen for n in (p.name, normalize(p.short), normalize("qodalis-server-plugin-" + p.short))}
    if unknown:
        raise SystemExit("--only: unknown package(s): " + ", ".join(sorted(unknown)))
    return chosen


def plan(root: Path, check_pypi: bool) -> int:
    packages = discover(root)
    try:
        ordered = order_packages(packages)
    except CycleError as error:
        print(f"::error::{error}")
        return 1
    problems = validate_prep(root, packages)
    try:
        engine = site_engine_version(root)
    except PublishError as error:
        problems.append(str(error))
        engine = "?"
    present = missing = 0
    for number, package in enumerate(ordered, 1):
        state = ""
        if check_pypi:
            found = pypi_lookup(package.name, package.version)
            state = "  on PyPI" if found.version_published else ("  project exists, this version missing" if found.project_exists else "  MISSING (new project)")
            present += found.version_published
            missing += not found.version_published
        prep = " [prep]" if package.directory in PREP else ""
        print(f"{number:2d}. {package.name} {package.version}  ({package.directory}){prep}{state}")
    print(f"\n{len(ordered)} packages; site engine {engine}" + (f"; {present} on PyPI, {missing} to publish" if check_pypi else ""))
    for problem in problems:
        print(f"::error::{problem}")
    return 1 if problems else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--plan", action="store_true", help="print the order and validate the wiring; no network unless --check-pypi")
    parser.add_argument("--check-pypi", action="store_true", help="with --plan: ask PyPI which packages exist")
    parser.add_argument("--dry-run", action="store_true", help="build and check what would be uploaded, upload nothing")
    parser.add_argument("--only", nargs="+", default=[], metavar="NAME", help="only these packages (PyPI name or folder name)")
    parser.add_argument("--max-new", type=int, default=None, metavar="N", help="try at most N new projects in this run")
    parser.add_argument("--force-build", action="store_true", help="with --dry-run: build even what PyPI has (to try the preparation of a published package)")
    args = parser.parse_args(argv)
    if args.force_build and not args.dry_run:
        parser.error("--force-build needs --dry-run")

    if args.plan:
        return plan(ROOT, args.check_pypi)

    packages = discover(ROOT)
    try:
        ordered = order_packages(packages)
    except CycleError as error:
        print(f"::error::{error}")
        return 1
    problems = validate_prep(ROOT, packages)
    if problems:
        for problem in problems:
            print(f"::error::{problem}")
        return 1
    selected = select(ordered, args.only)
    by_name = {p.name: p for p in ordered}
    core = [by_name[p.name] for p in ordered if p.directory in CORE_DIRS]

    results: list[Result] = []
    try:
        results = run_packages(
            selected,
            lookup=(lambda p: Lookup(True, False)) if args.force_build else (lambda p: pypi_lookup(p.name, p.version)),
            build=lambda p: build_package(p),
            upload=lambda p, d: twine_upload(p, d),
            dry_run=args.dry_run,
            max_new=args.max_new,
        )
    except PyPIUnreachable as error:
        print(f"::error::{error}; nothing was guessed, the run fails")
        write_core_output(False)
        return 1
    done = {r.package.name for r in results if r.status in (Status.PUBLISHED, Status.ON_PYPI)}
    try:
        core_published = all(c.name in done or (c.name not in {p.name for p in selected} and pypi_lookup(c.name, c.version).version_published) for c in core)
    except PyPIUnreachable:
        core_published = False
    report(results, core_published=core_published)
    return 1 if any(r.status is Status.FAILED for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
