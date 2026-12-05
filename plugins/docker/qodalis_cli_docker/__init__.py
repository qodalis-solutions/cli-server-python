"""Qodalis CLI Docker plugin: containers, images, compose stacks, volumes and networks through the Docker Engine API, in the
Qodalis Console, the terminal, over MCP and at ``/api/v1/qcli/docker``."""

#: The package's icon on the Qodalis Console's plugins page (``CliInstalledPlugin.icon``).
__plugin_icon__ = "🐳"

from .builder import DOCKER_PERMISSION_ENTRIES, CliDockerBuilder, CliDockerPlugin
from .commands import DockerModule
from .containers import (
    IN_PLACE_FIELDS, bind_allowed, canonical_spec, changed_fields, check_bind_mounts, check_privileged, compose_source_allowed, compose_source_verdict, container_mode_ref,
    has_bind_outside, has_gated_powers, nested_bind, host_network_named, map_spec, mask_spec, normalize_host_path, privileged_fields, resolve_masked, spec_from_inspect,
    uses_host_power, validate_spec,
)
from .console_page import DOCKER_CONSOLE_PAGE, DOCKER_CONSOLE_PREFIX
from .controller import DOCKER_ADMIN, DOCKER_EXEC, DOCKER_MANAGE, DOCKER_PREFIX, DOCKER_READ, create_docker_router
from .engine import DockerError, DockerHostConfig, EngineClient, parse_endpoint
from .exec_socket import EXEC_SOCKET_PATH, create_exec_handler
from .registries import (
    DOCKER_HUB, MAX_REGISTRIES, RegistryEntry, RegistryStore, check_password, check_username, docker_config_json, normalize_registry_server, registry_auth_header,
    registry_of_image, registry_secrets, scrub, to_registry,
)
from .run_options import (
    parse_duration, parse_mount, parse_options, parse_publish, parse_restart, parse_size, parse_volume, words_after_verb,
)
from .service import UNPROTECTED_TEXT, DockerCaller, DockerService, read_compose_file, unmanaged_warning
from .shapes import container_name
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
    "UNPROTECTED_TEXT",
    "EXEC_SOCKET_PATH",
    "CliDockerBuilder",
    "CliDockerPlugin",
    "DockerCaller",
    "DockerError",
    "DockerHostConfig",
    "DockerModule",
    "DockerService",
    "DockerSettings",
    "DOCKER_HUB",
    "EngineClient",
    "MAX_REGISTRIES",
    "RegistryEntry",
    "RegistryStore",
    "IN_PLACE_FIELDS",
    "bind_allowed",
    "canonical_spec",
    "changed_fields",
    "check_bind_mounts",
    "check_password",
    "check_privileged",
    "check_username",
    "compose_source_allowed",
    "compose_source_verdict",
    "container_mode_ref",
    "container_name",
    "create_docker_router",
    "create_exec_handler",
    "docker_config_json",
    "docker_settings",
    "has_bind_outside",
    "has_gated_powers",
    "host_network_named",
    "map_spec",
    "mask_spec",
    "nested_bind",
    "normalize_host_path",
    "normalize_registry_server",
    "parse_duration",
    "parse_endpoint",
    "parse_mount",
    "parse_options",
    "parse_publish",
    "parse_restart",
    "parse_size",
    "parse_volume",
    "privileged_fields",
    "read_compose_file",
    "registry_auth_header",
    "registry_of_image",
    "registry_secrets",
    "read_docker_settings",
    "resolve_masked",
    "scrub",
    "spec_from_inspect",
    "to_registry",
    "unmanaged_warning",
    "uses_host_power",
    "validate_spec",
    "words_after_verb",
]
