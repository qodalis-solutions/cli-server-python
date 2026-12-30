"""Server plugins from the marketplace (``/api/v1/qd/server/marketplace``): reading needs ``admin:access``,
installing, updating and removing ``plugins:install``.  Every change takes effect after a restart: 202 with
``restartRequired``.

- ``GET /`` — ``{ marketplaceUrl, install, platform: 'python', serverVersion, enabled }``
- ``GET /plugins?query=&page=&pageSize=&platform=`` — the marketplace's server plugins, annotated (``platform``,
  ``otherPlatforms``, ``autoInstall``, ``needsConfiguration``, ``updateAvailable``, ``allowed``, ``blockedReason``);
  ``platform``: ``this`` (default: the ones with a Python package), ``all``, ``node``, ``python`` or ``dotnet`` (400 for
  anything else). Plugins without a Python package are not installable here.
- ``GET /plugins/{name}`` — one plugin with its platforms and versions
- ``GET /installed`` — the installed plugins and how they run (``status``, ``loadedVersion``, ``error``, ``missing``,
  ``updateAvailable``, ``requires``, ``dependencies``, ``dependents``)
- ``GET /plan?action=install|update|remove&name=&version=`` — what the change does to the other plugins: installed or
  updated with it, already there, conflicts, dependents (``ok`` false when it cannot be done as is)
- ``POST /installed`` ``{ name, version?, dependencies? }`` — 202, the installed plugin with ``restartRequired`` and
  ``installed`` (its dependencies first); ``dependencies: false`` installs it alone; 409 ``dependency-conflict`` with
  the plan
- ``PUT /installed/{name}`` ``{ version?, force? }`` — 202 (200 with ``changed: false`` when it already is that
  version); 409 ``breaks-dependents`` with the plan unless ``force``
- ``DELETE /installed/{name}?force=true`` — 202, the removed plugin; 409 ``has-dependents`` with them unless ``force``
- ``GET /installed/{name}/setup`` — the setup wizard's plan and state (``plugins:install``); 404 ``no-setup`` for a plugin without setup
- ``PUT /installed/{name}/setup`` ``{ values?, grants?, finish? }`` — saves the answers and grants of a step; ``finish`` marks it done
  (400 ``setup-incomplete`` with the top-level ``missing`` keys while a required setting has no value); 400 with ``errors`` per key;
  409 ``needs-load`` / ``vault-read-only``
- ``POST /installed/{name}/setup/skip`` — marks the wizard skipped
"""

from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from qodalis_server_abstractions.config import has_qd_permission

from ..services.console_marketplace import ConsoleMarketplaceActor, ConsoleMarketplaceError
from ..services.plugin_setup_service import PluginSetupCaller, PluginSetupService
from ..services.server_plugin_marketplace import PLUGINS_INSTALL_PERMISSION, ServerPluginMarketplace
from .console_marketplace_controller import _body, _caller, _error, _int_param, _json


def create_server_marketplace_router(
    marketplace: ServerPluginMarketplace, auth_dependency: Any, setup: Optional[PluginSetupService] = None,
) -> APIRouter:
    """The server marketplace routes, to be included at ``/server/marketplace`` below the API prefix."""
    router = APIRouter()

    def can_install(request: Request, user: Any) -> ConsoleMarketplaceActor | JSONResponse:
        actor, permissions = _caller(request, user)
        if not has_qd_permission(permissions, PLUGINS_INSTALL_PERMISSION):
            return _json({"error": f"forbidden: missing permission {PLUGINS_INSTALL_PERMISSION}"}, 403)
        return actor

    def setup_caller(request: Request, user: Any) -> PluginSetupCaller | JSONResponse:
        actor, permissions = _caller(request, user)
        if not has_qd_permission(permissions, PLUGINS_INSTALL_PERMISSION):
            return _json({"error": f"forbidden: missing permission {PLUGINS_INSTALL_PERMISSION}"}, 403)
        return PluginSetupCaller(
            user_name=actor.user_name, user_id=actor.user_id, anonymous=actor.anonymous, permissions=list(permissions),
            language=request.headers.get("accept-language"),
        )

    @router.get("")
    @router.get("/")
    async def info(_user: Any = Depends(auth_dependency)) -> JSONResponse:
        return _json(marketplace.info())

    @router.get("/plugins")
    async def search(request: Request, _user: Any = Depends(auth_dependency)) -> JSONResponse:
        try:
            q = request.query_params
            # ``platform=all&platform=node`` is ``all,node``: invalid
            platforms = q.getlist("platform")
            if q.get("refresh") in ("1", "true"):
                await marketplace.lists.refresh("search")
            return _json(await marketplace.search(
                q.get("query"), _int_param(q.get("page"), "page", 1_000_000), _int_param(q.get("pageSize"), "pageSize", 100),
                ",".join(platforms) if platforms else None,
            ))
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @router.get("/plugins/{name:path}")
    async def details(name: str, request: Request, _user: Any = Depends(auth_dependency)) -> JSONResponse:
        try:
            if request.query_params.get("refresh") in ("1", "true"):
                await marketplace.lists.refresh(f"details:{name}")
            return _json(await marketplace.details(name))
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @router.get("/plan")
    async def plan(request: Request, _user: Any = Depends(auth_dependency)) -> JSONResponse:
        try:
            q = request.query_params
            return _json(await marketplace.plan(q.get("action"), q.get("name"), q.get("version")))
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @router.get("/installed")
    async def installed(_user: Any = Depends(auth_dependency)) -> JSONResponse:
        try:
            return _json(await marketplace.installed(check_updates=True))
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @router.post("/installed")
    async def install(request: Request, user: Any = Depends(auth_dependency)) -> JSONResponse:
        actor = can_install(request, user)
        if isinstance(actor, JSONResponse):
            return actor
        try:
            body = await _body(request)
            dependencies = body.get("dependencies")
            if dependencies is not None and not isinstance(dependencies, bool):
                raise ConsoleMarketplaceError(400, "invalid dependencies (true or false)")
            return _json(await marketplace.install_plugin(
                body.get("name"), body.get("version"), actor, dependencies=dependencies is not False,
            ), 202)
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    # The setup wizard of an installed plugin (``name`` may hold a ``/``); before the routes that take the whole path as the name
    if setup is not None:
        @router.get("/installed/{name:path}/setup")
        async def setup_view(name: str, request: Request, user: Any = Depends(auth_dependency)) -> JSONResponse:
            caller = setup_caller(request, user)
            if isinstance(caller, JSONResponse):
                return caller
            try:
                return _json(await setup.view(name, caller))
            except Exception as exc:  # noqa: BLE001
                return _error(exc)

        @router.put("/installed/{name:path}/setup")
        async def setup_save(name: str, request: Request, user: Any = Depends(auth_dependency)) -> JSONResponse:
            caller = setup_caller(request, user)
            if isinstance(caller, JSONResponse):
                return caller
            try:
                return _json(await setup.save(name, await _body(request), caller))
            except Exception as exc:  # noqa: BLE001
                return _error(exc)

        @router.post("/installed/{name:path}/setup/skip")
        async def setup_skip(name: str, request: Request, user: Any = Depends(auth_dependency)) -> JSONResponse:
            caller = setup_caller(request, user)
            if isinstance(caller, JSONResponse):
                return caller
            try:
                return _json(await setup.skip(name, caller))
            except Exception as exc:  # noqa: BLE001
                return _error(exc)

    @router.put("/installed/{name:path}")
    async def update(name: str, request: Request, user: Any = Depends(auth_dependency)) -> JSONResponse:
        actor = can_install(request, user)
        if isinstance(actor, JSONResponse):
            return actor
        try:
            body = await _body(request)
            force = body.get("force")
            if force is not None and not isinstance(force, bool):
                raise ConsoleMarketplaceError(400, "invalid force (true or false)")
            result = await marketplace.update_plugin(name, body.get("version"), actor, force=force is True)
            return _json(result, 200 if result.get("changed") is False else 202)
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @router.delete("/installed/{name:path}")
    async def remove(name: str, request: Request, user: Any = Depends(auth_dependency)) -> JSONResponse:
        actor = can_install(request, user)
        if isinstance(actor, JSONResponse):
            return actor
        try:
            force = request.query_params.get("force")
            if force is not None and force not in ("true", "false"):
                raise ConsoleMarketplaceError(400, "invalid force (true or false)")
            return _json(await marketplace.remove_plugin(name, actor, force=force == "true"), 202)
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    return router
