"""The first start after the upgrade from 3.0.0 (spec 2026-12-29-qd-rename-design, "What a server does at its first start"): an old variable stops the
server before anything is opened, the old data folder moves, a 3.0.0 vault stays readable, official plugins installed at run time are installed again under
their new names and a third-party plugin built for 3.0 is reported once."""

from __future__ import annotations

import json
import logging
import shutil
from pathlib import Path

import pytest

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server.notifications.qd_notification_service import QdNotificationService
from qodalis_server.secrets import JsonFileSecretStore, QdSecrets, load_secret_keys
from qodalis_server.upgrade import (
    OLD_VARIABLE_PREFIXES,
    OLD_VARIABLES,
    QdUpgradeRefused,
    move_data_folder,
    old_variables,
    pre_start_upgrade,
    refuse_old_configuration,
    reinstall_official_plugins,
)

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "fixtures" / "upgrade" / "old-variables.json"
WRITTEN = Path(__file__).parent / "fixtures" / "3.0.0" / "python-written"


def test_the_list_is_the_shared_fixture():
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert OLD_VARIABLES == {v["old"]: v["new"] for v in fixture["variables"]}
    assert OLD_VARIABLE_PREFIXES == {v["old"]: v["new"] for v in fixture["prefixes"]}


def test_an_old_variable_is_named_with_its_new_name_and_stops_the_start():
    with pytest.raises(QdUpgradeRefused) as stopped:
        refuse_old_configuration({"QCLI_SECRETS_KEY": "x", "QCLI_CACHE_BACKEND": "redis", "PATH": "/bin"})
    assert stopped.value.code != 0
    text = stopped.value.message
    assert "QCLI_SECRETS_KEY is no longer read; set QD_SECRETS_KEY" in text and "QCLI_CACHE_BACKEND is no longer read; set QD_CACHE_BACKEND" in text


def test_variables_that_are_not_on_the_list_do_not_stop_the_start():
    refuse_old_configuration({"QCLI_URL": "http://x", "QD_SHELL_ID": "1", "QCLI_TEST_POSTGRES": "x", "QD_SECRETS_KEY": "ab"})  # no raise


def test_the_flow_secrets_read_by_prefix_are_refused_too():
    assert old_variables({"QCLI_FLOW_SECRET_TOKEN": "x"}) == [("QCLI_FLOW_SECRET_TOKEN", "QD_FLOW_SECRET_TOKEN")]


def test_the_server_exits_before_opening_anything_and_leaves_the_data_folder_alone(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    old = tmp_path / "qcli-data"
    old.mkdir()
    (old / "keep.txt").write_text("x")
    monkeypatch.setenv("QCLI_SECRETS_KEY", "00" * 32)
    monkeypatch.delenv("QD_DATA_DIR", raising=False)
    with pytest.raises(SystemExit) as stopped:
        create_qd_server(QdServerOptions())
    assert stopped.value.code not in (0, None) and "QD_SECRETS_KEY" in str(stopped.value)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["qcli-data"] and (old / "keep.txt").read_text() == "x"  # not moved, nothing created


def test_the_default_data_folder_of_3_0_0_is_renamed_once(tmp_path):
    (tmp_path / "qcli-data").mkdir()
    (tmp_path / "qcli-data" / "installed.json").write_text("{}")
    assert move_data_folder(None, {}, str(tmp_path)) == (str(tmp_path / "qcli-data"), str(tmp_path / "qd-data"))
    assert (tmp_path / "qd-data" / "installed.json").exists() and not (tmp_path / "qcli-data").exists()
    assert move_data_folder(None, {}, str(tmp_path)) is None  # the second start


def test_both_data_folders_stop_the_start_naming_both(tmp_path):
    (tmp_path / "qcli-data").mkdir()
    (tmp_path / "qd-data").mkdir()
    with pytest.raises(QdUpgradeRefused) as stopped:
        move_data_folder(None, {}, str(tmp_path))
    assert "qcli-data" in stopped.value.message and "qd-data" in stopped.value.message
    assert (tmp_path / "qcli-data").exists() and (tmp_path / "qd-data").exists()


def test_a_configured_folder_is_never_moved(tmp_path):
    (tmp_path / "qcli-data").mkdir()
    assert move_data_folder(str(tmp_path / "mine"), {}, str(tmp_path)) is None
    assert move_data_folder(None, {"QD_DATA_DIR": str(tmp_path / "mine")}, str(tmp_path)) is None
    assert (tmp_path / "qcli-data").exists() and not (tmp_path / "qd-data").exists()


async def test_a_vault_written_by_3_0_0_is_readable_after_the_first_start(tmp_path, monkeypatch):
    manifest = json.loads((WRITTEN / "manifest.json").read_text(encoding="utf-8"))
    monkeypatch.chdir(tmp_path)
    shutil.copytree(WRITTEN / "store", tmp_path / "qcli-data")
    before = (tmp_path / "qcli-data" / "secrets.json").read_bytes()
    monkeypatch.setenv("QD_SECRETS_KEY", manifest["masterKeyHex"])
    monkeypatch.delenv("QD_DATA_DIR", raising=False)

    create_qd_server(QdServerOptions())

    folder = tmp_path / "qd-data"
    assert not (tmp_path / "qcli-data").exists() and (folder / "secrets.json").read_bytes() == before
    assert not (folder / "secrets.key").exists()  # the key is the one given, none was generated
    keys = load_secret_keys({"QD_SECRETS_KEY": manifest["masterKeyHex"]}, str(folder), allow_generated=False)
    vault = QdSecrets(store=JsonFileSecretStore(str(folder / "secrets.json")), keys=keys, logger=logging.getLogger("t"), now=lambda: 1_798_538_400_000)
    await vault.start()
    try:
        assert vault.get_sync("demo/api-key") == manifest["store"]["apiKey"]
        assert await vault.reveal_version("demo/db", 1, "password") == manifest["store"]["dbPasswordV1"]
    finally:
        vault.stop()


def plugin_dir(tmp_path: Path, records: list[dict], dists: dict[str, str]) -> str:
    """A plugins folder with ``installed.json`` and, per package, a ``dist-info`` declaring the entry-point group given."""
    folder = tmp_path / "server-plugins"
    folder.mkdir()
    (folder / "installed.json").write_text(json.dumps({"plugins": records}))
    for package, group in dists.items():
        info = folder / f"{package.replace('-', '_')}-1.0.0.dist-info"
        info.mkdir()
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {package}\nVersion: 1.0.0\n")
        (info / "entry_points.txt").write_text(f"[{group}]\nx = {package.replace('-', '_')}:create_plugin\n")
    return str(folder)


def record(name: str, package: str) -> dict:
    return {"name": name, "package": package, "version": "1.0.0", "integrity": "sha256-x"}


async def test_an_official_plugin_installed_at_run_time_is_installed_again_under_its_new_name(tmp_path):
    folder = plugin_dir(tmp_path, [record("weather", "qodalis-cli-server-plugin-weather")], {"qodalis-cli-server-plugin-weather": "qodalis_cli.plugins"})
    installed, removed = [], []

    async def install(name: str) -> None:
        installed.append(name)
        records = json.loads(Path(folder, "installed.json").read_text())["plugins"]
        records.append(record(name, "qodalis-server-plugin-weather"))
        Path(folder, "installed.json").write_text(json.dumps({"plugins": records}))

    result = await reinstall_official_plugins(folder, install, removed.append)

    assert result == {"reinstalled": ["weather"], "pending": [], "third_party": []}
    assert installed == ["weather"] and removed == ["qodalis-cli-server-plugin-weather"]
    assert [r["package"] for r in json.loads(Path(folder, "installed.json").read_text())["plugins"]] == ["qodalis-server-plugin-weather"]
    assert await reinstall_official_plugins(folder, install, removed.append) == {"reinstalled": [], "pending": [], "third_party": []}  # the second start


async def test_an_old_package_that_cannot_be_removed_is_reported_and_the_start_goes_on(tmp_path):
    folder = plugin_dir(tmp_path, [record("weather", "qodalis-cli-server-plugin-weather")], {"qodalis-cli-server-plugin-weather": "qodalis_cli.plugins"})
    notifications = QdNotificationService()

    async def install(name: str) -> None:
        records = json.loads(Path(folder, "installed.json").read_text())["plugins"]
        records.append(record(name, "qodalis-server-plugin-weather"))
        Path(folder, "installed.json").write_text(json.dumps({"plugins": records}))

    def locked(package: str) -> None:
        raise PermissionError("the folder is read-only")

    result = await reinstall_official_plugins(folder, install, locked, notifications.notify)

    assert result["reinstalled"] == ["weather"]
    assert "read-only" in notifications.get("upgrade:plugin:weather")["message"]
    assert [r["package"] for r in json.loads(Path(folder, "installed.json").read_text())["plugins"]] == ["qodalis-server-plugin-weather"]


async def test_when_the_store_cannot_be_reached_the_record_stays_and_the_next_start_tries_again(tmp_path):
    folder = plugin_dir(tmp_path, [record("weather", "qodalis-cli-server-plugin-weather")], {})

    async def offline(name: str) -> None:
        raise OSError("no route to the plugin store")

    assert (await reinstall_official_plugins(folder, offline))["pending"] == ["weather"]
    assert json.loads(Path(folder, "installed.json").read_text())["plugins"][0]["package"] == "qodalis-cli-server-plugin-weather"


async def test_a_third_party_plugin_built_for_3_0_is_left_and_reported_in_exactly_one_notification(tmp_path):
    folder = plugin_dir(tmp_path, [record("acme", "acme-cli-plugin"), record("fresh", "acme-fresh-plugin")],
                        {"acme-cli-plugin": "qodalis_cli.plugins", "acme-fresh-plugin": "qodalis_server.plugins"})
    notifications = QdNotificationService()

    for _ in range(2):  # two starts
        result = await reinstall_official_plugins(folder, None, None, notifications.notify)
        assert result["third_party"] == ["acme"]

    assert notifications.get("upgrade:plugin:acme")["title"].startswith("The plugin acme") and notifications.get("upgrade:plugin:fresh") is None
    assert [r["package"] for r in json.loads(Path(folder, "installed.json").read_text())["plugins"]] == ["acme-cli-plugin", "acme-fresh-plugin"]  # left on disk


def test_pre_start_refuses_before_it_moves(tmp_path):
    (tmp_path / "qcli-data").mkdir()
    with pytest.raises(QdUpgradeRefused):
        pre_start_upgrade(None, {"QCLI_DATA_DIR": "x"}, str(tmp_path))
    assert (tmp_path / "qcli-data").exists()


async def test_a_settings_file_of_3_0_0_keeps_the_vault_settings_and_the_grants_under_their_new_names(tmp_path):
    from qodalis_server_abstractions import JsonFileConfigStore

    file = tmp_path / "config.json"
    file.write_text(json.dumps({
        "qcli.secrets": {"items": {"version": 3, "values": {"x": 1}}},
        "qcli.data-sources": {"items": {"version": 1, "values": {"y": 2}}},
        "custom": {"perms": {"version": 1, "values": {"permissions": ["dashboard:install", "logs:read"], "permission": "dashboard:*", "note": "dashboard:install"}}},
    }))
    store = JsonFileConfigStore(file)

    assert (await store.read("qd.secrets", "items")).values == {"x": 1} and (await store.read("qcli.secrets", "items")).values == {}
    assert (await store.read("qd.data-sources", "items")).version == 1
    assert (await store.read("custom", "perms")).values == {"permissions": ["console:install", "logs:read"], "permission": "console:*", "note": "dashboard:install"}
