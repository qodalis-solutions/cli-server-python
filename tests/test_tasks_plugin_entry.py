"""The tasks plugin from its entry point (``builder.add_plugin``): dependencies, settings, memory and SQLite stores, the attention notice, the shared
service, the cleanup and reminders jobs, and the builder's background work (Node: tasks-plugin-entry.test.ts)."""

from __future__ import annotations

import asyncio
import glob
import os
import sqlite3
import tomllib
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_databases import plugin as databases_entry
from qodalis_cli_jobs import plugin as jobs_entry
from qodalis_cli_tasks import CliTasksBuilder, TasksService
from qodalis_cli_tasks import plugin as tasks_entry
from qodalis_cli_tasks.when import server_time_zone
from qodalis_cli_users import plugin as users_entry

V1 = "/api/v1/qcli"
T = f"{V1}/tasks"
PASS = "rootpass1"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def server(tmp_path: Any, configure: Any) -> Any:
    return create_cli_server(CliServerOptions(data_dir=str(tmp_path / "data"), allow_anonymous_admin=True, configure=configure))


def states(result: Any) -> dict[str, dict[str, Any]]:
    return {s.name: s.to_dict() for s in result.server_plugins.states()}


def login(client: TestClient) -> dict[str, str]:
    token = client.post(f"{V1}/sessions", json={"username": "root", "password": PASS}).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def users(b: Any) -> None:
    b.add_plugin(users_entry, {"defaultAdminPassword": PASS})


def sqlite(b: Any) -> None:
    b.add_plugin(databases_entry, {"dialect": "sqlite", "connectionString": "tasks.db", "name": "local"})


def test_alone_it_does_not_load_and_says_what_is_missing(tmp_path):
    result = server(tmp_path, lambda b: b.add_plugin(tasks_entry))
    with TestClient(result.app):
        state = states(result)["tasks"]
        assert state["status"] != "loaded"
        assert "users" in str(state)
        assert not result.builder.plugin_services.has("tasks")


def test_with_its_dependencies_and_default_settings(tmp_path):
    def configure(b):
        users(b)
        sqlite(b)
        b.add_plugin(tasks_entry)

    result = server(tmp_path, configure)
    with TestClient(result.app) as client:
        st = states(result)
        assert [(n, st[n]["status"]) for n in ("users", "databases", "tasks")] == [("users", "loaded"), ("databases", "loaded"), ("tasks", "loaded")]
        service = result.builder.plugin_services.get("tasks")
        assert isinstance(service, TasksService)
        # another plugin registers its My work provider with it, as flows does

        class Provider:
            source = "flows"
            kinds = ["approval"]

            async def list(self, user, query):
                return []

            async def count(self, user):
                return {"approval": 1}

        off = service.my_work.register(Provider())
        assert service.my_work.kinds() == ["approval"]
        off()
        # the commands and the tools come with the plugin
        todo = result.registry.find_processor("todo")
        assert [p.command for p in todo.processors] == ["ls", "add", "edit", "done", "toggle", "rm", "show", "move", "assign", "comment", "board", "projects"]
        auth = login(client)
        made = client.post(f"{T}/projects", headers=auth, json={"key": "RB", "name": "RateBell"})
        assert made.status_code == 201
        # the users plugin is the directory: root is a member (its admin), by id
        members = client.get(f"{T}/projects/RB/members", headers=auth).json()
        assert members["items"][0]["name"] == "root" and members["items"][0]["role"] == "admin"
        attention = client.portal.call(lambda: result.builder.attention.get(refresh=True))
        item = next(i for i in attention["items"] if i["source"] == "tasks")
        assert item["level"] == "warning" and item["title"] == "Tasks are kept in memory and are lost on restart"
        found = tasks_entry.settings()
        assert [(s.key, s.default) for s in found][:4] == [("database", None), ("timeZone", ""), ("allowProjectCreation", "everyone"), ("deletedTaskDays", 30)]
        assert [s.key for s in found] == ["database", "timeZone", "allowProjectCreation", "deletedTaskDays", "defaultStatuses", "flowTasksPerRun", "flowTasksPerHour", "notifyAssigned", "notifyMentioned", "notifyComments",
                                          "notifyStatus", "notifyDue", "notifyOverdue"]
        # one switch per kind of notification, all on
        assert [(s.key, s.default) for s in found][7:] == [("notifyAssigned", True), ("notifyMentioned", True), ("notifyComments", True), ("notifyStatus", True), ("notifyDue", True), ("notifyOverdue", True)]
        # the permissions are in the catalog
        names = client.get(f"{V1}/permissions", headers=auth).text
        assert "tasks:use" in names and "tasks:admin" in names


def test_with_a_database_setting_it_uses_sqlite_and_the_jobs_run_in_the_jobs_plugin(tmp_path):
    def configure(b):
        users(b)
        sqlite(b)
        b.add_plugin(jobs_entry)
        b.add_plugin(tasks_entry, {"database": "local", "timeZone": "Europe/Chisinau"})

    result = server(tmp_path, configure)
    with TestClient(result.app) as client:
        st = states(result)
        assert [(n, st[n]["status"]) for n in ("users", "databases", "jobs", "tasks")] == [("users", "loaded"), ("databases", "loaded"), ("jobs", "loaded"), ("tasks", "loaded")]
        auth = login(client)
        assert "qcli-tasks" in client.get(f"{V1}/databases/local/migrations", headers=auth).json()["sources"]
        assert client.post(f"{T}/projects", headers=auth, json={"key": "RB", "name": "RateBell"}).status_code == 201
        task = client.post(f"{T}/tasks", headers=auth, json={"project": "RB", "title": "In the database"})
        assert task.json()["ref"] == "RB-1"
        attention = client.portal.call(lambda: result.builder.attention.get(refresh=True))
        assert not any(i["source"] == "tasks" and "memory" in i["title"] for i in attention["items"])
        jobs = [j["id"] for j in client.get(f"{V1}/jobs", headers=auth).json()]
        assert "tasks.cleanup" in jobs
        # the daily reminders are a job too: 08:00 every day in the tasks time zone (the plugin option)
        assert "tasks.reminders" in jobs
        reminders = client.get(f"{V1}/jobs/tasks.reminders", headers=auth).json()
        assert reminders["id"] == "tasks.reminders" and reminders["schedule"] == "0 8 * * *" and reminders["timeZone"] == "Europe/Chisinau" and reminders["group"] == "tasks"
        # the tables are the ones of section 4
        path = next(iter(glob.glob(str(tmp_path / "**" / "tasks.db"), recursive=True)))
        db = sqlite3.connect(path)
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        db.close()
        for t in ["QcliTasksProjects", "QcliTasksMembers", "QcliTasksStatuses", "QcliTasksLabels", "QcliTasksTasks", "QcliTasksAssignees", "QcliTasksTaskLabels", "QcliTasksComments",
                  "QcliTasksActivity", "QcliTasksWatchers", "QcliTasksMentions", "QcliTasksReminderRuns"]:
            assert t in tables, t


def test_a_name_that_is_not_a_time_zone_is_ignored(tmp_path):
    def configure(b):
        users(b)
        sqlite(b)
        b.add_plugin(jobs_entry)
        b.add_plugin(tasks_entry, {"timeZone": "Not/AZone"})

    result = server(tmp_path, configure)
    with TestClient(result.app) as client:
        auth = login(client)
        client.portal.call(asyncio.sleep, 0.05)
        reminders = client.get(f"{V1}/jobs/tasks.reminders", headers=auth).json()
        assert reminders["timeZone"] == server_time_zone()
        assert states(result)["tasks"]["status"] == "loaded"


def test_settings_are_read_live(tmp_path):
    def configure(b):
        users(b)
        sqlite(b)
        b.add_plugin(tasks_entry, {"allowProjectCreation": "admins", "defaultStatuses": [{"name": "Open", "category": "todo"}, {"name": "Closed", "category": "done"}], "deletedTaskDays": 7})

    result = server(tmp_path, configure)
    with TestClient(result.app) as client:
        auth = login(client)
        made = client.post(f"{T}/projects", headers=auth, json={"key": "RB", "name": "x"})
        assert made.status_code == 201
        assert [s["name"] for s in made.json()["statuses"]] == ["Open", "Closed"]
        # a plain account may not create projects
        assert client.post(f"{V1}/groups", headers=auth, json={"name": "plain", "permissions": ["tasks:use"]}).status_code == 201
        assert client.post(f"{V1}/users", headers=auth, json={"name": "plain", "email": "p@x.io", "password": "plainpass", "groups": ["plain"]}).status_code == 201
        plain = client.post(f"{V1}/sessions", json={"username": "plain", "password": "plainpass"}).json()["token"]
        header = {"Authorization": f"Bearer {plain}"}
        assert client.post(f"{T}/projects", headers=header, json={"key": "XX", "name": "x"}).status_code == 403
        assert client.get(f"{T}/projects", headers=header).status_code == 200


def test_the_entry_point_is_declared_in_the_package():
    with open(os.path.join(ROOT, "plugins", "tasks", "pyproject.toml"), "rb") as f:
        project = tomllib.load(f)
    assert project["project"]["entry-points"]["qodalis_cli.plugins"] == {"tasks": "qodalis_cli_tasks.plugin:create_plugin"}
    info = tasks_entry.plugin
    assert info.id == "tasks" and info.provides == ["tasks"] and info.requires == {"users": "*", "databases": "*"} and info.optional == {"jobs": "*"}
    assert tasks_entry.order == 65


# ------------------------------------------------------------------------------------------------------------------ the builder


class FakeScheduler:
    def __init__(self) -> None:
        self.registered: list[tuple[Any, Any]] = []
        self.unregistered: list[str] = []

    def register(self, job: Any, options: Any) -> str:
        self.registered.append((job, options))
        return options.id

    def unregister(self, job_id: str) -> bool:
        self.unregistered.append(job_id)
        return True


async def test_registers_the_cleanup_and_the_reminders_with_the_scheduler():
    scheduler = FakeScheduler()
    plugin = CliTasksBuilder().use_memory().set_scheduler(scheduler).set_console_dir(False).build()
    await plugin.start()
    assert [(o.id, o.schedule) for _, o in scheduler.registered] == [("tasks.cleanup", "30 3 * * *"), ("tasks.reminders", "0 8 * * *")]
    ctx = SimpleNamespace(properties={}, logger=SimpleNamespace(info=lambda m: None))
    await scheduler.registered[0][0].execute_async(ctx, None)
    assert ctx.properties["removed"] == 0
    reminders = SimpleNamespace(properties={}, logger=SimpleNamespace(info=lambda m: None))
    await scheduler.registered[1][0].execute_async(reminders, None)
    assert reminders.properties == {"checked": 0, "due": 0, "overdue": 0, "notified": 0, "skipped": False}
    await plugin.dispose()
    assert scheduler.unregistered == ["tasks.cleanup", "tasks.reminders"]


async def test_background_false_registers_nothing():
    scheduler = FakeScheduler()
    plugin = CliTasksBuilder().use_memory().background(False).set_scheduler(scheduler).set_console_dir(False).build()
    await plugin.start()
    assert scheduler.registered == []
    await plugin.dispose()
