"""The Docker plugin's entry point (``qodalis_cli.plugins``, ``builder.add_plugin``): containers, images, compose stacks,
volumes and networks of Docker hosts (the Engine API), in the Console's Docker page, the terminal (``docker``), over MCP and
at ``/api/v1/qcli/docker``, with an interactive exec WebSocket.  The settings (config provider ``docker``) are read on every
call; without an ``endpoint`` the plugin is ``needs-configuration``: the socket is root-equivalent, so the host says which
one to use."""

from __future__ import annotations

from typing import Any

from qodalis_cli_server_abstractions import CliPluginEntryInfo

from .builder import CliDockerBuilder
from .settings import docker_settings, read_docker_settings

#: The plugin, for ``builder.add_plugin`` (the marketplace's record says it for an installed copy).
plugin = CliPluginEntryInfo(id="docker", package="qodalis-cli-server-plugin-docker", title="Docker", icon="🐳")


def settings() -> list[Any]:
    """Its settings (code options of the same keys are their defaults)."""
    return docker_settings()


async def create_plugin(context: Any) -> Any:
    provider = await context.settings(title="Docker", description="The Docker hosts the plugin manages", settings=settings())

    def current() -> Any:
        return read_docker_settings(lambda key: provider.value("settings", key))

    if not current().endpoint:
        return context.needs_configuration(provider.missing_required())
    builder = CliDockerBuilder().set_settings(current).set_audit(context.audit).set_logger(context.logger)
    if getattr(context, "data_dir", None):
        builder.set_data_dirs(context.data_dir, getattr(context, "server_data_dir", None))
    if getattr(context, "event_bus", None) is not None:
        builder.set_event_bus(context.event_bus)
    result = builder.build()
    # The flow step docker.container, for the flows plugin (read when it mounts and on server:plugins-changed)
    from .flow_steps import create_docker_flow_steps

    if getattr(context, "services", None) is not None:
        context.services.set("flows.steps:docker", create_docker_flow_steps(lambda: result.service))
    return result
