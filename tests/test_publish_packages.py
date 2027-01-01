"""scripts/publish_packages.py: the order, PyPI's new-project refusal, and the wiring check.  No network, no real build."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("publish_packages", ROOT / "scripts" / "publish_packages.py")
pp = importlib.util.module_from_spec(_spec)  # type: ignore[arg-type]
sys.modules["publish_packages"] = pp
_spec.loader.exec_module(pp)  # type: ignore[union-attr]


@pytest.fixture(autouse=True)
def _no_real_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pp, "_sleep", lambda seconds: None)


def pkg(name: str, *requires: str, directory: str | None = None) -> "pp.Package":
    return pp.Package(name, "1.0.0", directory or f"plugins/{name}", tuple(requires))


def names(packages) -> list[str]:
    return [p.name for p in packages]


# --- order ---------------------------------------------------------------------------------------------------------------


def test_dependencies_come_first_and_the_most_depended_on_go_before_leaves() -> None:
    packages = [
        pkg("leaf-a", "base"),
        pkg("zeta"),
        pkg("mid", "base"),
        pkg("top", "mid"),
        pkg("base"),
        pkg("leaf-b", "mid"),
    ]
    order = names(pp.order_packages(packages, core_dirs=()))
    for p in packages:
        for dep in p.requires:
            assert order.index(dep) < order.index(p.name)
    assert order == ["base", "mid", "leaf-a", "leaf-b", "top", "zeta"]


def test_among_unordered_packages_the_one_with_more_dependents_goes_first_then_the_name() -> None:
    packages = [pkg("a-leaf"), pkg("b-popular"), pkg("c-user-1", "b-popular"), pkg("d-user-2", "b-popular"), pkg("e-one", "a-leaf")]
    assert names(pp.order_packages(packages, core_dirs=())) == ["b-popular", "a-leaf", "c-user-1", "d-user-2", "e-one"]


def test_core_packages_and_what_they_need_come_before_everything() -> None:
    packages = [
        pkg("aaa-popular"),
        pkg("other", "aaa-popular"),
        pkg("server", "abstractions", "fs", directory="."),
        pkg("abstractions", directory="packages/abstractions"),
        pkg("fs", "abstractions"),
    ]
    assert names(pp.order_packages(packages))[:3] == ["abstractions", "fs", "server"]


def test_a_cycle_is_an_error() -> None:
    with pytest.raises(pp.CycleError):
        pp.order_packages([pkg("a", "b"), pkg("b", "a")], core_dirs=())


def test_the_real_repository_order() -> None:
    packages = pp.discover(ROOT)
    assert len(packages) == len({p.name for p in packages}) >= 50
    order = names(pp.order_packages(packages))
    assert order[0] == "qodalis-server-abstractions"
    assert order.index("qodalis-server") < order.index("qodalis-server-plugin-audit")  # the core and what it needs go first
    index = {n: i for i, n in enumerate(order)}
    by_name = {p.name: p for p in packages}
    for p in packages:
        for dep in p.requires:
            if dep in by_name:
                assert index[dep] < index[p.name], f"{dep} must come before {p.name}"
    assert index["qodalis-server-plugin-audit"] < index["qodalis-server-plugin-users"]


def test_the_real_repository_is_wired() -> None:
    packages = pp.discover(ROOT)
    assert pp.validate_prep(ROOT, packages) == []


# --- the 429 classifier --------------------------------------------------------------------------------------------------

NEW_PROJECT = """Uploading distributions to https://upload.pypi.org/legacy/
Uploading qodalis_server_plugin_x-3.6.1-py3-none-any.whl
ERROR    HTTPError: 429 Too many new projects created from https://upload.pypi.org/legacy/
"""
OTHER_429 = "ERROR    HTTPError: 429 Too Many Requests from https://upload.pypi.org/legacy/\nRetry-After: 42\n"
FORBIDDEN = "ERROR    HTTPError: 403 Invalid or non-existent authentication information. See https://pypi.org/help/#invalid-auth for more information. from https://upload.pypi.org/legacy/\n"
BAD_REQUEST = "ERROR    HTTPError: 400 Bad Request from https://upload.pypi.org/legacy/\nInvalid value for classifiers\n"
BAD_GATEWAY = "ERROR    HTTPError: 502 Bad Gateway from https://upload.pypi.org/legacy/\n"
VERBOSE_NEW_PROJECT = """Uploading distributions to https://upload.pypi.org/legacy/
Uploading qodalis_server_plugin_x-3.6.1-py3-none-any.whl
ERROR    HTTPError: 429 Too Many Requests from https://upload.pypi.org/legacy/
         Too Many Requests
DEBUG    <html>
          <head>
           <title>429 Too many new projects created</title>
          </head>
          <body>
           <h1>429 Too many new projects created</h1>
          </body>
         </html>
"""
NON_VERBOSE_429 = """Uploading distributions to https://upload.pypi.org/legacy/
Uploading qodalis_server_plugin_x-3.6.1-py3-none-any.whl
ERROR    HTTPError: 429 Too Many Requests from https://upload.pypi.org/legacy/
         Too Many Requests
"""
NETWORK = "requests.exceptions.ConnectionError: HTTPSConnectionPool(host='upload.pypi.org'): Max retries exceeded\n"


@pytest.mark.parametrize(
    "code, text, outcome",
    [
        (0, "Uploading ... done", pp.Outcome.OK),
        (1, NEW_PROJECT, pp.Outcome.NEW_PROJECT_LIMIT),
        (1, VERBOSE_NEW_PROJECT, pp.Outcome.NEW_PROJECT_LIMIT),
        (1, NON_VERBOSE_429, pp.Outcome.RATE_LIMITED),
        (1, OTHER_429, pp.Outcome.RATE_LIMITED),
        (1, FORBIDDEN, pp.Outcome.FAILED),
        (1, BAD_REQUEST, pp.Outcome.FAILED),
        (1, BAD_GATEWAY, pp.Outcome.TRANSIENT),
        (1, NETWORK, pp.Outcome.TRANSIENT),
        (1, "something odd", pp.Outcome.FAILED),
    ],
)
def test_classify_twine_output(code: int, text: str, outcome) -> None:
    assert pp.classify_twine_output(code, text).outcome is outcome


def test_retry_after_is_read() -> None:
    assert pp.classify_twine_output(1, OTHER_429).retry_after == 42.0


def test_rate_limits_are_retried_with_the_wait_asked_for_then_fail() -> None:
    waits: list[float] = []
    calls = []

    def once() -> "pp.UploadResult":
        calls.append(1)
        return pp.UploadResult(pp.Outcome.RATE_LIMITED, "", 7.0)

    result = pp.upload_with_retries(once, project_exists=True, sleep=waits.append)
    assert result.outcome is pp.Outcome.RATE_LIMITED and len(calls) == 3 and waits == [7.0, 7.0]


def test_the_new_project_refusal_is_final_for_a_new_project_and_only_a_429_for_an_existing_one() -> None:
    calls = []

    def once() -> "pp.UploadResult":
        calls.append(1)
        return pp.UploadResult(pp.Outcome.NEW_PROJECT_LIMIT)

    assert pp.upload_with_retries(once, project_exists=False, sleep=lambda s: None).outcome is pp.Outcome.NEW_PROJECT_LIMIT
    assert len(calls) == 1
    assert pp.upload_with_retries(once, project_exists=True, sleep=lambda s: None).outcome is pp.Outcome.RATE_LIMITED


def test_a_bare_429_on_a_new_project_is_the_limit_after_one_retry_and_on_an_existing_one_it_is_retried_then_fails() -> None:
    calls = []

    def once() -> "pp.UploadResult":
        calls.append(1)
        return pp.classify_twine_output(1, NON_VERBOSE_429)

    result = pp.upload_with_retries(once, project_exists=False, sleep=lambda s: None)
    assert result.outcome is pp.Outcome.NEW_PROJECT_LIMIT and result.inferred and len(calls) == 2
    calls.clear()
    result = pp.upload_with_retries(once, project_exists=True, sleep=lambda s: None)
    assert result.outcome is pp.Outcome.RATE_LIMITED and len(calls) == 3


def test_a_bare_429_makes_the_other_new_projects_wait_in_the_run() -> None:
    fake = Fake(existing={"old"})
    uploads = []

    def upload(p, d):
        uploads.append(p.name)
        return pp.classify_twine_output(1, NON_VERBOSE_429) if p.name not in fake.existing else pp.UploadResult(pp.Outcome.OK)

    results = pp.run_packages([pkg("a"), pkg("b"), pkg("old")], lookup=fake.lookup, build=fake.build, upload=upload, log=lambda m: None)
    assert status_of(results) == {"a": pp.Status.WAITING, "b": pp.Status.WAITING, "old": pp.Status.PUBLISHED}
    assert uploads == ["a", "a", "old"] and "did not name the limit" in results[0].note


# --- PyPI's answer ---------------------------------------------------------------------------------------------------------


class _Response:
    def __init__(self, data: dict) -> None:
        import json as _json

        self._raw = _json.dumps(data).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self) -> bytes:
        return self._raw


def _lookup(files: list[str] | None):
    data = {"releases": {"1.0.0": [{"packagetype": t} for t in files]} if files is not None else {}}
    return pp.pypi_lookup("x", "1.0.0", opener=lambda request, timeout: _Response(data))


def test_a_version_is_published_only_with_both_a_wheel_and_an_sdist() -> None:
    assert _lookup(["bdist_wheel", "sdist"]) == pp.Lookup(True, True, False)
    assert _lookup(["bdist_wheel"]) == pp.Lookup(True, False, True)
    assert _lookup(["sdist"]) == pp.Lookup(True, False, True)
    assert _lookup(None) == pp.Lookup(True, False, False)


def test_a_partial_upload_is_completed_and_is_not_a_new_project() -> None:
    fake = Fake(existing={"half"}, refuse={"half"})  # a refusal of new projects must not touch it: the project exists
    fake.new_limit_open = True

    def lookup(p):
        return pp.Lookup(True, False, partial=True) if p.name == "half" else fake.lookup(p)

    results = pp.run_packages([pkg("half")], lookup=lookup, build=fake.build, upload=fake.upload, log=lambda m: None)
    assert results[0].status is pp.Status.PUBLISHED and "partial upload" in results[0].note
    assert fake.built == ["half"]


# --- the run -------------------------------------------------------------------------------------------------------------


class Fake:
    def __init__(self, existing: set[str], published: set[str] = frozenset(), refuse: set[str] = frozenset(), fail: set[str] = frozenset()) -> None:  # type: ignore[assignment]
        self.existing, self.published, self.refuse, self.fail = set(existing), set(published), set(refuse), set(fail)
        self.built: list[str] = []
        self.uploaded: list[str] = []
        self.new_limit_open = False

    def lookup(self, p):
        return pp.Lookup(p.name in self.existing or p.name in self.published, p.name in self.published)

    def build(self, p):
        self.built.append(p.name)
        return Path("/nowhere")

    def upload(self, p, dist):
        self.uploaded.append(p.name)
        if p.name in self.fail:
            return pp.UploadResult(pp.Outcome.FAILED)
        if p.name not in self.existing and (p.name in self.refuse or self.new_limit_open):
            self.new_limit_open = True
            return pp.UploadResult(pp.Outcome.NEW_PROJECT_LIMIT)
        self.existing.add(p.name)
        return pp.UploadResult(pp.Outcome.OK)


def status_of(results) -> dict[str, "pp.Status"]:
    return {r.package.name: r.status for r in results}


def run(fake: Fake, packages, **kwargs):
    return pp.run_packages(packages, lookup=fake.lookup, build=fake.build, upload=fake.upload, log=lambda m: None, **kwargs)


def test_after_the_first_refusal_no_other_new_project_is_tried_but_existing_ones_go() -> None:
    packages = [pkg("a"), pkg("b"), pkg("old-1"), pkg("c"), pkg("old-2"), pkg("done")]
    fake = Fake(existing={"old-1", "old-2"}, published={"done"}, refuse={"b"})
    results = run(fake, packages)
    got = status_of(results)
    assert got["a"] is pp.Status.PUBLISHED
    assert got["b"] is pp.Status.WAITING  # refused
    assert got["c"] is pp.Status.WAITING  # never built, never tried
    assert got["old-1"] is pp.Status.PUBLISHED and got["old-2"] is pp.Status.PUBLISHED
    assert got["done"] is pp.Status.ON_PYPI
    assert fake.built == ["a", "b", "old-1", "old-2"]  # neither c nor the published one was built
    assert fake.uploaded == ["a", "b", "old-1", "old-2"]


def test_a_failed_upload_does_not_stop_the_others_and_is_not_waiting() -> None:
    packages = [pkg("a"), pkg("b"), pkg("c")]
    fake = Fake(existing={"a", "b", "c"}, fail={"b"})
    got = status_of(run(fake, packages))
    assert got == {"a": pp.Status.PUBLISHED, "b": pp.Status.FAILED, "c": pp.Status.PUBLISHED}


def test_an_existing_project_whose_dependency_is_missing_is_still_uploaded_and_reported() -> None:
    packages = [pkg("dep"), pkg("user", "dep")]
    fake = Fake(existing={"user"}, refuse={"dep"})
    results = run(fake, packages)
    got = {r.package.name: r for r in results}
    assert got["dep"].status is pp.Status.WAITING
    assert got["user"].status is pp.Status.PUBLISHED and "dep" in got["user"].note


def test_a_build_failure_is_a_failure_and_the_run_goes_on() -> None:
    fake = Fake(existing={"a", "b"})

    def build(p):
        if p.name == "a":
            raise pp.PublishError("wheel lacks console/extension.js")
        return Path("/nowhere")

    results = pp.run_packages([pkg("a"), pkg("b")], lookup=fake.lookup, build=build, upload=fake.upload, log=lambda m: None)
    assert status_of(results) == {"a": pp.Status.FAILED, "b": pp.Status.PUBLISHED}


def test_dry_run_builds_and_uploads_nothing_and_max_new_caps_new_projects() -> None:
    packages = [pkg("a"), pkg("b"), pkg("c")]
    fake = Fake(existing=set())
    got = status_of(run(fake, packages, dry_run=True))
    assert set(got.values()) == {pp.Status.DRY_RUN} and fake.uploaded == [] and fake.built == ["a", "b", "c"]
    fake = Fake(existing=set())
    got = status_of(run(fake, packages, max_new=1))
    assert got == {"a": pp.Status.PUBLISHED, "b": pp.Status.WAITING, "c": pp.Status.WAITING}


def test_nothing_missing_builds_nothing() -> None:
    packages = [pkg("a"), pkg("b")]
    fake = Fake(existing=set(), published={"a", "b"})
    run(fake, packages)
    assert fake.built == [] and fake.uploaded == []


# --- --plan validation -----------------------------------------------------------------------------------------------------


def make_repo(tmp_path: Path, plugins: dict[str, list[str]]) -> list["pp.Package"]:
    packages = []
    for folder, scripts in plugins.items():
        directory = tmp_path / "plugins" / folder
        (directory / "scripts").mkdir(parents=True)
        for script in scripts:
            (directory / "scripts" / script).write_text("")
        (directory / f"qodalis_server_{folder}").mkdir()
        packages.append(pkg(f"qodalis-server-plugin-{folder}", directory=f"plugins/{folder}"))
    return packages


def test_plan_fails_for_a_plugin_with_a_build_script_and_no_prep_entry(tmp_path: Path) -> None:
    packages = make_repo(tmp_path, {"newthing": ["copy_console.py"], "plain": []})
    problems = pp.validate_prep(tmp_path, packages, prep={})
    assert len(problems) == 1 and "plugins/newthing/scripts/copy_console.py" in problems[0]


def test_plan_fails_for_a_prep_entry_whose_folder_does_not_exist(tmp_path: Path) -> None:
    packages = make_repo(tmp_path, {"plain": []})
    problems = pp.validate_prep(tmp_path, packages, prep={"plugins/ghost": pp.Prep(script="copy_console.py")})
    assert any("plugins/ghost" in p for p in problems)


def test_plan_passes_for_a_wired_plugin_and_flags_an_unrun_script(tmp_path: Path) -> None:
    packages = make_repo(tmp_path, {"site": ["copy_console.py", "pack_themes.py"]})
    ok = {"plugins/site": pp.Prep(script="copy_console.py", themes=True, expect=("qodalis_server_site/console/extension.js",))}
    assert pp.validate_prep(tmp_path, packages, prep=ok) == []
    partial = {"plugins/site": pp.Prep(script="copy_console.py")}
    assert any("pack_themes.py" in p for p in pp.validate_prep(tmp_path, packages, prep=partial))


def test_the_site_engine_version_pin_must_agree_with_the_plugin_file(tmp_path: Path) -> None:
    (tmp_path / "plugins/site/qodalis_server_site").mkdir(parents=True)
    (tmp_path / "plugins/site/qodalis_server_site/engine_version.txt").write_text("3.6.1\n")
    assert pp.site_engine_version(tmp_path, {}) == "3.6.1"
    assert pp.site_engine_version(tmp_path, {"SITE_ENGINE_VERSION": "3.6.1"}) == "3.6.1"
    with pytest.raises(pp.PublishError):
        pp.site_engine_version(tmp_path, {"SITE_ENGINE_VERSION": "3.7.0"})
    with pytest.raises(pp.PublishError):
        pp.site_engine_version(tmp_path, {"SITE_ENGINE_VERSION": "TODO-pin-at-release"})
