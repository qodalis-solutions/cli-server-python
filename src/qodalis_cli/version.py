"""The version of the server package (``qodalis-cli-server``), as ``/version``, ``/capabilities`` and ``/versions`` report it."""

from __future__ import annotations

from functools import lru_cache

PACKAGE_NAME = "qodalis-cli-server"


@lru_cache(maxsize=1)
def server_version() -> str:
    """The installed package version (``1.0.0b56``); ``0.0.0`` when the code runs without being installed."""
    try:
        from importlib.metadata import version

        return version(PACKAGE_NAME)
    except Exception:  # noqa: BLE001 - not installed as a package
        return "0.0.0"
