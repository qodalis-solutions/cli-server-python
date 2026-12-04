"""Qodalis CLI Docker plugin: containers, images, compose stacks, volumes and networks through the Docker Engine API, in the
Qodalis Console, the terminal, over MCP and at ``/api/v1/qcli/docker``."""

#: The package's icon on the Qodalis Console's plugins page (``CliInstalledPlugin.icon``).
__plugin_icon__ = "🐳"

from .builder import DOCKER_PERMISSION_ENTRIES, CliDockerBuilder, CliDockerPlugin
from .commands import DockerModule
from .console_page import DOCKER_CONSOLE_PAGE, DOCKER_CONSOLE_PREFIX
from .controller import DOCKER_ADMIN, DOCKER_EXEC, DOCKER_MANAGE, DOCKER_PREFIX, DOCKER_READ, create_docker_router
from .engine import DockerError, DockerHostConfig, EngineClient, parse_endpoint
from .exec_socket import EXEC_SOCKET_PATH, create_exec_handler
from .service import DockerService
from .settings import DockerSettings, docker_settings, read_docker_settings

__all__ = [
    "DOCKER_ADMIN",
    "DOCKER_CONSOLE_PAGE",
    "DOCKER_CONSOLE_PREFIX",
    "DOCKER_EXEC",
    "DOCKER_MANAGE",
    "DOCKER_PERMISSION_ENTRIES",
    "DOCKER_PREFIX",
    "DOCKER_READ",
    "EXEC_SOCKET_PATH",
    "CliDockerBuilder",
    "CliDockerPlugin",
    "DockerError",
    "DockerHostConfig",
    "DockerModule",
    "DockerService",
    "DockerSettings",
    "EngineClient",
    "create_docker_router",
    "create_exec_handler",
    "docker_settings",
    "parse_endpoint",
    "read_docker_settings",
]
