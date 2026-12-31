"""A server with every plugin of this repository that loads without an outside system (the databases are SQLite files, Docker has no daemon: its
tools are only listed), for the tool classes test (the Node ``tool-classes.test.ts``)."""

from __future__ import annotations

import importlib
import os
import tempfile
from typing import Any

from qodalis_server import InMemoryFileStorageProvider, QdServerOptions, QdShellOptions, create_qd_server
from qodalis_server.processors import CliHttpCommandProcessor
from qodalis_server_abstractions import QdCaller

ADMINISTRATOR = QdCaller(user_id="root", user_name="root", permissions=["*"])

#: (plugin module, options): the plugins that load here, in the order of the Node test.
PLUGINS: list[tuple[str, dict[str, Any]]] = [
    ("users", {"defaultAdminPassword": "rootpass1"}),
    ("databases", {"dialect": "sqlite", "name": "local"}),
    ("jobs", {}),
    ("data_explorer", {}),
    ("messaging", {"database": "local", "secret": "classes-secret", "devProvider": "capture"}),
    ("content", {}),
    ("flows", {}),
    ("reports", {}),
    ("tasks", {}),
    ("site", {}),
    ("identity", {}),
    ("docs", {}),
    ("portal", {}),
    ("public_api", {}),
    ("weather", {}),
]


def full_server(**options: Any) -> Any:
    """The server (``create_qd_server``); start it with ``TestClient(result.app)`` so the plugins load."""
    from qodalis_server_aws import AwsModule
    from qodalis_server_docker import DockerSettings, QdDockerBuilder
    from qodalis_server_admin import AdminBuildDeps, QdAdminBuilder

    directory = tempfile.mkdtemp(prefix="qd-tool-classes-")

    def configure(builder: Any) -> None:
        builder.set_file_storage_provider(InMemoryFileStorageProvider())
        for name, plugin_options in PLUGINS:
            values = dict(plugin_options)
            if name == "databases":
                values["connectionString"] = os.path.join(directory, "classes.db")
            builder.add_plugin(importlib.import_module(f"qodalis_server_{name}.plugin"), values)
        builder.add_processor(CliHttpCommandProcessor())
        builder.add_module(AwsModule())

    result = create_qd_server(QdServerOptions(
        data_dir=directory, allow_anonymous_admin=True, enable_shell=True, shell=QdShellOptions(allow_anonymous=True), configure=configure, mcp=True, **options,
    ))
    docker = (
        QdDockerBuilder()
        .set_settings(lambda: DockerSettings(endpoint="unix:///nonexistent/docker.sock"))
        .set_console_dir(False)
        .set_testing(sampler=False)
        .build()
    )
    result.mount_plugin(docker)
    admin = QdAdminBuilder().set_credentials("admin", "pass").set_jwt_secret("classes-secret").build(
        AdminBuildDeps(registry=result.registry, event_socket_manager=result.event_socket_manager, builder=result.builder),
    )
    admin.log_buffer.uninstall_handler()
    result.mount_plugin(admin)
    return result
