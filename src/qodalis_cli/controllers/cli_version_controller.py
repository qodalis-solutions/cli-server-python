from __future__ import annotations

import os
import platform
from typing import Any, Callable

from fastapi import APIRouter

from ..version import server_version


def create_cli_version_router(
    *,
    enable_shell: bool = False,
    shell_auth: Callable[[], str | None] | None = None,
    extra_capabilities: Callable[[], dict[str, Any]] | None = None,
) -> APIRouter:
    """Create a FastAPI router for version discovery and server capabilities.

    Returns:
        A configured ``APIRouter`` with ``/versions`` and ``/capabilities`` endpoints.
    """
    router = APIRouter()

    @router.get("/versions")
    async def get_versions() -> dict[str, Any]:
        return {
            "supportedVersions": [1],
            "preferredVersion": 1,
            "serverVersion": server_version(),
        }

    @router.get("/capabilities")
    async def get_capabilities() -> dict[str, Any]:
        detected_os = (
            "darwin" if platform.system() == "Darwin"
            else "win32" if platform.system() == "Windows"
            else "linux"
        )

        shell = "powershell" if platform.system() == "Windows" else "bash"
        shell_path = (
            "C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe"
            if platform.system() == "Windows"
            else "/bin/bash"
        )

        capabilities: dict[str, Any] = {
            "shell": enable_shell,
            "os": detected_os,
            "shellPath": shell_path,
            "version": server_version(),
            "streaming": True,
        }
        if enable_shell:
            # users | token | custom | anonymous | locked (Appendix C1)
            capabilities["shellAuth"] = (shell_auth() if shell_auth else None) or "locked"
        if extra_capabilities:
            capabilities.update(extra_capabilities())
        return capabilities

    return router
