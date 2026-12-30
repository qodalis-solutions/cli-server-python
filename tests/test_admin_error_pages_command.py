"""``admin maintenance`` and ``admin error-pages``: the settings console / errorPages from the terminal, through the config service (port of
``admin-error-pages-command.test.ts``)."""

from __future__ import annotations

import json
from contextlib import contextmanager
from typing import Any, Iterator

from fastapi.testclient import TestClient

from qodalis_server import InMemoryFileStorageProvider, QdServerOptions, create_qd_server
from qodalis_server.filesystem.file_service import WritePrecondition
from qodalis_server_admin import AdminBuildDeps, QdAdminBuilder

from .command_helpers import add_users, protect, run_command

HTML = "text/html,application/xhtml+xml"


class Host:
    def __init__(self, cli: Any, client: TestClient, tokens: dict[str, str]) -> None:
        self.cli, self.client, self.tokens = cli, client, tokens

    def run(self, line: str, token: str | None = None):
        return run_command(self.client, self.cli, line, token or self.tokens["root"])

    def get(self, path: str):
        return self.client.get(path, headers={"Accept": HTML})


@contextmanager
def setup(users: dict[str, list[str]] | None = None) -> Iterator[Host]:
    cli = create_qd_server(QdServerOptions(app={"name": "Demo Server"}, configure=lambda b: b.set_file_storage_provider(InMemoryFileStorageProvider())))
    # Changing a setting needs a signed-in caller: the users plugin protects the server, `root` may do everything
    protect(cli)
    admin = QdAdminBuilder().set_credentials("admin", "adminpass").set_jwt_secret("cmd-test").build(
        AdminBuildDeps(registry=cli.registry, event_socket_manager=cli.event_socket_manager, builder=cli.builder))
    cli.mount_plugin(admin)
    try:
        with TestClient(cli.app, raise_server_exceptions=False) as client:
            yield Host(cli, client, add_users(client, users or {}))
    finally:
        admin.log_buffer.uninstall_handler()


def test_maintenance_status_on_sites_answer_503_off_and_json():
    with setup() as h:
        assert "Maintenance is off" in h.run("admin maintenance").plain
        assert "Maintenance is on" in h.run("admin maintenance on").plain
        assert "Maintenance is ON" in h.run("admin maintenance status").plain
        assert json.loads(h.run("admin maintenance status --json").text[h.run("admin maintenance status --json").text.index("{"):])["maintenance"] is True
        assert h.get("/nowhere").status_code == 503
        assert "Maintenance is off" in h.run("admin maintenance off").plain
        assert h.get("/nowhere").status_code == 404


def test_maintenance_needs_config_write_to_switch():
    with setup({"viewer": ["commands:execute", "admin:access", "config:read"]}) as h:
        refused = h.run("admin maintenance on", h.tokens["viewer"])
        assert "config:write" in refused.plain + json.dumps(refused.body)
        assert h.run("admin maintenance status", h.tokens["viewer"]).exit_code == 0


def test_error_pages_show_set_html_reset_validation_not_found():
    with setup() as h:
        listing = h.run("admin error-pages")
        assert "notFound" in listing.plain and "built-in" in listing.plain
        assert "Page not found" in h.run("admin error-pages show 404").plain
        custom = "<html><body>Gone: {{path}} {{status}}</body></html>"
        assert "The 404 page is set" in h.run(f"admin error-pages set 404 --html '{custom}'").plain
        assert "Gone: {{path}}" in h.run("admin error-pages show notFound").plain
        assert "Page not found" in h.run("admin error-pages show 404 --default").plain
        assert "custom" in h.run("admin error-pages").plain
        assert "Gone: /nope 404" in h.get("/nope").text
        assert "built-in one again" in h.run("admin error-pages reset 404").plain
        assert "Page not found" in h.run("admin error-pages show 404").plain
        bad = h.run('admin error-pages set 404 --html "<script>x</script>"')
        assert bad.exit_code == 1 and "Error:" in bad.plain
        assert "name the page" in h.run("admin error-pages set 418 --html x").plain
        assert "usage: admin error-pages set" in h.run("admin error-pages set 404").plain
        assert "not both" in h.run("admin error-pages set 404 --html x --file /a.html").plain


def test_error_pages_set_file_reads_a_file_of_files_the_permissions():
    users = {"writer": ["commands:execute", "admin:access", "config:read", "config:write"], "viewer": ["commands:execute", "admin:access", "config:read"]}
    with setup(users) as h:
        files = h.cli.builder.plugin_services.get("filesystem.files")
        h.client.portal.call(files.mkdir, "/pages")
        h.client.portal.call(files.write, "/pages/503.html", b"<html><body>Back soon {{serverName}}</body></html>", WritePrecondition(unconditional=True))
        assert "The 503 page is set" in h.run("admin error-pages set 503 --file /pages/503.html").plain
        assert "Back soon" in h.run("admin error-pages show 503").plain
        assert h.run("admin error-pages set 503 --file /pages/none.html").exit_code == 1
        assert "missing permission files:read" in h.run("admin error-pages set 503 --file /pages/503.html", h.tokens["writer"]).plain
        refused = h.run("admin error-pages reset 503", h.tokens["viewer"])
        assert "config:write" in refused.plain + json.dumps(refused.body)
        assert h.run("admin error-pages reset 503", h.tokens["writer"]).exit_code == 0
