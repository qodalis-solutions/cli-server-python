"""Sections 14.2 to 14.4 and 14.7 of the contract: containers that belong to a stack (managed or not), what a Stack says about
editing (``editable``, ``reason``, no private paths), the merged logs of a stack, the containers using a volume, the network connect
and disconnect routes with their audit entries, and the rules found in review (the Python port of ``docker-stack-ux.test.ts``)."""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime
from typing import Any, Callable, Iterator

import pytest

from qodalis_server_docker import unmanaged_warning

from .docker_fake_engine import ENGINE_FIXTURES
from .docker_helpers import DOCKER, start_docker, until
from .docker_registry_scenarios import plugin_data_dir


class Api:
    def __init__(self, h: Any) -> None:
        self.h = h

    def get(self, path: str) -> Any:
        return self.h.client.get(f"{DOCKER}{path}")

    def post(self, path: str, body: Any = None) -> Any:
        return self.h.client.post(f"{DOCKER}{path}", json=body) if body is not None else self.h.client.post(f"{DOCKER}{path}")

    def put(self, path: str, body: Any = None) -> Any:
        return self.h.client.put(f"{DOCKER}{path}", json=body)

    def delete(self, path: str) -> Any:
        return self.h.client.delete(f"{DOCKER}{path}")

    def wait(self, op_id: str) -> dict[str, Any]:
        until(lambda: self.get(f"/operations/{op_id}").json()["operation"]["state"] != "running", 15)
        return self.get(f"/operations/{op_id}").json()["operation"]

    def edit(self, ref: str, change: Callable[[dict[str, Any]], Any]) -> dict[str, Any]:
        """Edits a container through its spec and waits for the operation."""
        spec = self.get(f"/admin/containers/{ref}/spec").json()["spec"]
        res = self.put(f"/admin/containers/{ref}", {"spec": change(spec)})
        assert res.status_code == 202, res.text
        return self.wait(res.json()["operation"]["id"])


@pytest.fixture()
def docker() -> Iterator[Any]:
    started: list[Any] = []

    def make(**options: Any) -> Api:
        h = start_docker(**{**options, "settings": {"allow_privileged": True, **(options.get("settings") or {})}})
        started.append(h)
        return Api(h)

    yield make
    for h in reversed(started):
        h.close()


def audits(h: Any, prefix: str) -> list[dict[str, Any]]:
    return [e for e in h.audit if e["event"].startswith(prefix)]


# -- 14.2 containers that belong to a stack ------------------------------------------------------------------------------


def test_a_managed_stack_the_spec_says_editable_false_the_reason_the_stack_and_stack_editable_the_edit_stays_409(docker: Any) -> None:
    a = docker()
    res = a.get("/admin/containers/web/spec").json()
    assert res["stack"] == "shop" and res["stackEditable"] is True and res["editable"] is False
    assert res["reason"] == "container web belongs to stack shop; edit the stack"
    assert "warning" not in res
    edit = a.put("/admin/containers/web", {"spec": {"image": "nginx:1.27"}})
    assert (edit.status_code, edit.json()["error"]) == (409, "container web belongs to stack shop; edit the stack")


def test_stack_editable_says_whether_the_stack_itself_can_be_edited(docker: Any) -> None:
    a = docker()
    a.h.settings.protect = ["db"]
    res = a.get("/admin/containers/web/spec").json()
    assert (res["stackEditable"], res["editable"], res["reason"]) == (False, False, "container web belongs to stack shop; edit the stack")
    a.h.settings.protect = []
    a.h.settings.compose_command = "/nonexistent/docker compose"
    assert a.get("/admin/containers/web/spec").json()["stackEditable"] is False


def test_a_stack_the_plugin_does_not_manage_is_editable_with_a_warning_and_a_recreate_keeps_every_compose_label(docker: Any) -> None:
    a = docker()
    read = a.get("/admin/containers/scheduler/spec").json()
    assert (read["stack"], read["stackEditable"], read["editable"]) == ("jobs", False, True)
    assert read["warning"] == unmanaged_warning("scheduler", "jobs")
    assert read["warning"] == "container scheduler belongs to stack jobs, whose compose file the Console does not manage: docker compose up of that stack will undo these changes"
    assert "reason" not in read
    # the spec does not carry the compose labels (they are reserved), the recreate keeps them anyway
    assert (read["spec"].get("labels") or {}) == {}
    hash_before = a.get("/containers/scheduler").json()["container"]["labels"]["com.docker.compose.config-hash"]
    op = a.edit("scheduler", lambda s: {**s, "env": [*(s.get("env") or []), "EXTRA=1"]})
    assert op["state"] == "done"
    created = a.h.engine.calls("POST", "/containers/create")[-1]
    assert created["body"]["Labels"] == {
        "com.docker.compose.project": "jobs",
        "com.docker.compose.service": "scheduler",
        "com.docker.compose.project.working_dir": "/srv/jobs",
        # the fixtures' /srv is the harness's compose root
        "com.docker.compose.project.config_files": f"{a.h.compose_root}/jobs/compose.yaml,{a.h.compose_root}/jobs/compose.override.yaml",
    }
    assert "EXTRA=1" in created["body"]["Env"]
    # the config hash was on the old container and is not kept: the next `docker compose up` recreates it from its file
    assert "com.docker.compose.config-hash" not in created["body"]["Labels"]
    assert re.fullmatch(r"[0-9a-f]{64}", hash_before)
    assert "com.docker.compose.config-hash" not in a.get("/containers/scheduler").json()["container"]["labels"]


def test_the_labels_of_the_spec_are_kept_with_the_compose_ones_and_the_spec_still_cannot_name_a_compose_label(docker: Any) -> None:
    a = docker()
    a.edit("scheduler", lambda s: {**s, "labels": {"team": "ops"}, "env": [*(s.get("env") or []), "EXTRA=1"]})
    labels = a.h.engine.calls("POST", "/containers/create")[-1]["body"]["Labels"]
    assert labels["team"] == "ops" and labels["com.docker.compose.project"] == "jobs" and labels["com.docker.compose.service"] == "scheduler"
    res = a.put("/admin/containers/scheduler", {"spec": {"image": "shop/jobs:2.3", "labels": {"com.docker.compose.project": "other"}}})
    assert (res.status_code, res.json()["error"]) == (400, "labels com.docker.compose.* are reserved")


def test_an_in_place_edit_of_an_unmanaged_stack_container_does_not_recreate_it(docker: Any) -> None:
    a = docker()
    op = a.edit("scheduler", lambda s: {**s, "memoryBytes": 67108864})
    assert op["message"] == "updated in place"
    assert a.h.engine.calls("POST", "/containers/create") == []


def test_with_no_compose_roots_every_stack_is_unmanaged_so_its_containers_can_be_edited_with_the_warning(docker: Any) -> None:
    a = docker(settings={"compose_roots": []})
    res = a.get("/admin/containers/web/spec").json()
    assert res["editable"] is True and res["warning"] == unmanaged_warning("web", "shop") and res["stackEditable"] is False
    assert a.h.settings.compose_roots == []


def test_protected_and_hidden_containers_stay_as_before(docker: Any) -> None:
    a = docker(settings={"protect": ["db", "scheduler"], "hide": ["worker"]})
    db = a.get("/admin/containers/db/spec").json()
    assert (db["editable"], db["reason"]) == (False, "container db is protected")
    scheduler = a.get("/admin/containers/scheduler/spec").json()
    assert (scheduler["editable"], scheduler["reason"]) == (False, "container scheduler is protected")
    assert a.get("/admin/containers/worker/spec").status_code == 404
    edit = a.put("/admin/containers/scheduler", {"spec": {"image": "shop/jobs:2.3"}})
    assert (edit.status_code, edit.json()["error"]) == (409, "container scheduler is protected")
    assert [e["properties"]["error"] for e in audits(a.h, "docker.container.update")] == ["container scheduler is protected"]


def test_a_container_of_no_stack_has_no_stack_fields_but_stack_null(docker: Any) -> None:
    a = docker()
    res = a.get("/admin/containers/toolbox/spec").json()
    assert res["stack"] is None and res["editable"] is True
    assert "stackEditable" not in res and "warning" not in res


# -- 14.3 stacks ---------------------------------------------------------------------------------------------------------


def test_editable_or_why_not_in_the_order_compose_the_file_a_protected_container_a_hidden_one(docker: Any) -> None:
    a = docker()
    h = a.h

    def reasons() -> dict[str, Any]:
        return {s["name"]: s.get("reason", s["editable"]) for s in a.get("/stacks").json()["stacks"]}

    assert reasons() == {
        "analytics": True,
        "jobs": f"the compose file of stack jobs is outside the compose folders (composeRoots): {h.compose_root}/jobs/compose.yaml",
        "shop": True,
    }
    h.settings.protect = ["db"]
    h.settings.hide = ["cache"]
    assert reasons()["shop"] == "stack shop has a protected container"
    h.settings.protect = []
    assert reasons()["shop"] == "stack shop has containers this plugin may not change"
    # a missing file comes before a protected container, a missing compose before everything
    h.settings.protect = ["scheduler"]
    h.settings.hide = []
    assert "is outside the compose folders" in reasons()["jobs"]
    h.settings.compose_command = "/nonexistent/docker compose"
    assert reasons() == {name: "the docker compose CLI was not found on this server" for name in ("analytics", "jobs", "shop")}
    h.settings.compose_roots = []
    assert reasons()["shop"] == "no composeRoots are set"


def test_a_stack_without_a_label_file_and_without_a_file_in_a_root_says_it_has_no_compose_file(docker: Any) -> None:
    a = docker(engine={"config_files_label": ""})
    jobs = a.get("/stacks/jobs").json()["stack"]
    assert (jobs["editable"], jobs["reason"]) == (False, "stack jobs has no compose file under composeRoots")
    a.h.settings.compose_hosts = []
    shop = a.get("/stacks/shop").json()["stack"]
    assert shop["editable"] is False and shop["reason"] == "compose is not enabled for host local"


def test_get_stack_answers_editable_and_reason_too_also_for_a_stack_that_is_down(docker: Any) -> None:
    a = docker()
    assert a.get("/stacks/shop").json()["stack"]["editable"] is True
    analytics = a.get("/stacks/analytics").json()["stack"]
    assert analytics["state"] == "down" and analytics["editable"] is True


def private_label(h: Any, rest: str) -> str:
    return os.path.join(plugin_data_dir(h), "tmp", rest)


def test_a_label_that_points_into_the_private_folder_is_reported_as_the_stacks_managed_file(docker: Any) -> None:
    a = docker()
    h = a.h
    h.engine.set_config_files_label(private_label(h, "c-abc123/compose.json"))
    managed = f"{h.compose_root}/shop/docker-compose.yml"
    shop = a.get("/stacks/shop").json()
    assert shop["stack"]["configFiles"] == [managed]
    assert shop["stack"]["composeFile"] == managed
    assert shop["composeFile"]["path"] == managed
    assert shop["stack"]["editable"] is True
    listed = next(s for s in a.get("/stacks").json()["stacks"] if s["name"] == "shop")
    assert listed["configFiles"] == [managed]
    # what the stack says (not the engine's own labels of its containers) never names the private folder
    assert "c-abc123" not in json.dumps([shop, listed])
    # the containers' labels say the same (also in the container routes)
    assert [c["labels"]["com.docker.compose.project.config_files"] for c in shop["containers"]] == [managed, managed, managed]
    everything = a.get("/containers").json()["containers"]
    assert next(c for c in everything if c["name"] == "web")["labels"]["com.docker.compose.project.config_files"] == managed
    assert a.get("/containers/web").json()["container"]["labels"]["com.docker.compose.project.config_files"] == managed
    assert "c-abc123" not in json.dumps(everything)


def test_or_left_out_when_the_stack_has_no_managed_file(docker: Any) -> None:
    a = docker()
    a.h.engine.set_config_files_label(private_label(a.h, "c-abc123/compose.json"))
    jobs = a.get("/stacks/jobs").json()
    assert jobs["stack"]["configFiles"] == []
    assert jobs["stack"]["composeFile"] is None
    assert jobs["stack"]["editable"] is False and jobs["stack"]["reason"] == "stack jobs has no compose file under composeRoots"
    assert "compose.json" not in json.dumps(jobs)
    assert ["com.docker.compose.project.config_files" in c["labels"] for c in jobs["containers"]] == [False, False]
    assert "com.docker.compose.project.config_files" not in a.get("/containers/scheduler").json()["container"]["labels"]


def test_event_attributes_do_not_name_the_private_folder_either(docker: Any) -> None:
    a = docker()
    h = a.h
    key = "com.docker.compose.project.config_files"
    managed = f"{h.compose_root}/shop/docker-compose.yml"

    def event(files: str) -> dict[str, Any]:
        raw = {"Type": "container", "Action": "start", "Actor": {"ID": "x", "Attributes": {"name": "web", "com.docker.compose.project": "shop", key: files}}, "time": 1796292900}
        return h.plugin.service._map_event(raw)["attributes"]

    assert event(private_label(h, "c-abc123/compose.json"))[key] == managed
    assert event(managed)[key] == managed
    # a project the plugin does not manage has no file to show: the attribute is dropped
    raw = {"Type": "container", "Action": "start", "Actor": {"ID": "x", "Attributes": {"name": "sch", "com.docker.compose.project": "jobs", key: private_label(h, "c-abc123/compose.json")}}, "time": 1796292900}
    assert key not in h.plugin.service._map_event(raw)["attributes"]


def test_a_list_of_several_files_shows_each_once_a_private_one_replaced_by_the_managed_file(docker: Any) -> None:
    a = docker()
    h = a.h
    h.engine.set_config_files_label(f"{private_label(h, 'c-1/compose.json')},{h.compose_root}/shop/docker-compose.yml")
    assert a.get("/stacks/shop").json()["stack"]["configFiles"] == [f"{h.compose_root}/shop/docker-compose.yml"]


def test_the_system_temporary_folders_qd_docker_counts_too_a_folder_that_only_starts_with_the_same_letters_does_not(docker: Any) -> None:
    a = docker()
    h = a.h
    h.engine.set_config_files_label(os.path.join(tempfile.gettempdir(), "qd-docker-xyz", "compose.json"))
    assert a.get("/stacks/shop").json()["stack"]["configFiles"] == [f"{h.compose_root}/shop/docker-compose.yml"]
    other_file = os.path.join(plugin_data_dir(h), "tmpfoo", "compose.json")
    h.engine.set_config_files_label(other_file)
    assert a.get("/stacks/shop").json()["stack"]["configFiles"] == [other_file]


# -- GET /stacks/{name}/logs ---------------------------------------------------------------------------------------------


def _pad(t: str) -> str:
    return re.sub(r"(\.\d*)?Z\Z", lambda m: "." + (m.group(1) or "")[1:].ljust(9, "0") + "Z", t)


def _epoch(t: str) -> float:
    match = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d*))?Z", t)
    assert match, t
    return datetime.fromisoformat(f"{match.group(1)}+00:00").timestamp() + float(f"0.{match.group(2) or '0'}")


def expected_lines(containers: list[tuple[str, str]], tail: int = 100, since: str | None = None) -> list[dict[str, Any]]:
    """The merged lines the fixtures give, worked out here from the fixture files: by time (nine fractional digits), then container name, then order."""
    lines: list[tuple[str, int, int, dict[str, Any]]] = []
    for c, (name, service) in enumerate(sorted(containers)):
        with open(os.path.join(ENGINE_FIXTURES, f"logs-{name}.json"), encoding="utf-8") as f:
            everything = json.load(f)
        kept = [x for x in everything if since is None or _epoch(x["time"]) >= _epoch(since)][-tail:]
        for i, x in enumerate(kept):
            lines.append((_pad(x["time"]), c, i, {"container": name, "service": service, "stream": x["stream"], "time": x["time"], "text": x["text"]}))
    lines.sort(key=lambda m: (m[0], m[1], m[2]))
    return [m[3] for m in lines]


SHOP = [("web", "web"), ("db", "db"), ("cache", "cache")]
JOBS = [("scheduler", "scheduler"), ("worker", "worker")]


def test_the_logs_of_the_stacks_containers_merged_by_time_with_container_service_and_stream(docker: Any) -> None:
    a = docker()
    res = a.get("/stacks/shop/logs").json()
    assert res["host"] == "local"
    assert res["lines"] == expected_lines(SHOP)
    assert [x["container"] for x in res["lines"]] == ["cache", "db", "db", "web", "web", "web", "web"]
    stderr = next(x for x in res["lines"] if x["stream"] == "stderr")
    assert (stderr["container"], stderr["service"]) == ("web", "web")


def test_equal_times_keep_the_container_order_every_stream_is_kept(docker: Any) -> None:
    a = docker()
    res = a.get("/stacks/jobs/logs").json()
    assert res["lines"] == expected_lines(JOBS)
    assert [x["container"] for x in res["lines"][:2]] == ["scheduler", "worker"]
    assert [x["container"] for x in res["lines"] if x["stream"] == "stderr"] == ["worker", "scheduler"]


def test_tail_is_each_containers_tail_default_100_1_to_2000_and_since_passes_on(docker: Any) -> None:
    a = docker()
    assert a.get("/stacks/shop/logs?tail=1").json()["lines"] == expected_lines(SHOP, 1)
    assert a.get("/stacks/shop/logs?since=2026-12-04T08:00:06Z").json()["lines"] == expected_lines(SHOP, 100, "2026-12-04T08:00:06Z")
    logs_calls = [r for r in a.h.engine.calls("GET", "/containers/") if r["path"].endswith("/logs")]
    assert [r["query"]["tail"] for r in logs_calls[:3]] == ["1", "1", "1"]
    since = str(int(_epoch("2026-12-04T08:00:06Z")))
    assert all(r["query"].get("since") == since for r in logs_calls[3:])
    for bad in ("0", "2001", "x", "1.5"):
        assert (bad, a.get(f"/stacks/shop/logs?tail={bad}").status_code) == (bad, 400)
    assert a.get("/stacks/shop/logs?tail=2000").status_code == 200
    assert a.get("/stacks/shop/logs?since=yesterday").json()["error"] == "since must be an ISO 8601 time"


def test_hidden_containers_are_left_out_protected_ones_are_read_a_down_stack_has_no_lines_unknown_stack_and_host_are_404(docker: Any) -> None:
    a = docker()
    a.h.settings.hide = ["cache"]
    a.h.settings.protect = ["web"]
    assert a.get("/stacks/shop/logs").json()["lines"] == expected_lines([("web", "web"), ("db", "db")])
    assert a.get("/stacks/analytics/logs").json() == {"host": "local", "lines": []}
    assert a.get("/stacks/nope/logs").json() == {"error": "no such stack: nope"}
    assert a.get("/stacks/shop/logs?host=nope").json() == {"error": "unknown Docker host: nope"}
    a.h.settings.hide = ["db", "web", "cache"]
    assert a.get("/stacks/shop/logs").status_code == 404


def test_a_stack_whose_containers_are_all_hidden_does_not_exist_even_when_its_folder_does(docker: Any) -> None:
    a = docker()
    a.h.settings.hide = ["web", "db", "cache"]
    assert a.get("/stacks/shop/logs").status_code == 404


# -- a folder whose compose file runs as a project of another name ---------------------------------------------------------


def _gone(a: Any) -> None:
    assert "analytics" not in stack_names(a)
    assert a.get("/stacks/analytics").json() == {"error": "no such stack: analytics"}
    assert a.get("/stacks/analytics/logs").status_code == 404


def test_the_label_of_a_running_project_of_another_name_that_names_the_folders_file_claims_it_not_listed_404_on_the_stack_and_its_logs(docker: Any) -> None:
    a = docker()
    assert "analytics" in stack_names(a)
    a.h.engine.set_config_files_label(f" ,{a.h.compose_root}/analytics/compose.yaml, ")
    assert "shop" in stack_names(a)
    _gone(a)


def test_a_label_that_names_another_file_does_not_claim_it_the_folder_stays_down(docker: Any) -> None:
    a = docker()
    a.h.engine.set_config_files_label(f"{a.h.compose_root}/shop/docker-compose.yml")
    assert "analytics" in stack_names(a)
    assert a.get("/stacks/analytics").json()["stack"]["state"] == "down"
    assert a.get("/stacks/analytics/logs").json()["lines"] == []


def test_hidden_containers_claim_the_file_too(docker: Any) -> None:
    a = docker()
    a.h.engine.set_config_files_label(f"{a.h.compose_root}/analytics/compose.yaml")
    a.h.settings.hide = ["web", "db", "cache", "scheduler"]
    _gone(a)


def test_a_path_through_a_link_that_resolves_to_the_file_claims_it(docker: Any) -> None:
    a = docker()
    with tempfile.TemporaryDirectory(prefix="qd-link-") as directory:
        link = os.path.join(directory, "linked.yaml")
        os.symlink(os.path.join(a.h.compose_root, "analytics", "compose.yaml"), link)
        a.h.engine.set_config_files_label(link)
        _gone(a)


# -- 14.4 volumes and networks -------------------------------------------------------------------------------------------


def test_a_volume_lists_the_visible_containers_that_mount_it_sorted_by_name(docker: Any) -> None:
    a = docker()
    res = a.get("/volumes/shop_pgdata").json()
    assert [c["name"] for c in res["containers"]] == ["db"] and re.fullmatch(r"[0-9a-f]{64}", res["containers"][0]["id"])
    assert set(res["containers"][0]) == {"id", "name"}
    assert res["volume"]["inUse"] is True
    assert a.get("/volumes/old_data").json()["containers"] == []
    a.h.settings.hide = ["db"]
    hidden = a.get("/volumes/shop_pgdata").json()
    assert hidden["containers"] == []
    assert hidden["volume"]["inUse"] is True
    # the list has no containers field
    assert "containers" not in a.get("/volumes").json()["volumes"][0]


def test_a_container_created_with_the_volume_is_listed_too_by_name(docker: Any) -> None:
    a = docker()
    create = a.post("/admin/containers", {"spec": {"name": "aaa-reader", "image": "nginx:1.27", "mounts": [{"type": "volume", "source": "shop_cache", "destination": "/d", "readOnly": True}]}, "start": False})
    assert create.status_code == 202
    a.wait(create.json()["operation"]["id"])
    assert [c["name"] for c in a.get("/volumes/shop_cache").json()["containers"]] == ["aaa-reader", "cache"]


def network_calls(h: Any) -> list[dict[str, Any]]:
    return [{"path": r["path"], "body": r.get("body")} for r in h.engine.calls("POST", "/networks/")]


def test_connect_sends_the_containers_full_id_and_the_aliases_to_the_networks_id_disconnect_sends_force(docker: Any) -> None:
    a = docker()
    toolbox = a.get("/containers/toolbox").json()["container"]["id"]
    net = a.get("/networks/backnet").json()["network"]["id"]
    assert a.post("/admin/networks/backnet/connect", {"container": "toolbox", "aliases": ["tb", "box.internal"]}).json() == {"ok": True}
    assert a.post("/admin/networks/backnet/disconnect", {"container": "toolbox"}).json() == {"ok": True}
    assert a.post("/admin/networks/backnet/disconnect", {"container": "toolbox", "force": True}).json() == {"ok": True}
    assert network_calls(a.h) == [
        {"path": f"/networks/{net}/connect", "body": {"Container": toolbox, "EndpointConfig": {"Aliases": ["tb", "box.internal"]}}},
        {"path": f"/networks/{net}/disconnect", "body": {"Container": toolbox, "Force": False}},
        {"path": f"/networks/{net}/disconnect", "body": {"Container": toolbox, "Force": True}},
    ]


def test_a_connected_container_shows_on_the_network_and_is_gone_after_the_disconnect_an_engine_refusal_passes_through(docker: Any) -> None:
    a = docker()
    made = a.post("/admin/containers", {"spec": {"name": "tmp1", "image": "alpine:3.20"}})
    assert made.status_code == 202
    a.wait(made.json()["operation"]["id"])
    assert a.post("/admin/networks/backnet/connect", {"container": "tmp1"}).status_code == 200
    assert "tmp1" in [c["name"] for c in a.get("/networks/backnet").json()["containers"]]
    assert a.post("/admin/networks/backnet/disconnect", {"container": "tmp1"}).status_code == 200
    again = a.post("/admin/networks/backnet/disconnect", {"container": "tmp1"})
    assert again.status_code == 400
    assert re.fullmatch(r"container [0-9a-f]{64} is not connected to network backnet", again.json()["error"])


def test_the_network_by_name_or_id_the_container_by_name_id_or_prefix_builtin_protected_and_hidden_are_refused(docker: Any) -> None:
    a = docker(settings={"hide": ["internal-*"], "protect": ["postgres*"]})
    cid = a.get("/containers/toolbox").json()["container"]["id"]
    net = a.get("/networks/backnet").json()["network"]["id"]
    assert a.post(f"/admin/networks/{net}/connect", {"container": cid[:8]}).status_code == 200
    assert a.post(f"/admin/networks/{net[:12]}/connect", {"container": cid}).status_code == 200
    assert a.post("/admin/networks/bridge/connect", {"container": "toolbox"}).status_code == 200
    for builtin in ("host", "none"):
        res = a.post(f"/admin/networks/{builtin}/connect", {"container": "toolbox"})
        assert (builtin, res.status_code, res.json()["error"]) == (builtin, 409, f"{builtin} is a built-in network")
    assert a.post("/admin/networks/backnet/connect", {"container": "postgres-prod"}).json()["error"] == "container postgres-prod is protected"
    assert a.post("/admin/networks/backnet/connect", {"container": "internal-agent"}).status_code == 404
    assert a.post("/admin/networks/backnet/disconnect", {"container": "internal-agent"}).status_code == 404
    assert a.post("/admin/networks/backnet/connect", {"container": "aa11bb"}).json()["error"] == "more than one container matches aa11bb"
    assert len(network_calls(a.h)) == 3


def test_a_network_of_a_driver_that_reaches_the_physical_network_is_refused_for_a_connect_unless_allow_privileged(docker: Any) -> None:
    a = docker(settings={"allow_privileged": False})
    assert a.post("/admin/networks/lan/connect", {"container": "toolbox"}).json()["error"] == "network lan: driver macvlan needs the allowPrivileged setting"
    assert a.post("/admin/networks/lan/disconnect", {"container": "scheduler"}).status_code == 200
    a.h.settings.allow_privileged = True
    assert a.post("/admin/networks/lan/connect", {"container": "toolbox"}).status_code == 200


def test_input_errors_container_aliases_force(docker: Any) -> None:
    a = docker()
    alias_text = "aliases must be a list of up to 20 names (letters, digits, _ . -)"
    for path, body, text in [
        ("/admin/networks/backnet/connect", {}, "container must be a container name or id"),
        ("/admin/networks/backnet/connect", {"container": "  "}, "container must be a container name or id"),
        ("/admin/networks/backnet/connect", {"container": 5}, "container must be a container name or id"),
        ("/admin/networks/backnet/connect", {"container": "toolbox", "aliases": "tb"}, alias_text),
        ("/admin/networks/backnet/connect", {"container": "toolbox", "aliases": ["-x"]}, alias_text),
        ("/admin/networks/backnet/connect", {"container": "toolbox", "aliases": [1]}, alias_text),
        ("/admin/networks/backnet/disconnect", {"container": "toolbox", "force": 1}, "force must be true or false"),
    ]:
        res = a.post(path, body)
        assert (path, json.dumps(body), res.status_code, res.json()["error"]) == (path, json.dumps(body), 400, text)
    assert a.post("/admin/networks/backnet/connect", {"container": "toolbox", "aliases": [f"a{i}" for i in range(20)]}).status_code == 200


def test_unknown_network_and_unknown_container_are_404_with_the_engines_and_the_plugins_texts(docker: Any) -> None:
    a = docker()
    assert a.post("/admin/networks/nope/connect", {"container": "toolbox"}).json() == {"error": "network nope not found"}
    assert a.post("/admin/networks/backnet/connect", {"container": "nope"}).json() == {"error": "no such container: nope"}
    assert a.post("/admin/networks/../connect", {"container": "toolbox"}).status_code == 404


def test_read_only_mode_refuses_both_and_the_entries_are_in_the_audit_log_with_the_error(docker: Any) -> None:
    a = docker(settings={"protect": ["postgres*"]})
    assert a.post("/admin/networks/backnet/connect", {"container": "toolbox", "aliases": ["tb"]}).status_code == 200
    assert a.post("/admin/networks/backnet/disconnect", {"container": "toolbox", "force": True}).status_code == 200
    assert a.post("/admin/networks/host/connect", {"container": "toolbox"}).status_code == 409
    assert a.post("/admin/networks/backnet/connect", {"container": "postgres-prod"}).status_code == 409
    a.h.settings.read_only = True
    assert a.post("/admin/networks/backnet/connect", {"container": "toolbox"}).status_code == 403
    assert a.post("/admin/networks/backnet/disconnect", {"container": "toolbox"}).status_code == 403
    assert [[e["event"], e["target"], e["properties"]] for e in audits(a.h, "docker.network.")] == [
        ["docker.network.connect", "docker:local/network/backnet", {"host": "local", "network": "backnet", "container": "toolbox", "aliases": ["tb"]}],
        ["docker.network.disconnect", "docker:local/network/backnet", {"host": "local", "network": "backnet", "container": "toolbox", "force": True}],
        ["docker.network.connect", "docker:local/network/host", {"host": "local", "network": "host", "container": "toolbox", "error": "host is a built-in network"}],
        ["docker.network.connect", "docker:local/network/backnet", {"host": "local", "network": "backnet", "container": "postgres-prod", "error": "container postgres-prod is protected"}],
        ["docker.network.connect", "docker:local/network/backnet", {"host": "local", "error": "the Docker plugin is read-only"}],
        ["docker.network.disconnect", "docker:local/network/backnet", {"host": "local", "error": "the Docker plugin is read-only"}],
    ]


def test_the_commands_docker_networks_connect_and_disconnect_with_alias_and_force(docker: Any) -> None:
    a = docker()

    def run(line: str) -> str:
        words = line.split(" ")[1:]
        sub, rest = words[0], words[1:]
        positionals: list[str] = []
        args: dict[str, Any] = {}
        i = 1
        while i < len(rest):
            if rest[i].startswith("--"):
                nxt = rest[i + 1] if i + 1 < len(rest) else None
                if nxt is not None and not nxt.startswith("--"):
                    args[rest[i][2:]] = nxt
                    i += 1
                else:
                    args[rest[i][2:]] = True
            else:
                positionals.append(rest[i])
            i += 1
        res = a.h.client.post("/api/v1/qd/execute", json={"command": "docker", "chainCommands": [sub, rest[0]], "rawCommand": line, "positionals": positionals, "args": args, "outputVersion": 2})
        return "\n".join(o["value"] for o in res.json()["outputs"])

    assert run("docker networks connect backnet toolbox --alias tb") == "Connected toolbox to backnet"
    assert a.h.engine.calls("POST", "/networks/")[-1]["body"]["EndpointConfig"] == {"Aliases": ["tb"]}
    assert run("docker networks disconnect backnet toolbox --force") == "Disconnected toolbox from backnet"
    assert a.h.engine.calls("POST", "/networks/")[-1]["body"]["Force"] is True


# -- 14.7 rules found in review ------------------------------------------------------------------------------------------

FILE = "services:\n  web:\n    image: nginx:1.27\n"


def test_put_and_delete_of_a_stacks_compose_file_are_refused_like_up_a_protected_container_hidden_ones_recorded_in_the_audit_log(docker: Any) -> None:
    a = docker()
    a.h.settings.protect = ["db"]
    res = a.put("/admin/stacks/shop/compose", {"content": FILE})
    assert (res.status_code, res.json()["error"]) == (409, "container db is protected")
    res = a.delete("/admin/stacks/shop/compose")
    assert (res.status_code, res.json()["error"]) == (409, "container db is protected")
    a.h.settings.protect = []
    a.h.settings.hide = ["cache"]
    res = a.put("/admin/stacks/shop/compose", {"content": FILE})
    assert (res.status_code, res.json()["error"]) == (409, "stack shop has containers this plugin may not change")
    res = a.delete("/admin/stacks/shop/compose")
    assert (res.status_code, res.json()["error"]) == (409, "stack shop has containers this plugin may not change")
    a.h.settings.hide = []
    assert a.delete("/admin/stacks/shop/compose").json()["error"] == "stack shop still has containers"
    assert [[e["event"], e["properties"]["error"]] for e in audits(a.h, "docker.stack.compose.")] == [
        ["docker.stack.compose.write", "container db is protected"],
        ["docker.stack.compose.remove", "container db is protected"],
        ["docker.stack.compose.write", "stack shop has containers this plugin may not change"],
        ["docker.stack.compose.remove", "stack shop has containers this plugin may not change"],
    ]
    # the file is untouched
    content = a.get("/stacks/shop").json()["composeFile"]["content"]
    assert "image: nginx:1.27" in content and "pgdata" in content


def stack_names(a: Any) -> list[str]:
    return [s["name"] for s in a.get("/stacks").json()["stacks"]]


def folder(h: Any, *parts: str) -> str:
    path = os.path.join(h.compose_root, *parts)
    os.makedirs(path, exist_ok=True)
    return path


def test_a_stack_folder_that_holds_a_link_to_the_data_folder_is_ignored_for_discovery_up_write_down_and_delete_with_one_warning(docker: Any) -> None:
    logs: list[str] = []
    a = docker(logs=logs)
    h = a.h
    with open(os.path.join(folder(h, "holder"), "compose.yaml"), "w", encoding="utf-8") as f:
        f.write(FILE)
    os.symlink(h.data_dir, os.path.join(h.compose_root, "holder", "data"))
    assert stack_names(a) == ["analytics", "jobs", "shop"]
    assert a.get("/stacks/holder").json() == {"error": "no such stack: holder"}
    assert a.post("/admin/stacks/holder/up", {}).json()["error"] == "stack holder has no compose file under composeRoots"
    assert a.put("/admin/stacks/holder/compose", {"content": FILE}).json()["error"] == "the folder of the compose file is not a plain folder under composeRoots"
    with open(os.path.join(h.compose_root, "holder", "compose.yaml"), encoding="utf-8") as f:
        assert f.read() == FILE
    assert a.delete("/admin/stacks/holder/compose").json()["error"] == "stack holder has no compose file under composeRoots"
    assert a.post("/admin/stacks/holder/down", {}).status_code == 404
    warnings = [x for x in logs if "ignoring the stack folder" in x]
    assert len(warnings) == 1
    assert os.path.join(h.compose_root, "holder") in warnings[0]


def test_the_folder_that_is_the_plugins_own_found_through_a_second_path_or_that_contains_it_is_ignored(docker: Any) -> None:
    a = docker()
    h = a.h
    # a root that is a link to the server's data folder: its folder `plugin-data` contains the plugin's folder
    link = os.path.join(h.compose_root, "via-link")
    os.symlink(h.data_dir, link)
    with open(os.path.join(h.data_dir, "plugin-data", "compose.yaml"), "w", encoding="utf-8") as f:
        f.write(FILE)
    h.settings.compose_roots = [link, h.compose_root]
    listed = stack_names(a)
    assert "plugin-data" not in listed
    assert {"analytics", "shop"} <= set(listed)
    assert a.get("/stacks/plugin-data").status_code == 404


def test_the_search_goes_4_levels_deep_a_link_at_level_4_is_found_one_at_level_5_is_not(docker: Any) -> None:
    a = docker()
    h = a.h
    for name, levels in (("deep4", ["a", "b", "c"]), ("deep5", ["a", "b", "c", "d"])):
        directory = folder(h, name, *levels)
        with open(os.path.join(h.compose_root, name, "compose.yaml"), "w", encoding="utf-8") as f:
            f.write(FILE)
        os.symlink(h.data_dir, os.path.join(directory, "link"))
    listed = stack_names(a)
    assert "deep4" not in listed
    assert "deep5" in listed


def test_at_most_2000_entries_are_looked_at(docker: Any) -> None:
    a = docker()
    h = a.h
    directory = folder(h, "wide")
    with open(os.path.join(directory, "compose.yaml"), "w", encoding="utf-8") as f:
        f.write(FILE)
    for i in range(2001):
        open(os.path.join(directory, f"f{i:04d}"), "w").close()
    os.symlink(h.data_dir, os.path.join(directory, "zz-link"))
    assert "wide" in stack_names(a)


def test_without_data_folders_nothing_is_ignored(docker: Any) -> None:
    a = docker(no_data_dir=True)
    h = a.h
    with open(os.path.join(folder(h, "holder"), "compose.yaml"), "w", encoding="utf-8") as f:
        f.write(FILE)
    os.symlink(h.data_dir, os.path.join(h.compose_root, "holder", "data"))
    assert "holder" in stack_names(a)
