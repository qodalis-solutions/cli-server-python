"""Registries (section 14.1 of the contract): the normalized servers and the limits, the store file (0600, atomic), the login checks
through the engine's ``POST /auth``, ``X-Registry-Auth`` on every Engine API pull, ``DOCKER_CONFIG`` for compose runs, the audit entries,
the commands (``docker registries``, ``login``, ``logout``), and above all that the password is nowhere an answer, a log, an audit
entry, an event, a transcript or an error text can show it (the Python port of ``docker-registries.test.ts``)."""

from __future__ import annotations

import base64
import json
import os
import shutil
import stat
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Iterator

import pytest

from qodalis_server_docker import (
    MAX_REGISTRIES,
    RegistryStore,
    DockerError,
    docker_config_json,
    normalize_registry_server,
    registry_auth_header,
    registry_of_image,
    scrub,
)
from qodalis_server_docker.registries import RegistryEntry

from .docker_helpers import DOCKER, start_docker, until
from .docker_registry_scenarios import ALL_PASSWORDS, FIXTURE_LOGINS, plugin_data_dir, write_store
from .docker_fake_engine import FIXTURES_DIR
from .interactive_helpers import CANCEL, run_interactive

CI = {"server": "registry.example.com", **FIXTURE_LOGINS["registry.example.com"]}
GH = {"server": "ghcr.io", **FIXTURE_LOGINS["ghcr.io"]}
HUB = {"server": "docker.io", **{k: v for k, v in FIXTURE_LOGINS["docker.io"].items() if k != "privateRepos"}}


def store_path(h: Any) -> str:
    return os.path.join(plugin_data_dir(h), "registries.json")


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

    def add(self, login: dict[str, str]) -> Any:
        return self.post("/admin/registries", login)

    def wait(self, op_id: str) -> dict[str, Any]:
        until(lambda: self.get(f"/operations/{op_id}").json()["operation"]["state"] != "running", 15)
        return self.get(f"/operations/{op_id}").json()["operation"]

    def pull(self, image: str) -> dict[str, Any]:
        """Pulls and waits for the operation to end."""
        res = self.post("/images/pull", {"image": image})
        assert res.status_code == 202, res.text
        return self.wait(res.json()["operation"]["id"])


@pytest.fixture()
def docker() -> Iterator[Any]:
    started: list[Any] = []

    def make(**options: Any) -> Api:
        h = start_docker(**options)
        started.append(h)
        return Api(h)

    yield make
    for h in reversed(started):
        h.close()


def pulls(h: Any) -> list[dict[str, Any]]:
    """The pulls the fake engine received (``POST /images/create``), with the login of each."""
    return [{"image": f"{r['query']['fromImage']}:{r['query'].get('tag')}", "auth": r.get("registryAuth")} for r in h.engine.calls("POST", "/images/create")]


def temp_files(path: str) -> list[str]:
    return [f for f in os.listdir(path) if ".tmp" in f]


# -- server names and images --------------------------------------------------------------------------------------------


def test_servers_are_normalized_lower_case_no_scheme_no_path_docker_hub_is_docker_io() -> None:
    for text, expected in [
        ("registry.example.com", "registry.example.com"), ("Registry.Example.COM", "registry.example.com"), ("https://registry.example.com", "registry.example.com"),
        ("HTTP://registry.example.com/", "registry.example.com"), ("https://registry.example.com/v2/team/", "registry.example.com"),
        ("registry.example.com:5000", "registry.example.com:5000"), ("http://localhost:5000/", "localhost:5000"), ("docker.io", "docker.io"),
        ("index.docker.io", "docker.io"), ("registry-1.docker.io", "docker.io"), ("https://index.docker.io/v1/", "docker.io"), ("ghcr.io", "ghcr.io"),
    ]:
        assert normalize_registry_server(text) == expected, text


def test_what_is_not_a_host_name_is_a_400_with_the_field() -> None:
    def bad(value: Any, text: str) -> None:
        with pytest.raises(DockerError) as err:
            normalize_registry_server(value)
        assert (err.value.status, err.value.message) == (400, text), value

    bad(None, "server must be 1 to 253 characters")
    bad("", "server must be 1 to 253 characters")
    bad(5, "server must be 1 to 253 characters")
    bad("a" * 254, "server must be 1 to 253 characters")
    bad("bad\u0007host", "server must not contain control characters")
    bad("bad host", "server must be a registry host name, for example ghcr.io")
    bad("-bad.example.com", "server must be a registry host name, for example ghcr.io")
    bad("user@host.example.com", "server must be a registry host name, for example ghcr.io")
    bad("https://", "server must be a registry host name, for example ghcr.io")
    bad("registry.example.com\n", "server must not contain control characters")
    assert normalize_registry_server("a" * 253) == "a" * 253


def test_the_registry_of_an_image_follows_docker_split_docker_domain() -> None:
    for image, server in [
        ("nginx", "docker.io"), ("library/nginx", "docker.io"), ("acme/private", "docker.io"), ("docker.io/library/nginx", "docker.io"),
        ("registry-1.docker.io/acme/x", "docker.io"), ("ghcr.io/octo/app", "ghcr.io"), ("registry.example.com/team/app", "registry.example.com"),
        ("registry.example.com:5000/app", "registry.example.com:5000"), ("localhost/app", "localhost"), ("localhost:5000/app", "localhost:5000"),
        ("GHCR.io/octo/app", "ghcr.io"),
        # Docker's splitDockerDomain: an upper-case first part is a registry host too (matched lower-cased)
        ("Foo/bar", "foo"), ("MyRegistry/team/app", "myregistry"), ("host:443/x", "host:443"), ("foo/Bar", "docker.io"), ("INDEX.DOCKER.IO/acme/x", "docker.io"),
    ]:
        assert registry_of_image(image) == server, image


def test_the_header_is_base64url_of_the_login_and_the_config_json_has_base64_user_password_per_server() -> None:
    entry = RegistryEntry("ghcr.io", "octo", "pa/ss+word?", "x", "t", "t")
    header = registry_auth_header(entry)
    assert all(c.isalnum() or c in "-_" for c in header)
    padded = header + "=" * (-len(header) % 4)
    assert json.loads(base64.urlsafe_b64decode(padded)) == {"username": "octo", "password": "pa/ss+word?", "serveraddress": "ghcr.io"}
    at = "2026-12-04T10:15:00Z"
    text = docker_config_json([RegistryEntry("registry.example.com", "ci", "p1", "x", at, at), RegistryEntry("docker.io", "hub", "p2", "x", at, at)])
    assert json.loads(text) == {"auths": {
        "https://index.docker.io/v1/": {"auth": base64.b64encode(b"hub:p2").decode()},
        "registry.example.com": {"auth": base64.b64encode(b"ci:p1").decode()},
    }}
    assert "credsStore" not in text and "credHelpers" not in text


def test_scrub_replaces_every_occurrence_of_a_secret() -> None:
    assert scrub("a secret and secret again", "secret") == "a *** and *** again"
    assert scrub("nothing", None, "") == "nothing"


# -- the store ----------------------------------------------------------------------------------------------------------


def test_the_login_is_kept_in_the_plugin_data_dir_0600_through_a_temporary_file_sorted_by_server(docker: Any) -> None:
    a = docker()
    assert not os.path.exists(store_path(a.h))
    assert a.add(GH).status_code == 201
    assert a.add(CI).status_code == 201
    assert stat.S_IMODE(os.stat(store_path(a.h)).st_mode) == 0o600
    with open(store_path(a.h), encoding="utf-8") as f:
        saved = json.load(f)
    assert [r["server"] for r in saved["registries"]] == ["ghcr.io", "registry.example.com"]
    assert saved["registries"][1] == {
        "server": "registry.example.com", "username": CI["username"], "password": CI["password"], "addedBy": "anonymous",
        "addedAt": "2026-12-04T10:15:00Z", "updatedAt": "2026-12-04T10:15:00Z",
    }
    assert temp_files(plugin_data_dir(a.h)) == []
    # the folder is the plugin's own: never a compose root or a bind mount
    assert not plugin_data_dir(a.h).startswith(a.h.compose_root)


def test_a_refused_login_writes_nothing(docker: Any) -> None:
    a = docker()
    assert a.add({**CI, "password": "not-the-password-1"}).status_code == 400
    assert not os.path.exists(store_path(a.h))


def test_update_and_remove_rewrite_the_file_and_a_file_made_readable_is_tightened(docker: Any) -> None:
    a = docker()
    assert a.add(CI).status_code == 201
    assert a.add(GH).status_code == 201
    assert a.put("/admin/registries/ghcr.io", {"password": GH["password"]}).status_code == 200
    os.chmod(store_path(a.h), 0o644)
    assert len(a.get("/admin/registries").json()["registries"]) == 2
    assert stat.S_IMODE(os.stat(store_path(a.h)).st_mode) == 0o600
    assert a.delete("/admin/registries/registry.example.com").status_code == 200
    with open(store_path(a.h), encoding="utf-8") as f:
        assert [r["server"] for r in json.load(f)["registries"]] == ["ghcr.io"]
    assert stat.S_IMODE(os.stat(store_path(a.h)).st_mode) == 0o600


def test_an_update_changes_the_stored_username_password_and_updated_at_not_added_by_or_added_at(docker: Any) -> None:
    a = docker()
    assert a.add(CI).status_code == 201
    with open(store_path(a.h), encoding="utf-8") as f:
        before = json.load(f)["registries"][0]
    res = a.put("/admin/registries/registry.example.com", {"username": "ci", "password": CI["password"]})
    assert res.status_code == 200
    assert res.json()["registry"] == {"server": CI["server"], "username": "ci", "addedBy": before["addedBy"], "addedAt": before["addedAt"], "updatedAt": "2026-12-04T10:15:00Z"}
    assert "password" not in res.json()["registry"]


def test_without_a_data_folder_the_logins_are_kept_in_memory(docker: Any) -> None:
    a = docker(no_data_dir=True)
    assert a.add(CI).status_code == 201
    assert [r["server"] for r in a.get("/admin/registries").json()["registries"]] == ["registry.example.com"]
    assert not os.path.exists(os.path.join(a.h.data_dir, "registries.json"))


def test_at_most_50_entries_and_a_duplicate_also_under_another_spelling_of_docker_hub_is_409(docker: Any) -> None:
    a = docker()
    write_store(a.h, [{"server": f"r{i}.example.com", "username": "u", "password": f"pw-{i}"} for i in range(MAX_REGISTRIES)])
    res = a.add(CI)
    assert (res.status_code, res.json()["error"]) == (409, "too many registries (50 at most)")
    write_store(a.h, [{"server": "docker.io", "username": "u", "password": "p"}])
    dup = a.add({**HUB, "server": "index.docker.io"})
    assert (dup.status_code, dup.json()["error"]) == (409, "registry docker.io already exists")


def test_a_file_that_cannot_be_read_is_a_500_on_the_admin_routes_and_pulls_go_on_without_it(docker: Any) -> None:
    logs: list[str] = []
    a = docker(logs=logs)
    os.makedirs(plugin_data_dir(a.h), exist_ok=True)
    fd = os.open(store_path(a.h), os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("{ not json")
    for res in (a.get("/admin/registries"), a.add(CI)):
        assert (res.status_code, res.json()["error"]) == (500, "cannot read the registries file")
    with open(store_path(a.h), encoding="utf-8") as f:
        assert f.read() == "{ not json"
    op = a.pull("busybox:musl")
    assert op["state"] == "done"
    assert pulls(a.h)[0]["auth"] is None
    assert len([entry for entry in logs if "registries" in entry]) == 1


def test_simultaneous_adds_are_written_one_after_the_other_none_is_lost_a_duplicate_is_409(docker: Any) -> None:
    a = docker()
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(a.add, [CI, GH, HUB, CI]))
    assert sorted(r.status_code for r in results) == [201, 201, 201, 409]
    with open(store_path(a.h), encoding="utf-8") as f:
        assert [r["server"] for r in json.load(f)["registries"]] == ["docker.io", "ghcr.io", "registry.example.com"]


def test_stale_temporary_files_older_than_an_hour_are_removed_when_the_store_starts() -> None:
    folder = os.path.realpath(tempfile.mkdtemp(prefix="qd-store-"))
    try:
        old, fresh, other = (os.path.join(folder, n) for n in ("registries.json.abc123.tmp", "registries.json.def456.tmp", "registries.json.not-hex.tmp"))
        for f in (old, fresh, other, os.path.join(folder, "registries.json")):
            with open(f, "w") as handle:
                handle.write("{}")
        two_hours = time.time() - 2 * 3600
        os.utime(old, (two_hours, two_hours))
        os.utime(other, (two_hours, two_hours))
        RegistryStore(folder)
        assert sorted(os.listdir(folder)) == ["registries.json", "registries.json.def456.tmp", "registries.json.not-hex.tmp"]
        RegistryStore(os.path.join(folder, "missing"))
    finally:
        shutil.rmtree(folder, ignore_errors=True)


# -- the engine check ---------------------------------------------------------------------------------------------------


def test_post_auth_gets_the_normalized_server_on_the_host_of_the_request(docker: Any) -> None:
    a = docker()
    a.h.settings.hosts = {"second": {"endpoint": a.h.engine.endpoint}}
    assert a.post("/admin/registries?host=second", {"server": "https://index.docker.io/v1/", "username": HUB["username"], "password": HUB["password"]}).status_code == 201
    assert [r["body"] for r in a.h.engine.calls("POST", "/auth")] == [{"username": HUB["username"], "password": HUB["password"], "serveraddress": "docker.io"}]


def test_a_refusal_is_400_login_failed_and_a_host_that_cannot_be_reached_keeps_its_502(docker: Any) -> None:
    a = docker()
    refused = a.add({**CI, "password": "not-the-password-1"})
    assert (refused.status_code, refused.json()["error"]) == (400, 'login to registry.example.com failed: Get "https://registry.example.com/v2/": unauthorized: incorrect username or password')
    a.h.settings.hosts = {"dead": {"endpoint": "tcp://127.0.0.1:1"}}
    dead = a.post("/admin/registries?host=dead", CI)
    assert (dead.status_code, dead.json()["error"]) == (502, "cannot reach Docker at dead: connection refused")


def test_an_engine_message_that_echoes_the_password_is_scrubbed(docker: Any) -> None:
    import re

    a = docker(engine={"fail_requests": [{"method": "POST", "path": re.compile(r"^/auth$"), "status": 500, "message": f"bad credentials for ci:{CI['password']} (password {CI['password']})"}]})
    res = a.add(CI)
    assert res.status_code == 400
    assert res.json()["error"] == "login to registry.example.com failed: bad credentials for ci:*** (password ***)"


def test_test_is_ok_with_the_engine_status_ok_false_for_a_refused_login_404_for_an_unknown_registry(docker: Any) -> None:
    a = docker()
    assert a.add(CI).status_code == 201
    assert a.post("/admin/registries/registry.example.com/test").json() == {"ok": True, "message": "Login Succeeded"}
    write_store(a.h, [{"server": CI["server"], "username": CI["username"], "password": "stored-wrong-3"}])
    refused = a.post("/admin/registries/registry.example.com/test")
    assert refused.status_code == 200
    assert refused.json() == {"ok": False, "message": 'Get "https://registry.example.com/v2/": unauthorized: incorrect username or password'}
    assert a.post("/admin/registries/nope.example.com/test").status_code == 404


def test_update_checks_the_new_login_with_the_engine_and_keeps_the_old_one_when_it_is_refused(docker: Any) -> None:
    a = docker()
    assert a.add(CI).status_code == 201
    assert a.put("/admin/registries/registry.example.com", {"password": "not-the-password-1"}).status_code == 400
    with open(store_path(a.h), encoding="utf-8") as f:
        assert json.load(f)["registries"][0]["password"] == CI["password"]
    # only the password changes: the engine is asked with the stored username
    assert a.put("/admin/registries/registry.example.com", {"password": CI["password"]}).status_code == 200
    assert a.h.engine.calls("POST", "/auth")[-1]["body"]["username"] == CI["username"]


def test_a_change_is_refused_in_read_only_mode_a_test_is_not_the_server_of_a_path_is_normalized(docker: Any) -> None:
    a = docker()
    assert a.add(CI).status_code == 201
    a.h.settings.read_only = True
    assert a.add(GH).status_code == 403
    assert a.put("/admin/registries/registry.example.com", {"password": CI["password"]}).status_code == 403
    assert a.delete("/admin/registries/registry.example.com").status_code == 403
    assert a.post("/admin/registries/https%3A%2F%2FRegistry.Example.com%2Fv2%2F/test").json()["ok"] is True
    assert a.get("/admin/registries").status_code == 200


# -- pulls send the login of the image's registry ------------------------------------------------------------------------


def test_x_registry_auth_of_a_private_registry_of_docker_hub_for_its_images_none_for_a_registry_without_a_login(docker: Any) -> None:
    a = docker()
    assert a.add(CI).status_code == 201
    assert a.add(HUB).status_code == 201
    assert a.pull("registry.example.com/team/app:1.0")["state"] == "done"
    assert a.pull("acme/private:2")["state"] == "done"
    assert a.pull("busybox:musl")["state"] == "done"
    assert a.pull("ghcr.io/octo/none:1")["state"] == "failed"
    assert pulls(a.h) == [
        {"image": "registry.example.com/team/app:1.0", "auth": {"username": CI["username"], "password": CI["password"], "serveraddress": "registry.example.com"}},
        {"image": "acme/private:2", "auth": {"username": HUB["username"], "password": HUB["password"], "serveraddress": "docker.io"}},
        {"image": "busybox:musl", "auth": {"username": HUB["username"], "password": HUB["password"], "serveraddress": "docker.io"}},
        {"image": "ghcr.io/octo/none:1", "auth": None},
    ]


def test_a_pull_without_a_login_for_its_registry_says_what_the_registry_said(docker: Any) -> None:
    a = docker()
    assert a.add(HUB).status_code == 201
    op = a.pull("registry.example.com/team/app:1.0")
    assert op["state"] == "failed"
    assert op["error"] == 'Head "https://registry.example.com/v2/team/app/manifests/1.0": unauthorized: authentication required'


def test_stack_pulls_and_the_pulls_of_a_container_create_or_edit_use_the_logins_too(docker: Any) -> None:
    a = docker(settings={"allow_privileged": True})
    assert a.add(HUB).status_code == 201
    assert a.add(CI).status_code == 201
    stack_pull = a.post("/stacks/jobs/pull")
    assert stack_pull.status_code == 202
    a.wait(stack_pull.json()["operation"]["id"])
    assert [p["auth"]["serveraddress"] for p in pulls(a.h)] == ["docker.io"]
    created = a.post("/admin/containers", {"spec": {"name": "private-app", "image": "registry.example.com/team/app:1.0"}, "pull": "always"})
    assert created.status_code == 202
    assert a.wait(created.json()["operation"]["id"])["state"] == "done"
    assert pulls(a.h)[-1] == {"image": "registry.example.com/team/app:1.0", "auth": {"username": CI["username"], "password": CI["password"], "serveraddress": "registry.example.com"}}
    spec = a.get("/admin/containers/toolbox/spec").json()["spec"]
    edited = a.put("/admin/containers/toolbox", {"spec": spec, "pull": "always"})
    assert edited.status_code == 202
    a.wait(edited.json()["operation"]["id"])
    assert pulls(a.h)[-1]["auth"]["serveraddress"] == "docker.io"


def test_a_removed_login_is_no_longer_sent(docker: Any) -> None:
    a = docker()
    assert a.add(HUB).status_code == 201
    assert a.delete("/admin/registries/docker.io").status_code == 200
    a.pull("busybox:musl")
    assert pulls(a.h)[0]["auth"] is None


# -- compose gets the logins as DOCKER_CONFIG ----------------------------------------------------------------------------


def up_call(h: Any) -> Any:
    return next(c for c in h.compose_calls() if "up" in c.args)


def test_up_runs_with_docker_config_holding_config_json_removed_with_the_private_folder_no_other_call_gets_it(docker: Any) -> None:
    import re

    a = docker()
    assert a.add(CI).status_code == 201
    assert a.add(HUB).status_code == 201
    res = a.post("/admin/stacks/analytics/up", {})
    assert res.status_code == 202
    assert a.wait(res.json()["operation"]["id"])["state"] == "done"
    calls = a.h.compose_calls()
    up = next(c for c in calls if "up" in c.args)
    folder = up.records["docker-config"]
    assert re.search(r"/tmp/c-[A-Za-z0-9_]+/docker$", folder)
    assert folder.startswith(os.path.join(a.h.data_dir, "plugin-data", "docker", "tmp"))
    assert up.records["docker-config-mode"] == "-rw-------"
    assert up.records["docker-config-folder-mode"] == "drwx------"
    # the fake decodes each auth and shows user:***; the real content has the base64 of user:password
    assert up.records["docker-config-content"] == '{"auths":{"https://index.docker.io/v1/":{"auth":"hubuser:***"},"registry.example.com":{"auth":"ci:***"}}}'
    assert not os.path.exists(folder)
    assert not os.path.exists(os.path.join(folder, ".."))
    assert len(calls) > 2
    for call in calls:
        if call is not up:
            assert "docker-config" not in call.records


def test_the_servers_own_docker_config_never_reaches_compose_and_without_a_login_there_is_none_either(docker: Any) -> None:
    a = docker()
    previous = os.environ.get("DOCKER_CONFIG")
    os.environ["DOCKER_CONFIG"] = "/server/own/docker"
    try:
        a.h.settings.compose_env = ["FAKE_COMPOSE_LOG", "DOCKER_CONFIG"]
        res = a.post("/admin/stacks/analytics/up", {})
        a.wait(res.json()["operation"]["id"])
    finally:
        if previous is None:
            os.environ.pop("DOCKER_CONFIG", None)
        else:
            os.environ["DOCKER_CONFIG"] = previous
    assert "docker-config" not in up_call(a.h).records


def test_the_config_json_is_made_for_every_up_from_the_logins_of_that_moment(docker: Any) -> None:
    a = docker()
    assert a.add(GH).status_code == 201
    a.wait(a.post("/admin/stacks/analytics/up", {}).json()["operation"]["id"])
    assert a.delete("/admin/registries/ghcr.io").status_code == 200
    assert a.add(CI).status_code == 201
    a.wait(a.post("/admin/stacks/analytics/up", {}).json()["operation"]["id"])
    contents = [c.records.get("docker-config-content") for c in a.h.compose_calls() if "up" in c.args]
    assert contents == ['{"auths":{"ghcr.io":{"auth":"octo:***"}}}', '{"auths":{"registry.example.com":{"auth":"ci:***"}}}']


def test_the_server_users_docker_plugins_stay_findable_through_a_cli_plugins_link(docker: Any) -> None:
    home = os.path.realpath(tempfile.mkdtemp(prefix="qd-home-"))
    previous = os.environ.get("HOME")
    os.environ["HOME"] = home
    try:
        a = docker()
        assert a.add(CI).status_code == 201

        def run() -> Any:
            a.wait(a.post("/admin/stacks/analytics/up", {}).json()["operation"]["id"])
            return [c for c in a.h.compose_calls() if "up" in c.args][-1]

        assert "docker-config-plugins" not in run().records
        os.makedirs(os.path.join(home, ".docker", "cli-plugins"))
        linked = run()
        assert linked.records["docker-config-plugins"] == os.path.join(home, ".docker", "cli-plugins")
        # the link lived in the private folder, which is gone, and the user's folder is untouched
        assert not os.path.exists(linked.records["docker-config"])
        assert os.path.exists(os.path.join(home, ".docker", "cli-plugins"))
    finally:
        if previous is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = previous
        shutil.rmtree(home, ignore_errors=True)


def test_the_compose_output_of_a_run_with_logins_is_blanked_of_every_stored_password(docker: Any) -> None:
    a = docker()
    assert a.add(CI).status_code == 201
    assert a.add(HUB).status_code == 201
    os.mkdir(os.path.join(a.h.compose_root, "leak-demo"))
    with open(os.path.join(a.h.compose_root, "leak-demo", "compose.yaml"), "w", encoding="utf-8") as f:
        f.write("services:\n  web:\n    image: busybox:musl\n")
    res = a.post("/admin/stacks/leak-demo/up", {})
    assert res.status_code == 202
    op = a.wait(res.json()["operation"]["id"])
    assert op["state"] == "done"
    shown = json.dumps({"log": op["log"], "message": op.get("message")})
    assert "***" in shown
    for login in (CI, HUB):
        for secret in (login["password"], base64.b64encode(login["password"].encode()).decode(), base64.b64encode(f"{login['username']}:{login['password']}".encode()).decode()):
            assert secret not in shown, secret
    # the fake echoed them: without the plugin's redaction they would be there
    with open(os.path.join(a.h.compose_root, ".compose-calls.log"), encoding="utf-8") as f:
        assert CI["password"] not in f.read()


def test_a_failed_up_leaves_no_private_folder_and_so_no_config_json_behind(docker: Any) -> None:
    a = docker()
    assert a.add(CI).status_code == 201
    os.mkdir(os.path.join(a.h.compose_root, "fail-demo"))
    with open(os.path.join(a.h.compose_root, "fail-demo", "compose.yaml"), "w", encoding="utf-8") as f:
        f.write("services:\n  web:\n    image: busybox:musl\n")
    res = a.post("/admin/stacks/fail-demo/up", {})
    assert res.status_code == 202
    op = a.wait(res.json()["operation"]["id"])
    assert (op["state"], op["error"]) == ("failed", "compose exited with code 1")
    assert up_call(a.h).records["docker-config-content"] == '{"auths":{"registry.example.com":{"auth":"ci:***"}}}'
    tmp = os.path.join(plugin_data_dir(a.h), "tmp")
    assert (os.listdir(tmp) if os.path.exists(tmp) else []) == []


# -- audit --------------------------------------------------------------------------------------------------------------


def registry_entries(h: Any) -> list[dict[str, Any]]:
    return [{"event": e["event"], "target": e["target"], "user": e["username"], "properties": e["properties"], "details": e["details"]} for e in h.audit if e["event"].startswith("docker.registry.")]


def test_add_update_test_and_remove_record_server_and_username_with_the_host(docker: Any) -> None:
    a = docker()
    assert a.add(CI).status_code == 201
    assert a.put("/admin/registries/registry.example.com", {"password": CI["password"]}).status_code == 200
    assert a.post("/admin/registries/registry.example.com/test").status_code == 200
    assert a.delete("/admin/registries/registry.example.com").status_code == 200
    target = "docker:local/registry/registry.example.com"
    assert registry_entries(a.h) == [
        {"event": "docker.registry.add", "target": target, "user": "anonymous", "properties": {"host": "local", "server": CI["server"], "username": "ci"}, "details": "add the login to registry registry.example.com"},
        {"event": "docker.registry.update", "target": target, "user": "anonymous", "properties": {"host": "local", "server": CI["server"], "username": "ci"}, "details": "update the login to registry registry.example.com"},
        {"event": "docker.registry.test", "target": target, "user": "anonymous", "properties": {"host": "local", "server": CI["server"], "username": "ci", "ok": True}, "details": "test the login to registry registry.example.com"},
        {"event": "docker.registry.remove", "target": target, "user": "anonymous", "properties": {"host": "local", "server": CI["server"], "username": "ci"}, "details": "remove the login to registry registry.example.com"},
    ]


def test_a_refused_login_a_duplicate_a_limit_and_read_only_mode_are_recorded_with_the_error(docker: Any) -> None:
    a = docker()
    assert a.add({**CI, "password": "not-the-password-1"}).status_code == 400
    assert a.add(CI).status_code == 201
    assert a.add(CI).status_code == 409
    assert a.put("/admin/registries/registry.example.com", {"username": "someone-else"}).status_code == 400
    write_store(a.h, [{"server": CI["server"], "username": CI["username"], "password": "stored-wrong-3"}])
    assert a.post("/admin/registries/registry.example.com/test").status_code == 200
    a.h.settings.read_only = True
    assert a.add(GH).status_code == 403
    failed = 'login to registry.example.com failed: Get "https://registry.example.com/v2/": unauthorized: incorrect username or password'
    shown = [[e["event"], e["properties"].get("error", e["properties"].get("ok"))] for e in registry_entries(a.h)]
    assert shown == [
        ["docker.registry.add", failed],
        ["docker.registry.add", None],
        ["docker.registry.add", "registry registry.example.com already exists"],
        ["docker.registry.update", failed],
        ["docker.registry.test", False],
        ["docker.registry.add", "the Docker plugin is read-only"],
    ]


# -- the commands -------------------------------------------------------------------------------------------------------


def test_docker_login_asks_the_user_name_and_the_password_checks_the_login_and_adds_it(docker: Any) -> None:
    a = docker()
    r = run_interactive(a.h.cli, "docker login https://Registry.Example.com/v2/", ["ci", CI["password"]])
    assert [(p["kind"], p["message"]) for p in r.prompts] == [("input", "Username"), ("password", "Password")]
    assert r.plain == "Logged in to registry.example.com as ci"
    assert r.exit_code == 0
    assert [[x["server"], x["username"]] for x in a.get("/admin/registries").json()["registries"]] == [["registry.example.com", "ci"]]


def test_username_skips_the_first_prompt_and_a_second_login_updates_the_entry(docker: Any) -> None:
    a = docker()
    run_interactive(a.h.cli, "docker login registry.example.com --username ci", [CI["password"]])
    again = run_interactive(a.h.cli, "docker login registry.example.com --username ci", [CI["password"]])
    assert [p["kind"] for p in again.prompts] == ["password"]
    assert again.plain == "Logged in to registry.example.com as ci"
    assert len(a.get("/admin/registries").json()["registries"]) == 1
    assert [e["event"] for e in a.h.audit if e["event"].startswith("docker.registry.")] == ["docker.registry.add", "docker.registry.update"]


def test_a_refused_login_is_an_error_line_nothing_is_saved_and_a_cancelled_prompt_is_a_required_value(docker: Any) -> None:
    a = docker()
    refused = run_interactive(a.h.cli, "docker login registry.example.com", ["ci", "not-the-password-1"])
    assert (refused.exit_code, refused.plain) == (1, 'Error: login to registry.example.com failed: Get "https://registry.example.com/v2/": unauthorized: incorrect username or password')
    no_user = run_interactive(a.h.cli, "docker login registry.example.com", [CANCEL])
    assert (no_user.exit_code, no_user.plain) == (1, "Error: a username is required")
    no_password = run_interactive(a.h.cli, "docker login registry.example.com", ["ci", CANCEL])
    assert (no_password.exit_code, no_password.plain) == (1, "Error: a password is required")
    assert a.get("/admin/registries").json()["registries"] == []


def test_docker_logout_confirms_and_declined_is_not_removed(docker: Any) -> None:
    a = docker()
    assert a.add(CI).status_code == 201
    declined = run_interactive(a.h.cli, "docker logout registry.example.com", [CANCEL])
    assert declined.prompts[0]["message"] == "Remove the login to registry.example.com?"
    assert (declined.exit_code, declined.plain) == (0, "Not removed.")
    assert len(a.get("/admin/registries").json()["registries"]) == 1
    yes = run_interactive(a.h.cli, "docker logout registry.example.com", [True])
    assert (yes.exit_code, yes.plain) == (0, "Removed the login to registry.example.com")
    assert a.get("/admin/registries").json()["registries"] == []


# -- the password is nowhere --------------------------------------------------------------------------------------------


def needles() -> list[str]:
    """Every text a password could be found in: the encodings compose and the engine receive it in count as the password."""
    out: list[str] = []
    for server, login in FIXTURE_LOGINS.items():
        payload = json.dumps({"username": login["username"], "password": login["password"], "serveraddress": server}, separators=(",", ":"))
        out += [login["password"], base64.b64encode(f"{login['username']}:{login['password']}".encode()).decode(), base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")]
    from urllib.parse import quote

    for pw in ALL_PASSWORDS:
        out += [pw, base64.b64encode(pw.encode()).decode(), quote(pw, safe="-_.!~*'()")]
    return list(dict.fromkeys(x for x in out if x))


def test_the_password_is_in_no_answer_error_operation_event_log_audit_entry_or_command_output(docker: Any) -> None:
    logs: list[str] = []
    a = docker(logs=logs, settings={"compose_env": ["FAKE_COMPOSE_LOG", "FAKE_COMPOSE_DOWN_MARKER"]})
    h = a.h
    seen: list[str] = []

    def call(method: str, path: str, body: Any = None) -> Any:
        res = getattr(a, method)(path, body) if method in ("post", "put") else getattr(a, method)(path)
        seen.append(f"{method} {path} {res.status_code} {res.text}")
        return res

    wrong = ["not-the-password-1", "p-unknown-2", "stored-wrong-3", "long-password-4"]
    # adds: good, refused (wrong, unknown registry), duplicates, invalid
    call("post", "/admin/registries", CI)
    call("post", "/admin/registries", CI)
    call("post", "/admin/registries", {**GH, "password": wrong[0]})
    call("post", "/admin/registries", {"server": "other.example.org", "username": "u", "password": wrong[1]})
    call("post", "/admin/registries", {**GH, "password": wrong[3] + "x" * 4082})
    call("post", "/admin/registries", {**GH, "password": wrong[0] + "\u0007"})
    call("post", "/admin/registries", GH)
    call("post", "/admin/registries", HUB)
    # updates, tests, lists
    call("put", "/admin/registries/ghcr.io", {"password": wrong[0]})
    call("put", "/admin/registries/ghcr.io", {"password": GH["password"]})
    call("post", "/admin/registries/ghcr.io/test")
    write_store(h, [
        {"server": CI["server"], "username": CI["username"], "password": wrong[2]},
        {"server": GH["server"], "username": GH["username"], "password": GH["password"]},
        {"server": HUB["server"], "username": HUB["username"], "password": HUB["password"]},
    ])
    call("post", "/admin/registries/registry.example.com/test")
    call("get", "/admin/registries")
    # pulls with and without the right login, a compose up, the lists that show operations
    for image in ("registry.example.com/team/app:1.0", "acme/private:2", "busybox:musl"):
        res = call("post", "/images/pull", {"image": image})
        a.wait(res.json()["operation"]["id"])
    up = call("post", "/admin/stacks/analytics/up", {})
    a.wait(up.json()["operation"]["id"])
    call("get", "/operations")
    for op_id in ("op-1", "op-2", "op-3", "op-4"):
        call("get", f"/operations/{op_id}")
    # the commands (prompts answered, wrong and right)
    for line, answers in [
        ("docker login registry.example.com", ["ci", wrong[0]]),
        ("docker login registry.example.com", ["ci", CI["password"]]),
        ("docker registries", []),
    ]:
        r = run_interactive(h.cli, line, answers)
        seen.append(f"{line} {r.exit_code} {json.dumps(r.blocks)} {r.plain}")
    cmd = h.client.post("/api/v1/qd/execute", json={"command": "docker", "chainCommands": ["registries"], "rawCommand": "docker registries --json", "positionals": [], "args": {"json": True}, "outputVersion": 2})
    seen.append(json.dumps(cmd.json()))
    call("delete", "/admin/registries/ghcr.io")
    call("delete", "/admin/registries/ghcr.io")

    everything = "\n".join([*seen, json.dumps(h.audit), json.dumps(h.events, default=str), "\n".join(logs), json.dumps([c.__dict__ for c in h.compose_calls()])])
    # the engine saw the passwords (it is the one that checks them): that is the control of this test
    assert CI["password"] in json.dumps(h.engine.requests)
    with open(store_path(h), encoding="utf-8") as f:
        assert HUB["password"] in f.read()
    for needle in needles():
        assert needle not in everything, f"found {needle[:8]}… in the output"


def test_the_password_is_in_no_expected_file_a_password_of_a_request_body_is_written_as_stars() -> None:
    expected = os.path.join(FIXTURES_DIR, "expected")
    texts = []
    rest_files = sorted(os.listdir(os.path.join(expected, "rest")))
    for name in rest_files:
        with open(os.path.join(expected, "rest", name), encoding="utf-8") as f:
            texts.append(f.read())
    for name in ("commands.v1.jsonl", "commands.v2.jsonl"):
        with open(os.path.join(expected, name), encoding="utf-8") as f:
            texts.append(f.read())
    assert len([n for n in rest_files if n.startswith("registry-")]) > 30
    for needle in needles():
        for text in texts:
            assert needle not in text, f"found {needle[:8]}… in an expected file"
    with open(os.path.join(expected, "rest", "registry-add.json"), encoding="utf-8") as f:
        assert '\\"password\\":\\"***\\"' in f.read()


# -- review fixes ---------------------------------------------------------------------------------------------------------


def test_a_literal_slash_in_the_server_segment_is_a_route_that_does_not_exist_an_encoded_one_works(docker: Any) -> None:
    a = docker()
    assert a.add(GH).status_code == 201
    assert a.delete("/admin/registries/ghcr.io/test").status_code == 404
    assert a.put("/admin/registries/ghcr.io/anything", {"password": GH["password"]}).status_code == 404
    assert a.post("/admin/registries/ghcr.io/extra/test").status_code == 404
    assert [r["server"] for r in a.get("/admin/registries").json()["registries"]] == ["ghcr.io"]
    assert a.post("/admin/registries/https%3A%2F%2Fghcr.io/test").json()["ok"] is True
    assert a.put("/admin/registries/https%3A%2F%2Fghcr.io", {"password": GH["password"]}).status_code == 200
    assert a.delete("/admin/registries/https%3A%2F%2Fghcr.io").status_code == 200


def test_a_password_in_a_line_longer_than_the_line_cap_is_blanked_before_the_line_is_cut() -> None:
    import asyncio

    from qodalis_server_docker import compose as cmp

    secret = "Zk3x-fixture-secret-91"
    script = f"import sys; sys.stdout.write('x' * ({cmp.MAX_LINE} - 5) + '{secret}' + 'y' * 50)"
    res = asyncio.run(cmp.run_compose([os.sys.executable, "-c", script], os.getcwd(), dict(os.environ), 20, secrets=[secret]))
    shown = "\n".join(res.lines) + res.text
    assert secret not in shown
    assert secret[:4] not in shown


def test_a_failed_write_leaves_no_temporary_file(monkeypatch: Any) -> None:
    folder = os.path.realpath(tempfile.mkdtemp(prefix="qd-store-"))
    try:
        store = RegistryStore(folder)
        at = "2026-12-04T10:15:00Z"
        entry = RegistryEntry("ghcr.io", "octo", "pw", "x", at, at)

        def boom(fd: int) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(os, "fsync", boom)
        with pytest.raises(OSError):
            store.mutate(lambda entries: ([*entries, entry], None))
        monkeypatch.undo()
        assert os.listdir(folder) == []
        # a short write is looped on
        real = os.write
        monkeypatch.setattr(os, "write", lambda fd, data: real(fd, bytes(data)[:7]))
        store.mutate(lambda entries: ([*entries, entry], None))
        monkeypatch.undo()
        assert [e.server for e in store.load()] == ["ghcr.io"]
        assert "pw" not in repr(entry)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def test_a_password_split_across_two_reads_with_the_cut_inside_it_leaves_no_prefix() -> None:
    import asyncio

    from qodalis_server_docker import compose as cmp

    secret = "Zk3x-fixture-secret-91"
    script = (
        "import sys,time\n"
        f"sys.stdout.write('x' * ({cmp.MAX_LINE} - 5) + '{secret[:5]}'); sys.stdout.flush(); time.sleep(0.5)\n"
        f"sys.stdout.write('{secret[5:]}' + 'y' * 5000 + '\\n')\n"
    )
    res = asyncio.run(cmp.run_compose([os.sys.executable, "-c", script], os.getcwd(), dict(os.environ), 20, secrets=[secret]))
    shown = "\n".join(res.lines) + res.text
    assert "***" in shown
    for k in range(3, len(secret) + 1):
        assert secret[:k] not in shown, secret[:k]


def test_a_never_ending_line_cut_inside_a_password_leaves_no_prefix_of_3_or_more() -> None:
    import asyncio

    from qodalis_server_docker import compose as cmp

    secret = "Zk3x-fixture-secret-91"
    script = (
        "import sys,time\n"
        f"sys.stdout.write('x' * ({cmp.MAX_LINE} - 5) + '{secret[:8]}'); sys.stdout.flush(); time.sleep(0.5)\n"
        f"sys.stdout.write('{secret[8:]}' + 'y' * 5000 + '\\n')\n"
    )
    res = asyncio.run(cmp.run_compose([os.sys.executable, "-c", script], os.getcwd(), dict(os.environ), 20, secrets=[secret]))
    shown = "\n".join(res.lines) + res.text
    assert "***" in shown
    for k in range(3, len(secret) + 1):
        assert secret[:k] not in shown, secret[:k]
