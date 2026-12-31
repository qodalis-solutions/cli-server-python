"""The demo's remote shell settings."""

from __future__ import annotations

import os


def shell_token_from_env() -> str | None:
    """The shared token of the shell's token mode: ``QD_SHELL_TOKEN`` (trimmed; unset or blank means none), as in the Node and .NET demo hosts."""
    return os.environ.get("QD_SHELL_TOKEN", "").strip() or None
