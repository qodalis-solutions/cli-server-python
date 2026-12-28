"""The choice providers of the Docker plugin: ``docker.hosts`` and ``docker.containers`` (param ``host``), for docker:read.

Ported from cli-server-node ``src/__tests__/docker-choices.test.ts``."""

from __future__ import annotations

import pytest

from qodalis_cli_server_abstractions.config import CliConfigChoiceRequest, cli_config_context
from qodalis_cli_server_abstractions.config.config_types import CliConfigCaller

from .docker_helpers import start_docker


@pytest.fixture
def harness():
    made = []

    def make(**kw):
        h = start_docker(**kw)
        made.append(h)
        return h

    yield make
    for h in made:
        h.close()


def as_(permissions):
    return cli_config_context(CliConfigCaller(user_name="u", permissions=tuple(permissions)), "api")


async def lst(h, id_, permissions, params=None, q=None):
    items, total = await h.cli.builder.choices.list(id_, CliConfigChoiceRequest(q=q, params=params or {}, caller=as_(permissions)))
    return [i.to_dict() for i in items], total


class TestDockerHosts:
    async def test_lists_local_first_the_default_and_the_valid_hosts_a_host_with_an_invalid_name_or_no_endpoint_is_left_out(self, harness):
        h = harness()
        h.settings.hosts = {"west": {"endpoint": "tcp://10.0.0.5:2376"}, "Bad Name": {"endpoint": "tcp://x:1"}, "noend": {}}
        items, _ = await lst(h, "docker.hosts", ["docker:read"])
        assert [i["value"] for i in items] == ["local", "west"]
        assert items[0]["badge"] == "default"
        assert items[1]["description"] == "tcp://10.0.0.5:2376"
        assert "tlsKey" not in repr(items)

    async def test_answers_an_empty_list_without_docker_read_the_setting_form_still_works_for_config_read(self, harness):
        h = harness()
        assert await lst(h, "docker.hosts", ["commands:execute"]) == ([], 0)
        assert (await lst(h, "docker.hosts", ["config:read"]))[1] == 1


class TestDockerContainers:
    async def test_lists_the_containers_of_the_host_stopped_ones_too_by_name_without_a_leading_slash_with_the_image_and_the_state(self, harness):
        h = harness()
        items, total = await lst(h, "docker.containers", ["docker:read"])
        assert total >= 8
        web = next(i for i in items if i["value"] == "web")
        assert not web["value"].startswith("/") and web["description"]
        filtered, _ = await lst(h, "docker.containers", ["docker:read"], q="we")
        assert all("we" in i["value"] or "we" in (i.get("label") or "") for i in filtered)

    async def test_a_hidden_container_is_not_listed_an_unknown_or_unreachable_host_is_an_empty_list_no_docker_read_is_an_empty_list(self, harness):
        h = harness(settings={"hide": ["web"]})
        items, _ = await lst(h, "docker.containers", ["docker:read"], {"host": "local"})
        assert not any(i["value"] == "web" for i in items)
        assert await lst(h, "docker.containers", ["docker:read"], {"host": "nowhere"}) == ([], 0)
        h.settings.hosts = {"dead": {"endpoint": "tcp://127.0.0.1:1"}}
        assert await lst(h, "docker.containers", ["docker:read"], {"host": "dead"}) == ([], 0)
        assert await lst(h, "docker.containers", [], {}) == ([], 0)
