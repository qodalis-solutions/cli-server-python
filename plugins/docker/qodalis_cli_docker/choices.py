"""The lists the plugin's settings and flow steps pick from."""

from __future__ import annotations

import re
from typing import Any

from qodalis_cli_server_abstractions.config import CliChoiceRegistration, CliConfigChoice

from .service import LOCAL_HOST, DockerService


def create_docker_choices(service: DockerService) -> list[CliChoiceRegistration]:
    """``docker.hosts`` (the configured hosts; ``docker:read``, or ``config:read`` for the settings form) and ``docker.containers`` (the containers of a
    host, stopped ones too, by name; param ``host``, default the default host; ``docker:read``).  A host that does not exist or cannot be reached has no
    containers here: the picker degrades to a text box instead of failing."""

    def hosts(request: Any) -> list[CliConfigChoice]:
        return [
            CliConfigChoice(value=name, description=config.endpoint, **({"badge": "default"} if name == LOCAL_HOST else {}))
            for name, config in service.host_configs().items()
        ]

    async def containers(request: Any) -> list[CliConfigChoice]:
        try:
            listing = await service.list_containers((request.params or {}).get("host") or None, all=True)
        except Exception:  # noqa: BLE001 - a host that is not there or not reachable: nothing to pick, not an error
            return []
        return [
            CliConfigChoice(value=re.sub(r"^/", "", str(c["name"])), description=" · ".join(x for x in (c.get("image"), c.get("state")) if x))
            for c in listing["containers"]
        ]

    return [
        CliChoiceRegistration(id="docker.hosts", permission=["docker:read", "config:read"], provider=hosts),
        CliChoiceRegistration(id="docker.containers", permission="docker:read", provider=containers),
    ]
