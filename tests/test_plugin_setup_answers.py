"""The setup wizard's kept answers (``<data dir>/server-plugins/setup-answers.json``): applied inside the plugin's
``context.settings(...)`` when it first loads (through the config service, so validation and secret handling hold), a
typed secret moved out of its ``setup:<id>:<key>`` vault entry, rejected, unclaimed and ambiguous answers dropped, early
plugins taking none."""

from __future__ import annotations

import asyncio
import os
import stat
from typing import Any

import pytest
from fastapi.testclient import TestClient

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server.server_plugins.qd_server_plugins import QdServerPlugins
from qodalis_server.server_plugins.qd_setup_answers import QdSetupAnswers

from .setup_wizard_helpers import PROBE_CODE, forget_probe_modules, plugins_dir, values_of, write_probe


@pytest.fixture(autouse=True)
def _clean_modules():
    forget_probe_modules()
    yield
    forget_probe_modules()


def start(tmp_path: Any) -> Any:
    result = create_qd_server(QdServerOptions(data_dir=str(tmp_path / "data"), allow_anonymous_admin=True))
    with TestClient(result.app) as client:
        result.client = client
    return result


def answers_file(tmp_path: Any) -> str:
    return os.path.join(plugins_dir(str(tmp_path / "data")), "setup-answers.json")


def keep(tmp_path: Any, answers: dict[str, Any]) -> None:
    asyncio.run(QdSetupAnswers(plugins_dir(str(tmp_path / "data"))).put("probe", answers))


def state_of(result: Any) -> dict[str, Any]:
    return result.server_plugins.states()[0].to_dict()


def test_the_file_is_written_atomically_with_mode_0600_merges_per_plugin_and_goes_away_when_empty(tmp_path):
    directory = plugins_dir(str(tmp_path))
    answers = QdSetupAnswers(directory)

    async def run() -> None:
        await answers.put("a", {"x": {"value": 1}, "y": {"secretRef": "shared"}})
        await answers.put("a", {"x": None, "z": {"secret": "setup:a:z"}})
        await answers.put("b", {"k": {"value": "v"}})
        assert answers.get("a") == {"y": {"secretRef": "shared"}, "z": {"secret": "setup:a:z"}}
        assert stat.S_IMODE(os.stat(answers.file).st_mode) == 0o600
        await answers.delete("a")
        await answers.delete("b")

    asyncio.run(run())
    assert not os.path.exists(answers.file)


def test_writes_the_answers_for_the_keys_it_declares_in_any_section_and_removes_them_from_the_file(tmp_path):
    write_probe(str(tmp_path / "data"))
    keep(tmp_path, {"region": {"value": "eu"}, "days": {"value": 5}, "color": {"value": "blue"}})
    result = start(tmp_path)
    assert state_of(result)["status"] == "loaded"
    assert values_of(str(tmp_path / "data")) == {"region": "eu", "days": 5, "color": "blue", "key": None}
    assert not os.path.exists(answers_file(tmp_path))


def test_moves_a_typed_secret_into_the_setting_a_managed_secret_and_deletes_the_setup_secret(tmp_path):
    write_probe(str(tmp_path / "data"))
    first = create_qd_server(QdServerOptions(data_dir=str(tmp_path / "data"), allow_anonymous_admin=True))
    with TestClient(first.app) as client:
        client.portal.call(first.builder.secrets.set, "setup:probe:apiKey", "sk-live-123")
    # the first start loaded the plugin without answers: needs configuration; the second brings the answers
    forget_probe_modules()
    keep(tmp_path, {"region": {"value": "eu"}, "apiKey": {"secret": "setup:probe:apiKey"}})
    second = create_qd_server(QdServerOptions(data_dir=str(tmp_path / "data"), allow_anonymous_admin=True))
    with TestClient(second.app) as client:
        assert values_of(str(tmp_path / "data"))["key"] == "sk-live-123"
        assert client.portal.call(second.builder.secrets.describe, "setup:probe:apiKey") is None
    assert not os.path.exists(answers_file(tmp_path))


def test_drops_an_answer_the_config_service_rejects_logs_it_and_applies_the_rest(tmp_path):
    write_probe(str(tmp_path / "data"))
    keep(tmp_path, {"region": {"value": "eu"}, "days": {"value": 99}})
    start(tmp_path)
    assert values_of(str(tmp_path / "data")) == {"region": "eu", "days": 1, "color": "red", "key": None}
    assert not os.path.exists(answers_file(tmp_path))


def test_a_rejected_required_answer_leaves_the_plugin_needing_configuration_as_it_would_have(tmp_path):
    write_probe(str(tmp_path / "data"))
    keep(tmp_path, {"region": {"value": "EUROPE"}})
    result = start(tmp_path)
    state = state_of(result)
    assert (state["status"], state["missing"]) == ("needs-configuration", ["main.region"])
    assert not os.path.exists(answers_file(tmp_path))


def test_drops_the_answers_of_keys_no_settings_call_declares_and_their_setup_secrets(tmp_path):
    write_probe(str(tmp_path / "data"))
    first = create_qd_server(QdServerOptions(data_dir=str(tmp_path / "data"), allow_anonymous_admin=True))
    with TestClient(first.app) as client:
        client.portal.call(first.builder.secrets.set, "setup:probe:ghost", "x")
    forget_probe_modules()
    keep(tmp_path, {"region": {"value": "eu"}, "ghost": {"secret": "setup:probe:ghost"}, "nothing": {"value": 1}})
    second = create_qd_server(QdServerOptions(data_dir=str(tmp_path / "data"), allow_anonymous_admin=True))
    with TestClient(second.app) as client:
        assert second.server_plugins.states()[0].status == "loaded"
        assert client.portal.call(second.builder.secrets.describe, "setup:probe:ghost") is None
    assert not os.path.exists(answers_file(tmp_path))


DUP_CODE = '''
import os
from qodalis_server_abstractions.config import QdConfigSectionDefinition, QdConfigSettingDefinition

async def create_plugin(context):
    s = await context.settings(sections=[
        QdConfigSectionDefinition(id="a", title="A", settings=[QdConfigSettingDefinition(key="dup", type="string", default="a", mutable=True)]),
        QdConfigSectionDefinition(id="b", title="B", settings=[QdConfigSettingDefinition(key="dup", type="string", default="b", mutable=True)]),
    ])
    with open(os.path.join(context.server_data_dir, "dup.txt"), "w") as f:
        f.write(s.value("a", "dup") + s.value("b", "dup"))
'''


def test_drops_a_key_two_sections_declare(tmp_path):
    write_probe(str(tmp_path / "data"), code=DUP_CODE)
    keep(tmp_path, {"dup": {"value": "zzz"}})
    start(tmp_path)
    with open(tmp_path / "data" / "dup.txt") as f:
        assert f.read() == "ab"
    assert not os.path.exists(answers_file(tmp_path))


def test_keeps_the_answers_when_the_plugin_fails_to_load_to_try_again_at_the_next_start(tmp_path):
    write_probe(str(tmp_path / "data"), code="async def create_plugin(context):\n    raise RuntimeError('boom')\n")
    keep(tmp_path, {"region": {"value": "eu"}})
    result = start(tmp_path)
    assert state_of(result)["status"] == "failed"
    assert QdSetupAnswers(plugins_dir(str(tmp_path / "data"))).get("probe") == {"region": {"value": "eu"}}


def test_takes_none_for_an_early_plugin_load_order_20_or_lower_dropped_not_applied(tmp_path):
    write_probe(str(tmp_path / "data"), code=PROBE_CODE + "\ncreate_plugin.order = 20\n")
    keep(tmp_path, {"region": {"value": "eu"}})
    result = start(tmp_path)
    assert state_of(result)["status"] == "needs-configuration"
    assert not os.path.exists(answers_file(tmp_path))
    assert QdServerPlugins.is_early_order(20) is True
    assert QdServerPlugins.is_early_order(21) is False
