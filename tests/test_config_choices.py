"""Choice providers: the route, the 200 cap, validation of a setting against its provider, the core providers and the entry's hints.

Ported from cli-server-node ``src/__tests__/config-choices.test.ts``."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from qodalis_cli import CliServerOptions, create_cli_server
from qodalis_cli_admin import AdminBuildDeps, CliAdminBuilder
from qodalis_cli_server_abstractions import CliSecretSetOptions
from qodalis_cli_server_abstractions.config import (
    CliConfigChoice,
    CliConfigChoicesDeclaration,
    CliConfigConnectionDeclaration,
    CliConfigError,
    CliConfigSectionDefinition,
    CliConfigSettingDefinition,
    CliStoredConfigProvider,
    cli_config_context,
)
from qodalis_cli_server_abstractions.config.config_types import CliConfigCaller

pytestmark = pytest.mark.xdist_group("config-choices")

V1 = "/api/v1/qcli"
JWT_SECRET = "jwt-secret-for-tests-that-is-long-enough-for-hmac"
COLORS = [
    CliConfigChoice(value="red", label="Red", badge="warm"),
    CliConfigChoice(value="green", label="Green"),
    CliConfigChoice(value="blue", label="Blue sky"),
]
API = cli_config_context(None, "api")


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def definitions() -> list[CliConfigSettingDefinition]:
    return [
        CliConfigSettingDefinition(
            key="color", type="string", choices=CliConfigChoicesDeclaration(provider="colors"),
            placeholder="red", unit="x", group="Look", advanced=True,
        ),
        CliConfigSettingDefinition(key="palette", type="string[]", choices={"provider": "colors"}),
        CliConfigSettingDefinition(key="free", type="string[]", choices=CliConfigChoicesDeclaration(provider="colors", allow_custom=True)),
        CliConfigSettingDefinition(key="plain", type="string"),
        CliConfigSettingDefinition(key="db", type="connection", connection=CliConfigConnectionDeclaration(kind="sql", optional=True)),
    ]


class _Rig:
    def __init__(self, client: TestClient, cli: object, token: str, seen: list[dict]) -> None:
        self.c, self.cli, self.token, self.seen = client, cli, token, seen

    @property
    def h(self) -> dict[str, str]:
        return bearer(self.token)


@pytest.fixture(scope="module")
def rig():
    seen: list[dict] = []

    def colors(request):
        seen.append({"q": request.q, "params": dict(request.params)})
        return COLORS

    def configure(b):
        b.add_choice_provider("colors", colors)
        b.add_choice_provider("many", lambda request: [CliConfigChoice(value=f"item-{i}") for i in range(450)])
        b.add_config_provider(CliStoredConfigProvider(id="paint", title="Paint", sections=[CliConfigSectionDefinition(id="main", settings=definitions())]))

    cli = create_cli_server(CliServerOptions(configure=configure))
    admin = CliAdminBuilder().set_credentials("admin", "adminpass").set_jwt_secret(JWT_SECRET).build(AdminBuildDeps(
        registry=cli.registry, event_socket_manager=cli.event_socket_manager, builder=cli.builder,
    ))
    cli.mount_plugin(admin)
    try:
        with TestClient(cli.app) as client:
            token = client.post(f"{V1}/auth/login", json={"username": "admin", "password": "adminpass"}).json()["token"]
            yield _Rig(client, cli, token, seen)
    finally:
        admin.log_buffer.uninstall_handler()


def _json(choice: CliConfigChoice) -> dict:
    return choice.to_dict()


def test_the_route_lists_a_registered_provider_and_filters_by_q_on_value_and_label_other_query_parameters_reach_the_provider(rig):
    res = rig.c.get(f"{V1}/config/choices/colors", headers=rig.h)
    assert res.status_code == 200
    assert res.json() == {"items": [_json(c) for c in COLORS], "total": 3}
    assert res.headers["cache-control"] == "no-store"
    assert rig.c.get(f"{V1}/config/choices/colors?q=SKY", headers=rig.h).json() == {"items": [_json(COLORS[2])], "total": 1}
    assert [c["value"] for c in rig.c.get(f"{V1}/config/choices/colors?q=gr", headers=rig.h).json()["items"]] == ["green"]
    assert rig.c.get(f"{V1}/config/choices/colors?kind=sql&limit=3", headers=rig.h).status_code == 200
    assert rig.seen[-1]["params"] == {"kind": "sql", "limit": "3"}


def test_more_than_200_are_cut_to_200_total_says_how_many_matched(rig):
    body = rig.c.get(f"{V1}/config/choices/many", headers=rig.h).json()
    assert len(body["items"]) == 200 and body["total"] == 450
    assert rig.c.get(f"{V1}/config/choices/many?q=item-44", headers=rig.h).json()["total"] == 11


def test_an_unknown_provider_is_404_unknown_choice_provider_without_the_admin_session_401(rig):
    res = rig.c.get(f"{V1}/config/choices/nope", headers=rig.h)
    assert res.status_code == 404 and res.json()["code"] == "unknown_choice_provider"
    assert rig.c.get(f"{V1}/config/choices/colors").status_code == 401


def test_a_duplicate_or_invalid_provider_id_is_refused(rig):
    with pytest.raises(ValueError, match="already registered"):
        rig.cli.builder.add_choice_provider("colors", lambda request: [])
    with pytest.raises(ValueError, match="invalid choice provider id"):
        rig.cli.builder.add_choice_provider("Bad Id", lambda request: [])


async def _update(rig, changes):
    return await rig.cli.builder.config.update("paint", "main", {"changes": changes}, API)


async def test_a_string_setting_with_choices_refuses_a_value_outside_the_list_400_on_the_key_and_accepts_one_inside(rig):
    with pytest.raises(CliConfigError) as err:
        await _update(rig, {"color": "purple"})
    assert err.value.status == 400 and list(err.value.errors) == ["color"]
    assert (await _update(rig, {"color": "green"}))["applied"] == ["color"]
    assert (await _update(rig, {"color": ""}))["applied"] == ["color"]
    assert (await _update(rig, {"color": None}))["applied"] == ["color"]


async def test_string_list_checks_every_item_allow_custom_accepts_anything(rig):
    with pytest.raises(CliConfigError) as err:
        await _update(rig, {"palette": ["red", "teal"]})
    assert err.value.status == 400 and "teal" in err.value.errors["palette"]
    assert (await _update(rig, {"palette": ["red", "blue"]}))["applied"] == ["palette"]
    assert (await _update(rig, {"free": ["anything", "goes-*"]}))["applied"] == ["free"]


async def test_the_config_api_entry_carries_choices_connection_and_the_hints_as_declared_a_setting_that_declares_none_gets_none_of_those_keys(rig):
    view = await rig.cli.builder.config.get("paint", API)
    entries = {e["key"]: e for e in view["sections"][0]["entries"]}
    assert entries["color"]["choices"] == {"provider": "colors"}
    assert (entries["color"]["placeholder"], entries["color"]["unit"], entries["color"]["group"], entries["color"]["advanced"]) == ("red", "x", "Look", True)
    assert entries["free"]["choices"] == {"provider": "colors", "allowCustom": True}
    assert entries["db"]["type"] == "connection" and entries["db"]["connection"] == {"kind": "sql", "optional": True}
    assert sorted(entries["plain"]) == ["default", "description", "key", "label", "mutable", "origin", "requiresRestart", "sensitive", "source", "type", "value"]


async def test_the_core_providers_permissions_only_what_the_caller_holds_time_zones_cache_namespaces_mcp_tools_secrets(rig):
    config = rig.cli.builder.config
    caller = cli_config_context(CliConfigCaller(user_name="u", permissions=("config:read", "cache:read")), "api")
    perms = await config.choices("permissions", {"params": {}}, caller)
    names = [c["value"] for c in perms["items"]]
    assert "config:read" in names and "cache:read" in names and "secrets:read" not in names
    everything = await config.choices("permissions", {"params": {}}, cli_config_context(None))
    assert "secrets:read" in [c["value"] for c in everything["items"]]
    zones = await config.choices("time-zones", {"q": "Chisinau", "params": {}}, caller)
    assert [c["value"] for c in zones["items"]] == ["Europe/Chisinau"]
    await rig.cli.cache.namespace("probe").set("k", 1)
    assert "probe" in [c["value"] for c in (await config.choices("cache-namespaces", {"params": {}}, caller))["items"]]
    assert (await config.choices("mcp-tools", {"params": {}}, caller))["total"] >= 0
    # secrets: the list needs secrets:read, and shows shared secrets only
    secrets = rig.cli.builder.secrets
    await secrets.set("shared-one", "a-shared-value")
    await secrets.set("config:x:y:z", "managed-value", CliSecretSetOptions(managed=True))
    await secrets.set("owned", "owned-value-1", CliSecretSetOptions(owner="a-plugin"))
    assert (await config.choices("secrets", {"params": {}}, caller))["items"] == []
    reader = cli_config_context(CliConfigCaller(user_name="u", permissions=("config:read", "secrets:read")), "api")
    assert [c["value"] for c in (await config.choices("secrets", {"params": {}}, reader))["items"]] == ["shared-one"]


async def test_a_choice_request_without_config_read_is_403(rig):
    with pytest.raises(CliConfigError) as err:
        await rig.cli.builder.config.choices("colors", {"params": {}}, cli_config_context(CliConfigCaller(user_name="u", permissions=("cache:read",)), "api"))
    assert err.value.status == 403
