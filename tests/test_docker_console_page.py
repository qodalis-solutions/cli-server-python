"""The Docker plugin's Console page: the module build is optional (the plugin works without it), another build can be
served, and ``set_console_dir(False)`` leaves it out; also the shell-word quoting the exec session block uses."""

from __future__ import annotations

import os

from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_docker import DOCKER_CONSOLE_PAGE, CliDockerBuilder, DockerSettings
from qodalis_cli_server_abstractions import quote_shell_word, split_shell_words


def _settings() -> DockerSettings:
    return DockerSettings(endpoint="tcp://127.0.0.1:1", allow_unprotected=True)


def test_without_the_console_module_there_is_no_page_and_the_plugin_still_works(tmp_path: object) -> None:
    # an empty directory stands for "no build": the package's own `console/` copy exists only when a developer ran copy_console
    empty = os.path.join(str(tmp_path), "empty")
    os.makedirs(empty)
    plugin = CliDockerBuilder().set_settings(_settings).set_console_dir(empty).build()
    assert plugin.console_pages == []
    result = create_cli_server(CliServerOptions())
    result.mount_plugin(plugin)
    with TestClient(result.app) as client:
        assert client.get("/api/v1/qcli/docker/hosts").status_code == 200
        assert client.get("/qcli/modules/docker/extension.js").status_code == 404


def test_set_console_dir_false_leaves_the_page_out() -> None:
    assert CliDockerBuilder().set_settings(_settings).set_console_dir(False).build().console_pages == []


def test_another_build_is_served_as_the_docker_page(tmp_path: object) -> None:
    build = os.path.join(str(tmp_path), "build")
    os.makedirs(build)
    with open(os.path.join(build, "extension.js"), "w", encoding="utf-8") as f:
        f.write("/*! @qodalis/console-module-docker 1.0.0 */\nexport default {};\n")
    plugin = CliDockerBuilder().set_settings(_settings).set_console_dir(build).build()
    assert len(plugin.console_pages) == 1
    page = plugin.console_pages[0]
    assert (DOCKER_CONSOLE_PAGE["id"], DOCKER_CONSOLE_PAGE["group"], DOCKER_CONSOLE_PAGE["permission"]) == ("docker", "operations", "docker:read")
    assert page.prefix == "/qcli/modules/docker"
    assert page.extension["id"] == "docker" and page.extension["permission"] == "docker:read"


def test_quote_shell_word_round_trips_through_split_shell_words() -> None:
    words = ["sh", "-c", "echo a; exit 3", "plain", "it's", 'say "hi"', "a b", "", "x=y", "$HOME", "back\\slash", "*", "-n"]
    assert split_shell_words(" ".join(quote_shell_word(w) for w in words)) == words
    assert quote_shell_word("plain") == "plain"
    assert quote_shell_word("a b") != "a b"
