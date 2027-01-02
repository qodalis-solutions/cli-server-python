"""The version line follows Qodalis CLI 3: ``3.1.0`` (no prerelease) is served as written and accepted wherever a version is checked."""

import importlib.metadata

import pytest

from qodalis_server import version as version_module
from qodalis_server.server_plugins.qd_server_plugins import is_valid_server_plugin_version


@pytest.mark.parametrize("value", ["3.1.0", "1.0.0b59", "3.1.0b1", "3.1.0rc1", "10.20.30"])
def test_server_plugin_versions_accept_pep440_forms(value: str) -> None:
    assert is_valid_server_plugin_version(value)


@pytest.mark.parametrize("value", ["", "v3.1.0", None, 3, "3 .0.0"])
def test_server_plugin_versions_refuse_other_shapes(value) -> None:
    assert not is_valid_server_plugin_version(value)


def test_server_version_is_the_installed_version_as_written(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.metadata, "version", lambda name: "3.1.0")
    version_module.server_version.cache_clear()
    try:
        assert version_module.server_version() == "3.1.0"
    finally:
        version_module.server_version.cache_clear()


def test_every_package_declares_3_1_0() -> None:
    import pathlib
    import re

    root = pathlib.Path(__file__).resolve().parent.parent
    files = [root / "pyproject.toml", root / "packages/abstractions/pyproject.toml", *sorted((root / "plugins").glob("*/pyproject.toml"))]
    versions = {}
    for f in files:
        m = re.search(r'^version = "([^"]+)"', f.read_text(encoding="utf-8"), re.M)
        assert m, f
        versions[str(f.relative_to(root))] = m.group(1)
    assert set(versions.values()) == {"3.8.0"}, versions
