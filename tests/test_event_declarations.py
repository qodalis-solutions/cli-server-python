"""The events the core and the plugins declare: every documented event type is in the catalog."""

from __future__ import annotations

import json
import os
import re

from fastapi.testclient import TestClient

from qodalis_server import create_qd_server
from qodalis_server.events import EVENTS_CATALOG_SERVICE
from qodalis_server_admin import AdminBuildDeps, QdAdminBuilder
from qodalis_server_audit import QdAuditBuilder
from qodalis_server_jobs import QdJobsBuilder
from qodalis_server_tasks import TASKS_EVENTS, QdTasksBuilder
from qodalis_server_users import QdUsersBuilder

from .command_helpers import run_command

ROOT = os.path.join(os.path.dirname(__file__), "..")


def test_the_core_declares_its_events_and_the_events_command_lists_them():
    cli = create_qd_server()
    catalog = cli.event_catalog
    assert catalog.find("command:executed").source == "core"
    with TestClient(cli.app) as client:
        table = run_command(client, cli, "events catalog --q command:exec")
        assert table.status == 200
        assert "command:executed" in table.plain and "fs:changed" not in table.plain
        parsed = json.loads(run_command(client, cli, "events catalog --q fs: --json").text)
        assert [i["type"] for i in parsed["items"]] == ["fs:changed"]
        assert parsed["total"] == 1


def test_every_type_in_the_readme_event_tables_is_declared():
    types: set[str] = set()
    for name in ("README.md", "plugins/jobs/README.md", "plugins/users/README.md"):
        with open(os.path.join(ROOT, name), encoding="utf-8") as f:
            events_table = False
            for line in f:
                # Only the event tables (header "| Event | Fields |"): other tables have cells such as the health id `config:reload`
                if not line.startswith("|"):
                    events_table = False
                elif re.match(r"^\|\s*(?:Event|Type)\s*\|\s*Fields\s*\|", line):
                    events_table = True
                if not events_table:
                    continue
                cell = re.match(r"^\|\s*((?:`[a-z]+:[a-z_-]+`(?:,\s*)?)+)\s*\|", line)
                if cell:
                    types.update(re.findall(r"`([a-z]+:[a-z_-]+)`", cell.group(1)))
    # The permission tables (`jobs:read` ...) and other cells are not events: keep the namespaces events use
    namespaces = {"job", "user", "group", "token", "session", "fs", "command", "audit", "log", "config"}
    expected = sorted(t for t in types if t.split(":")[0] in namespaces and not re.search(r":(read|write|manage|clear|execute)$", t))
    assert len(expected) > 20

    cli = create_qd_server()
    cli.mount_plugin(QdJobsBuilder().build())
    cli.mount_plugin(QdAuditBuilder().build())
    cli.mount_plugin(QdUsersBuilder().set_default_admin_password("rootpass1").build())
    admin = QdAdminBuilder().set_credentials("admin", "adminpass").set_jwt_secret("secret-for-declaration-tests-1234567").build(
        AdminBuildDeps(registry=cli.registry, event_socket_manager=cli.event_socket_manager, builder=cli.builder),
    )
    admin.log_buffer.uninstall_handler()
    cli.mount_plugin(admin)
    catalog = cli.event_catalog
    assert [t for t in expected if catalog.find(t) is None] == []
    for entry in catalog.all():
        assert entry.description and entry.group
    # control messages with their own delivery rules are declared too (contract 3A.1)
    assert catalog.find("session-kicked") is not None


def test_the_tasks_plugin_declares_its_events():
    """The events of the tasks plugin are in the catalog under the group Tasks, for every signed-in account (each publish narrows them to the people who can
    see the project)."""
    cli = create_qd_server()
    cli.mount_plugin(QdTasksBuilder().set_console_dir(False).build())
    types = ["task:created", "task:updated", "task:moved", "task:deleted", "task:commented", "task:mentions-read", "task:project-changed"]
    assert [e.type for e in TASKS_EVENTS] == types
    for type_ in types:
        entry = cli.event_catalog.find(type_)
        assert entry is not None, type_
        assert entry.description and entry.group == "Tasks"
        assert entry.audience == "authenticated", type_
