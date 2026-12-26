"""Health descriptions and ``lastError`` texts never show a URL's credentials (user info, query tokens, fragments): only scheme, host, port and path."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from qodalis_cli_server_abstractions import CliServiceHealth, redact_url, redact_urls_in_text

VECTORS = json.loads((Path(__file__).parent / "fixtures" / "2026-12-26-health-redaction-vectors.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("v", VECTORS, ids=[v["name"] for v in VECTORS])
def test_redact_url_the_vectors_shared_with_the_node_and_dotnet_servers(v):
    assert redact_url(v["input"]) == v["shown"]


def test_a_value_that_is_not_text_is_configured():
    assert redact_url(None) == "configured"
    assert redact_url(5) == "configured"


def test_redact_urls_in_text_redacts_every_url_and_leaves_the_rest():
    assert redact_urls_in_text("connect to https://u:p@host:8080/x?token=abc failed: ECONNREFUSED, then redis://:pw@cache:6379/0") == (
        "connect to https://host:8080/x failed: ECONNREFUSED, then redis://cache:6379/0"
    )
    assert redact_urls_in_text("plain message") == "plain message"
    assert redact_urls_in_text("see (https://a:b@h/p).") == "see (https://h/p)."


SECRET_URL = "https://user:hunter2@plugins.test/api?token=s3cr3t"


def leaks(text) -> bool:
    return any(s in (text or "") for s in ("hunter2", "s3cr3t", "user:"))


def test_the_health_list_shows_no_credentials_in_a_description_or_a_last_error_whoever_registered_or_reported_them():
    health = CliServiceHealth()
    health.register("x", "X", f"reads {SECRET_URL}")
    health.report_failure("x", RuntimeError(f"GET {SECRET_URL} failed with 500"))
    entry = health.state()[0]
    assert not leaks(entry["description"]) and not leaks(entry["lastError"])
    assert "https://plugins.test/api" in entry["lastError"]
    health.register("x", "X", f"now {SECRET_URL}")
    assert not leaks(health.state()[0]["description"])
    health.report_failure("y", f"plain string {SECRET_URL}")
    assert not leaks(next(s for s in health.state() if s["id"] == "y")["lastError"])


def test_a_description_that_is_not_a_url_is_untouched():
    health = CliServiceHealth()
    health.register("w", "Weather", "Open-Meteo")
    assert health.state()[0]["description"] == "Open-Meteo"


def test_the_admin_plugin_lists_the_plugin_store_and_the_pypi_registry_without_the_credentials_of_the_configured_urls(tmp_path):
    from qodalis_cli import create_cli_server
    from qodalis_cli_admin import AdminBuildDeps, CliAdminBuilder

    async def fetch(*_a, **_k):
        raise RuntimeError("not reached")

    result = create_cli_server()
    admin = CliAdminBuilder().set_credentials("admin", "pass").set_jwt_secret("secret-for-redaction-tests-xxxxxxxx").set_marketplace(
        {"url": SECRET_URL, "dir": str(tmp_path), "fetch": fetch, "pypi_url": "https://u:hunter2@pypi.test/simple?token=s3cr3t"},
    ).build(AdminBuildDeps(registry=result.registry, event_socket_manager=result.event_socket_manager, builder=result.builder))
    admin.log_buffer.uninstall_handler()
    try:
        result.mount_plugin(admin)
        entries = {s["id"]: s for s in result.service_health.state()}
        assert entries["plugin-store"]["description"] == "https://plugins.test/api"
        assert entries["pypi-registry"]["description"] == "https://pypi.test/simple"
    finally:
        admin.dispose()
