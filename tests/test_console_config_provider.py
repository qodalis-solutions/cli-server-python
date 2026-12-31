"""The ``console`` config provider (admin plugin): settings of the Qodalis Console for every user.
``navigation.hiddenPages`` (plugin ids left out of the left menu): defaults, validation (also line breaks, which
Python's ``$`` would let through), duplicates kept as stored and removed when read, ``menu: false`` in the extensions
list (and its absence when nothing is hidden), the ``config:changed`` event.  The Node server's
``console-config-provider.test.ts``."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server.models import QdConsoleExtension
from qodalis_server_admin import AdminBuildDeps, QdAdminBuilder
from qodalis_server_abstractions.config import InMemoryConfigStore
from qodalis_server_admin.services.admin_config_providers import create_console_config_provider

from .command_helpers import V1

SECTION = f"{V1}/config/console/navigation"


class Host:
    def __init__(self, client: TestClient, result: Any, headers: dict[str, str]) -> None:
        self.client, self.result, self.headers = client, result, headers
        self.events: list[Any] = []
        result.event_bus.subscribe("config:*", self.events.append)

    def section(self) -> Any:
        res = self.client.get(f"{V1}/config/console", headers=self.headers)
        assert res.status_code == 200, res.text
        return res.json()

    def patch(self, value: Any) -> Any:
        return self.client.patch(SECTION, headers=self.headers, json={"changes": {"hiddenPages": value}})

    def extensions(self, path: str = "console") -> list[dict[str, Any]]:
        res = self.client.get(f"{V1}/{path}/extensions", headers=self.headers)
        assert res.status_code == 200, res.text
        return res.json()["extensions"]

    def stored(self) -> Any:
        return self.section()["sections"][0]["entries"][0]["value"]


@contextmanager
def start() -> Iterator[Host]:
    result = create_qd_server(QdServerOptions())
    result.builder.add_console_extension(QdConsoleExtension(id="billing", title="Billing", entry="/billing/admin.js"))
    result.builder.add_console_extension(QdConsoleExtension(id="weather", title="Weather", entry="/weather/admin.js"))
    admin = QdAdminBuilder().set_credentials("admin", "adminpass").set_jwt_secret("console-config-test").build(
        AdminBuildDeps(registry=result.registry, event_socket_manager=result.event_socket_manager, builder=result.builder),
    )
    result.mount_plugin(admin)
    try:
        with TestClient(result.app) as client:
            res = client.post(f"{V1}/auth/login", json={"username": "admin", "password": "adminpass"})
            assert res.status_code == 200, res.text
            yield Host(client, result, {"Authorization": f"Bearer {res.json()['token']}"})
    finally:
        admin.log_buffer.uninstall_handler()


@pytest.fixture
def host() -> Iterator[Host]:
    with start() as h:
        yield h


def test_it_is_listed_after_logs_with_its_title_description_order_and_one_navigation_entry_defaulting_to_empty(host):
    providers = host.client.get(f"{V1}/config", headers=host.headers).json()["providers"]
    ids = [p["id"] for p in providers]
    assert ids.index("console") == ids.index("logs") + 1
    provider = next(p for p in providers if p["id"] == "console")
    assert (provider["title"], provider["description"], provider["order"], provider["writable"]) == (
        "Qodalis Console", "Settings of the Qodalis Console for every user", 85, True,
    )
    assert provider["storage"]["kind"] == "store"
    # the root redirect is the sibling section ``address`` (tests/test_admin_redirect_root.py), the pages the server answers itself and maintenance ``errorPages``
    # (tests/test_admin_error_pages_command.py)
    section, address, error_pages = provider["sections"]
    assert address["id"] == "address" and [e["key"] for e in address["entries"]] == ["redirectRoot"]
    assert error_pages["id"] == "errorPages"
    assert (section["id"], section["title"], section["mutable"]) == ("navigation", "Navigation", True)
    [entry] = section["entries"]
    assert entry["key"] == "hiddenPages" and entry["label"] == "Pages hidden from the menu"
    assert entry["description"] == (
        "Console pages (plugin ids) left out of the left menu for every user; they stay reachable from the Plugins "
        "page and by their address"
    )
    assert (entry["type"], entry["value"], entry["default"]) == ("string[]", [], [])


def test_it_accepts_ids_stores_them_and_a_reset_returns_the_default(host):
    res = host.patch(["billing", "weather"])
    assert res.status_code == 200 and res.json()["applied"] == ["hiddenPages"]
    assert host.stored() == ["billing", "weather"]
    assert host.patch(None).status_code == 200
    assert host.stored() == []


def test_it_validates_at_most_100_ids_each_1_to_100_characters_of_the_allowed_set(host):
    ok = [f"page-{i}" for i in range(100)]
    assert host.patch(ok).status_code == 200
    assert host.patch([*ok, "one-more"]).status_code == 400
    assert host.patch(["a" * 100]).status_code == 200
    for bad in (["a" * 101], [""], ["has space"], ["slash/id"], ["ünï"], ["ok", "bad id"], "billing", [1], [["x"]]):
        assert host.patch(bad).status_code == 400, bad
    assert host.stored() == ["a" * 100]  # nothing invalid was kept
    for good in (["a"], ["A.b_c-1"], ["x.y"], []):
        assert host.patch(good).status_code == 200, good


def test_ids_with_a_line_break_are_rejected_also_a_trailing_one(host):
    for bad in (["billing\n"], ["billing\r"], ["bill\ning"], ["ok", "billing\r\n"]):
        res = host.patch(bad)
        assert res.status_code == 400, bad
    assert host.stored() == []


def test_the_stored_array_is_returned_as_stored_while_the_extensions_list_marks_a_page_once(host):
    assert host.patch(["weather", "weather"]).status_code == 200
    assert host.stored() == ["weather", "weather"]
    extensions = host.extensions()
    assert [e for e in extensions if e.get("menu") is False] == [
        {"id": "weather", "title": "Weather", "entry": "/weather/admin.js", "menu": False},
    ]
    assert len(extensions) == 2


def test_duplicates_are_removed_when_read():
    provider = create_console_config_provider()
    assert provider.hidden_pages() == set()  # nothing hidden by default
    import asyncio

    async def apply() -> None:
        await provider.attach_store(InMemoryConfigStore())
        await provider.update(
            "navigation", {"hiddenPages": ["billing", "weather", "billing", "billing", "weather"]},
        )

    asyncio.run(apply())
    assert provider.hidden_pages() == {"billing", "weather"}


def test_the_extensions_list_marks_hidden_pages_on_both_routes_and_leaves_the_others_untouched(host):
    before = host.extensions()
    assert before == [
        {"id": "billing", "title": "Billing", "entry": "/billing/admin.js"},
        {"id": "weather", "title": "Weather", "entry": "/weather/admin.js"},
    ]
    assert all("menu" not in e for e in before)

    host.patch(["weather", "weather", "unknown-page"])
    for path in ("console",):
        after = host.extensions(path)
        assert after == [
            {"id": "billing", "title": "Billing", "entry": "/billing/admin.js"},
            {"id": "weather", "title": "Weather", "entry": "/weather/admin.js", "menu": False},
        ]
        assert "menu" not in after[0]

    host.patch([])
    assert host.extensions() == before
    host.patch(None)
    assert host.extensions() == before


def test_a_change_publishes_config_changed_for_provider_console_section_navigation(host):
    count = len(host.events)
    host.patch(["billing"])
    assert len(host.events) == count + 1
    event = host.events[-1]
    assert event.type == "config:changed"
    assert event.audience.permission == "config:read"
    assert (event.data["provider"], event.data["section"], event.data["keys"], event.data["user"]) == (
        "console", "navigation", ["hiddenPages"], "admin",
    )


def test_a_trailing_line_break_gets_the_general_validators_exact_message(host):
    # the shared validator matches like JavaScript: `$` only at the very end, so the pattern itself rejects "billing\n"
    res = host.patch(["billing\n"])
    assert res.status_code == 400
    assert res.json() == {
        "error": "validation failed", "errors": {"hiddenPages": "'billing\n' must match ^[A-Za-z0-9._-]+$"},
    }


def test_the_shared_pattern_check_is_a_javascript_test():
    from qodalis_server_abstractions.config.config_validation import _matches

    assert _matches("^[a-z]+$", "abc") and not _matches("^[a-z]+$", "abc\n") and not _matches("^[a-z]+$", "abc\r")
    assert _matches("b", "abc")  # a search, not a full match
    assert _matches("^[$a]+$", "a$") and _matches(r"^a\$$", "a$") and not _matches(r"^a\$$", "a$\n")
    assert not _matches("^\\d+$", "٣")  # ASCII digits only, like JavaScript
    assert not _matches("(", "x")  # an invalid pattern matches nothing
