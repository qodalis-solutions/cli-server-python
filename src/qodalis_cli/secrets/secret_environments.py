"""Environments of secrets (spec 1b.6): the known list and the environment of a server."""

from __future__ import annotations

import os
from typing import Mapping, Optional

from qodalis_cli_server_abstractions import is_valid_secret_environment

#: The default of the setting ``secrets.environments``.
DEFAULT_SECRET_ENVIRONMENTS = "dev, staging, prod"


def parse_known_environments(setting: Optional[str], current: Optional[str] = None) -> list[str]:
    """The known environments: the setting split on commas, trimmed, lower-cased, invalid and empty names and duplicates dropped, in order, then the
    server's own environment when it is not in the list."""
    out: list[str] = []
    for part in ("" if setting is None else str(setting)).split(","):
        name = part.strip().lower()
        if is_valid_secret_environment(name) and name not in out:
            out.append(name)
    if current and current not in out:
        out.append(current)
    return out


def resolve_secret_environment(option: Optional[str], env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """The environment of a server: the option, else ``QCLI_ENVIRONMENT``; none is the base.  A wrong name is an error (the server does not start)."""
    source = os.environ if env is None else env
    from_env = (source.get("QCLI_ENVIRONMENT") or "").strip()
    from_option = option is not None and option != ""
    value = option if from_option else from_env
    if value is None or value == "":
        return None
    if not is_valid_secret_environment(value):
        raise ValueError(f'{"the option environment" if from_option else "QCLI_ENVIRONMENT"} is "{value}": an environment is lower case letters, digits and - (1 to 32 characters)')
    return value
