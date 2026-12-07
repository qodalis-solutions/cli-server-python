"""Plugins controller — list and toggle registered modules."""

from __future__ import annotations

from typing import Any, Callable, Optional

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from ..services.module_registry import ModuleRegistry
from ..services.plugin_dependency_graph import installed_plugins_with_ids, plugin_dependency_graph


def plugin_states(builder: Any) -> list[Any]:
    """What this start loaded through the plugins' entries (``builder.server_plugins.states()``)."""
    server_plugins = getattr(builder, "server_plugins", None)
    states = getattr(server_plugins, "states", None)
    return list(states()) if callable(states) else []


def create_plugins_router(
    module_registry: ModuleRegistry,
    auth_dependency: Any,
    builder: Any = None,
    marketplace: Any = None,
    hidden_pages: Optional[Callable[[], set[str]]] = None,
) -> APIRouter:
    """Create a router with ``GET /plugins``, ``GET /plugins/installed``,
    ``GET /plugins/dependencies``, ``GET /plugins/{id}`` and
    ``POST /plugins/{id}/toggle``."""
    router = APIRouter()

    @router.get("/plugins/installed")
    async def list_installed_plugins(
        _user: dict[str, Any] = Depends(auth_dependency),
    ) -> list[dict[str, Any]]:
        """The installed server plugin packages (core, users, admin, jobs,
        storage providers, ...) with their versions, in the order added; each
        with its ``pluginId`` and, for a plugin loaded through its entry, its
        ``requires``, ``optional``, ``requiresCapability``, ``provides``,
        ``dependencies`` and ``dependents``."""
        plugins = getattr(builder, "installed_plugins", None) or []
        return installed_plugins_with_ids(plugins, plugin_states(builder))

    @router.get("/plugins/dependencies")
    async def dependency_graph(
        _user: dict[str, Any] = Depends(auth_dependency),
    ) -> dict[str, Any]:
        """The plugins' dependency graph (``{ nodes, edges }``)."""
        plugins = getattr(builder, "installed_plugins", None) or []
        return plugin_dependency_graph(plugin_states(builder), plugins)

    @router.get("/console/extensions")
    @router.get("/dashboard/extensions")
    async def list_console_extensions(
        _user: dict[str, Any] = Depends(auth_dependency),
    ) -> JSONResponse:
        """Pages plugins add to the Qodalis Console, in registration order
        (also served at the old ``/dashboard/extensions``).  Every page is
        listed; the Console hides those the user may not see and each
        plugin's own API enforces access."""
        # A core before the rename has only the old member
        extensions = getattr(builder, "console_extensions", None)
        if extensions is None:
            extensions = getattr(builder, "dashboard_extensions", None)
        extensions = extensions or []

        hidden = hidden_pages() if hidden_pages is not None else set()

        def view(e: Any) -> dict[str, Any]:
            # Pages installed from the marketplace are marked as such
            entry = e.to_dict()
            if marketplace is not None and marketplace.has_extension(e.id):
                entry = {**entry, "source": "marketplace"}
            # No ``menu`` field unless the page is hidden (``console`` config provider), so the answer is unchanged
            # when nothing is
            return {**entry, "menu": False} if e.id in hidden else entry

        return JSONResponse(
            content={"extensions": [view(e) for e in extensions]},
            headers={"Cache-Control": "no-cache"},
        )

    @router.get("/plugins")
    async def list_plugins(
        _user: dict[str, Any] = Depends(auth_dependency),
    ) -> list[dict[str, Any]]:
        return module_registry.list()

    @router.get("/plugins/{plugin_id}")
    async def get_plugin(
        plugin_id: str,
        _user: dict[str, Any] = Depends(auth_dependency),
    ) -> Any:
        try:
            return module_registry.get(plugin_id)
        except KeyError:
            return JSONResponse(
                status_code=404,
                content={"error": "Plugin not found", "code": "PLUGIN_NOT_FOUND"},
            )

    @router.post("/plugins/{plugin_id}/toggle")
    async def toggle_plugin(
        plugin_id: str,
        _user: dict[str, Any] = Depends(auth_dependency),
    ) -> Any:
        try:
            return module_registry.toggle(plugin_id)
        except (KeyError, ValueError):
            return JSONResponse(
                status_code=404,
                content={"error": "Plugin not found", "code": "PLUGIN_NOT_FOUND"},
            )

    return router
