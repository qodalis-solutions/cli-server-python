"""The Console plugin names: the data folder, the official module package names, a marketplace record of kind
``console`` and the copy script of a module build."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from typing import Any

from qodalis_server_admin import console_plugin_id, resolve_console_plugins_dir, same_console_plugin
from qodalis_server_abstractions.console_modules import (
    console_module_identity,
    console_module_package_names,
    console_module_page,
    official_console_module_id,
)

from .console_marketplace_helpers import BASE, TICKETS, FakeNet, start  # noqa: F401 (fixture)

NEW_JOBS = "@qodalis/console-module-jobs"
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_a_fresh_data_directory_gets_the_folder_name_and_nothing_is_created(tmp_path):
    assert resolve_console_plugins_dir(str(tmp_path)) == os.path.join(str(tmp_path), "console-plugins")
    assert not os.path.exists(tmp_path / "console-plugins")


def test_an_explicit_dir_is_used_as_given(start, tmp_path):
    net = FakeNet()
    net.publish(TICKETS, [{"version": "1.0.0"}])
    explicit = str(tmp_path / "my-plugins")
    h = start(net=net, dir=explicit)
    assert h.post({"name": TICKETS}).status_code == 201
    assert os.path.isfile(os.path.join(explicit, "installed.json"))
    assert h.admin.marketplace.dir == os.path.abspath(explicit)


def test_id_derivation_and_official_detection():
    assert official_console_module_id(NEW_JOBS) == "jobs"
    assert console_plugin_id(NEW_JOBS, "other-id") == "jobs"
    assert official_console_module_id("@acme/console-module-jobs") is None
    assert console_plugin_id("@acme/console-module-tickets") == "tickets"
    assert console_plugin_id("@acme/console-plugin-tickets") == "tickets"
    assert console_module_package_names("jobs") == (NEW_JOBS,)
    assert same_console_plugin(NEW_JOBS, NEW_JOBS)
    assert not same_console_plugin(NEW_JOBS, "@qodalis/console-module-audit")
    assert not same_console_plugin("@acme/a", "@acme/b")


def test_the_copy_script_takes_the_module_build_and_its_identity_is_read(tmp_path):
    def install(name: str, version: str, banner: bool = False) -> str:
        dist = tmp_path.joinpath("node_modules", *name.split("/"), "dist")
        dist.mkdir(parents=True)
        (dist.parent / "package.json").write_text(json.dumps({"name": name, "version": version}))
        (dist / "extension.js").write_text((f"/*! {NEW_JOBS} {version} */\n" if banner else "") + "export default {};")
        return str(dist)

    plugin = tmp_path / "plugins" / "jobs"
    (plugin / "scripts").mkdir(parents=True)
    shutil.copy(os.path.join(REPO, "plugins", "jobs", "scripts", "copy_console.py"), plugin / "scripts")
    current = install(NEW_JOBS, "2.0.0", banner=True)
    out = subprocess.run(
        [sys.executable, str(plugin / "scripts" / "copy_console.py")], capture_output=True, text=True, timeout=60,
    )
    assert out.returncode == 0, out.stderr
    assert "@qodalis/console-module-jobs" in out.stdout
    target = plugin / "qodalis_server_jobs" / "console"
    assert (target / "extension.js").is_file()
    assert console_module_identity(str(target)) == {"package": NEW_JOBS, "version": "2.0.0"}
    assert console_module_identity(current) == {"package": NEW_JOBS, "version": "2.0.0"}
    page = console_module_page(str(target), "/qd/modules/jobs", {"id": "jobs", "title": "Jobs"})
    assert page.extension["package"] == NEW_JOBS


def test_a_record_of_kind_console_is_a_console_plugin(start):
    net = FakeNet()
    net.ignores_kind = True
    net.publish("@acme/console-plugin-notes", [{"version": "1.0.0"}], kind="console")
    net.publish("weather", [{"version": "1.0.0"}], kind="server")
    h = start(net=net)
    assert [i["name"] for i in h.get(f"{BASE}/plugins").json()["items"]] == ["@acme/console-plugin-notes"]
    installed = h.post({"name": "@acme/console-plugin-notes"})
    assert installed.status_code == 201, installed.text
    assert installed.json()["id"] == "notes"
