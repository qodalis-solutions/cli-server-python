"""Fluent builder of the site plugin."""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Awaitable, Callable, Optional, Sequence

from fastapi import APIRouter

from ._compat import SITE_DATA_CHANGED_EVENT, FILES_API_MEMBERS, get_file_usage_registry, has_files_api
from qodalis_server_abstractions import register_plugin_health, CliModule, ICliCommandProcessor, QdEventDeclaration, QdEventPublishOptions, QdRoutePermission, event_fields

from .actions import SITE_ACTION_PRESSED_EVENT
from .console_page import site_page
from .controller import SITE_PERMISSION_ENTRIES, SITE_PREFIX, create_site_router
from .memory_store import MemorySiteStore
from .model import SITE_PUBLIC_PREFIX, SitePermissions
from .public import create_public_router
from .serve import SiteHostGate, SiteRootMiddleware, site_not_found_owner
from .service import SiteService
from .data import explorer_of, sources_of
from .flow_steps import create_site_flow_steps
from .service_base import SiteServiceOptions, change_of
from .store import SiteStore
from .themes import default_bundled_themes_dir

PURGE_JOB_ID = "site-purge-submissions"
SITE_CHANGED_EVENT = "site:changed"
SITE_PUBLISHED_EVENT = "site:published"
SITE_FORM_SUBMITTED_EVENT = "site:form-submitted"
SITE_PAGE_SAVED_EVENT = "site:page-saved"
SITE_PAGE_PUBLISHED_EVENT = "site:page-published"
SITE_THEME_APPLIED_EVENT = "site:theme-applied"
SITE_THEME_INSTALLED_EVENT = "site:theme-installed"
SITE_THEME_REMOVED_EVENT = "site:theme-removed"
SITE_ADDRESS_CHANGED_EVENT = "site:address-changed"
SITE_SUBMISSION_STATUS_EVENT = "site:submission-status-changed"
SITE_PAGE_UNPUBLISHED_EVENT = "site:page-unpublished"
SITE_PUBLISH_FAILED_EVENT = "site:publish-failed"
SITE_MEDIA_ADDED_EVENT = "site:media-added"
SITE_PAGE_NOT_FOUND_EVENT = "site:page-not-found"


def _package_version() -> str:
    try:
        from importlib.metadata import version

        return version("qodalis-server-plugin-site")
    except Exception:  # noqa: BLE001
        return "1.0.0"


class _SiteModule(CliModule):
    def __init__(self, processor: ICliCommandProcessor, version: str) -> None:
        self._processors = [processor]
        self._version = version

    @property
    def name(self) -> str:
        return "site"

    @property
    def version(self) -> str:
        return self._version

    @property
    def description(self) -> str:
        return "Site builder: sites, pages, publishing, versions, redirects, forms and uploads"

    @property
    def icon(self) -> str:
        return "🌐"

    @property
    def processors(self) -> Sequence[ICliCommandProcessor]:
        return self._processors


SITE_EVENTS = [
    QdEventDeclaration(
        SITE_CHANGED_EVENT, "A site changed (a page, a menu, a publish, ...): every copy of the server reads its routing table again", "Site",
        audience="internal", triggers=False, sample={"kind": "page", "action": "update", "siteId": "01H..."},
        schema=event_fields({"kind": "string", "action": "string", "siteId": "string"}),
    ),
    QdEventDeclaration(
        SITE_DATA_CHANGED_EVENT, "Rows of a data source changed (a data set, approved submissions, articles, ...): every copy of the server drops the rows it kept", "Site",
        audience="internal", triggers=False, publishable=True, sample={"source": "content", "collection": "articles"},
        schema=event_fields({"source": "string", "collection": "string"}),
    ),
    QdEventDeclaration(
        SITE_PUBLISHED_EVENT, "A site was published: a new version is live", "Site", audience={"permission": SitePermissions.READ},
        sample={"siteId": "01H...", "siteName": "Company", "versionId": "01H...", "number": 3, "note": ""},
        schema=event_fields({"siteId": "string", "siteName": "string",
                             "cause": {"type": "string", "description": "person, flow (a step of a flow caused it) or auto (the server built the site again, after a text change)"},
                             "versionId": "string", "number": "integer", "note": "string"}),
    ),
    QdEventDeclaration(
        SITE_ACTION_PRESSED_EVENT, "A visitor pressed a button of a site that starts a flow (a flow starts from it with the site and the action as filters). The page (pageId, pagePath, "
        "pageTitle) comes from the request of the visitor and may be forged: a flow must not trust it for anything that matters", "Site", audience={"permission": SitePermissions.EDIT},
        sample={"siteId": "01H...", "siteName": "Company", "actionId": "callback", "actionName": "Request a callback", "pageId": "01H...", "pagePath": "/pricing", "input": {},
                "fields": {"plan": "pro"}, "visitor": {"addressHash": "a1b2...", "userAgent": "Mozilla/5.0", "language": "en"}},
        schema=event_fields({"siteId": "string", "siteName": "string", "actionId": "string", "actionName": "string",
                             "pageId": {"type": "string", "description": "The page the button was on (empty when unknown)"}, "pagePath": "string", "pageTitle": "string",
                             "input": {"type": "object", "description": "The fixed values the action hands to the flow"},
                             "fields": {"type": "object", "description": "The values the visitor sent, by field name, checked against the action's field list"},
                             "visitor": {"type": "object", "description": "addressHash (a salted hash, never the address), userAgent, language"},
                             "test": {"type": "boolean", "description": "A test run started from the Console"}}),
    ),
    QdEventDeclaration(
        SITE_FORM_SUBMITTED_EVENT, "A visitor submitted a form of a site (spam is not reported)", "Site", audience={"permission": SitePermissions.FORMS},
        sample={"siteId": "01H...", "siteName": "Company", "formId": "01H...", "formName": "Contact", "submissionId": "01H...", "data": {"email": "ana@example.com"}, "pagePath": "/contact"},
        schema=event_fields({"siteId": "string", "siteName": "string", "formId": "string", "formName": "string", "submissionId": "string", "data": "object", "pagePath": "string"}),
    ),
    QdEventDeclaration(
        SITE_PAGE_SAVED_EVENT, "A page of a site was created, saved or restored (a draft: it is not live until published)", "Site", audience={"permission": SitePermissions.READ},
        sample={"siteId": "01H...", "siteName": "Company", "pageId": "01H...", "title": "About", "slug": "about", "revision": 4, "action": "update"},
        schema=event_fields({"siteId": "string", "siteName": "string", "pageId": "string", "title": "string", "slug": "string", "revision": "integer",
                             "action": {"type": "string", "description": "create, update, duplicate or restore"}}),
    ),
    QdEventDeclaration(
        SITE_PAGE_PUBLISHED_EVENT, "A page went live with a publish of its site", "Site", audience={"permission": SitePermissions.READ},
        sample={"siteId": "01H...", "siteName": "Company", "pageId": "01H...", "title": "About", "path": "/about", "revision": 4, "versionId": "01H..."},
        schema=event_fields({"siteId": "string", "siteName": "string", "pageId": "string", "title": "string", "path": "string", "revision": "integer", "versionId": "string"}),
    ),
    QdEventDeclaration(
        SITE_THEME_APPLIED_EVENT, "The look (theme) of a site was changed: a theme applied or taken back, the theme tokens edited, or a site made from a theme (nothing is published)", "Site",
        audience={"permission": SitePermissions.READ},
        sample={"siteId": "01H...", "siteName": "Company", "themeId": "harbor", "themeVersion": "3.1.1", "scheme": "pine", "change": "apply"},
        schema=event_fields({"siteId": "string", "siteName": "string", "themeId": {"type": "string", "description": "The theme the site is on now; base is the built-in look"},
                             "themeVersion": {"type": "string", "description": "Its version; null for base"}, "scheme": {"type": "string", "description": "The colour scheme chosen; null when none"},
                             "change": {"type": "string", "description": "apply, restore, create (a site made from a theme) or tokens (the theme form was edited)"}}),
    ),
    QdEventDeclaration(
        SITE_THEME_INSTALLED_EVENT, "A theme was installed or updated on the server (an upload, an export of a site, the Plugin store)", "Site",
        audience={"permission": SitePermissions.THEMES},
        sample={"themeId": "harbor", "name": "Harbor", "version": "3.1.1", "source": "upload", "updated": False},
        schema=event_fields({"themeId": "string", "name": "string", "version": "string", "source": {"type": "string", "description": "bundled, store, upload or export"},
                             "updated": {"type": "boolean", "description": "An earlier version was replaced"}, "previousVersion": "string"}),
    ),
    QdEventDeclaration(
        SITE_THEME_REMOVED_EVENT, "A theme was removed from the server", "Site", audience={"permission": SitePermissions.THEMES},
        sample={"themeId": "harbor", "name": "Harbor", "version": "3.1.1", "source": "upload"},
        schema=event_fields({"themeId": "string", "name": "string", "version": "string", "source": "string"}),
    ),
    QdEventDeclaration(
        SITE_ADDRESS_CHANGED_EVENT, "The address of a site (its path or hosts) was changed", "Site", audience={"permission": SitePermissions.READ},
        sample={"siteId": "01H...", "siteName": "Company", "pathPrefix": "/shop", "hosts": [], "previousPathPrefix": "", "previousHosts": [], "rebuilt": False},
        schema=event_fields({"siteId": "string", "siteName": "string", "pathPrefix": "string", "hosts": "array", "previousPathPrefix": "string", "previousHosts": "array", "rebuilt": "boolean"}),
    ),
    QdEventDeclaration(
        SITE_SUBMISSION_STATUS_EVENT, "The status of a form submission changed (a person or a flow approved, rejected, marked it)", "Site",
        audience={"permission": SitePermissions.FORMS},
        sample={"siteId": "01H...", "siteName": "Company", "formId": "01H...", "formName": "Guestbook", "submissionId": "01H...", "status": "approved", "previousStatus": "new"},
        schema=event_fields({"siteId": "string", "siteName": "string", "formId": "string", "formName": "string", "submissionId": "string",
                             "status": {"type": "string", "description": "new, read, approved, rejected, spam or done"}, "previousStatus": "string"}),
    ),
    QdEventDeclaration(
        SITE_PAGE_UNPUBLISHED_EVENT, "A page was taken offline with a publish of its site", "Site", audience={"permission": SitePermissions.READ},
        sample={"siteId": "01H...", "siteName": "Company", "pageId": "01H...", "title": "Old offer", "path": "/offer", "versionId": "01H..."},
        schema=event_fields({"siteId": "string", "siteName": "string", "pageId": "string", "title": "string", "path": "string", "versionId": "string"}),
    ),
    QdEventDeclaration(
        SITE_PUBLISH_FAILED_EVENT, "A publish of a site did not work (the build or the commit failed); nothing went live", "Site", audience={"permission": SitePermissions.READ},
        sample={"siteId": "01H...", "siteName": "Company", "error": "the home page must be published", "code": "home_not_published"},
        schema=event_fields({"siteId": "string", "siteName": "string", "error": "string", "code": "string"}),
    ),
    QdEventDeclaration(
        SITE_MEDIA_ADDED_EVENT, "A file was added to the media of a site (an upload or a link to a file of Files)", "Site", audience={"permission": SitePermissions.READ},
        sample={"siteId": "01H...", "siteName": "Company", "mediaId": "01H...", "path": "/data/site-media/logo.png", "name": "logo.png", "contentType": "image/png", "how": "upload"},
        schema=event_fields({"siteId": "string", "siteName": "string", "mediaId": "string", "path": "string", "name": "string", "contentType": "string",
                             "how": {"type": "string", "description": "upload or link"}}),
    ),
    QdEventDeclaration(
        SITE_PAGE_NOT_FOUND_EVENT, "A visitor asked a live site for an address it does not have (sampled: the same address at most once a minute, ten a minute per site; "
        "files with an extension are not reported)", "Site", audience={"permission": SitePermissions.READ},
        sample={"siteId": "01H...", "siteName": "Company", "path": "/old-page", "referrer": "https://example.com/"},
        schema=event_fields({"siteId": "string", "siteName": "string", "path": "string", "referrer": "string"}),
    ),
]


@dataclass
class QdSitePlugin:
    """The built plugin: mount it with ``result.mount_plugin(plugin)``.  The admin API is at ``prefix``
    (``/api/v1/qd/site``); the public routes (uploads, form posts) at ``/api/qd/site/public`` (anonymous); the published
    sites are served at the server's root by the plugin's middleware."""

    prefix: str
    router: APIRouter
    service: SiteService
    store: SiteStore
    module: CliModule
    #: Every route needs ``site:read`` on a protected server; the service checks the finer permission of each action.
    route_permissions: list[QdRoutePermission] = field(default_factory=list)
    permissions: list[dict[str, str]] = field(default_factory=list)
    console_pages: list[Any] = field(default_factory=list)
    #: ``(prefix, router)`` pairs mounted next to the admin API: the public routes.
    extra_routers: list[tuple[str, APIRouter]] = field(default_factory=list)
    #: CLI paths served without sign-in.
    public_qd_routes: list[str] = field(default_factory=list)
    #: Shared with other plugins as the plugin service ``site``.
    shared: list[tuple[str, Any]] = field(default_factory=list)
    #: The steps ``site.*`` (publish, pages, blocks, menus, media, texts, submissions, maintenance, theme) for the flows plugin (the server shares them as ``flows.steps:site``).
    flow_steps: Optional[dict[str, Any]] = None
    events: list[Any] = field(default_factory=lambda: list(SITE_EVENTS), repr=False)
    event_bus: Any = field(default=None, repr=False)
    _scheduler: Any = field(default=None, repr=False)
    _server: Any = field(default=None, repr=False)
    _background: bool = field(default=True, repr=False)
    _timer: Any = field(default=None, repr=False)
    _ready_task: Any = field(default=None, repr=False)
    #: The entry ``site`` ("Site builder") of the server's health list: ``failing`` when a bundled theme could not be installed.
    _health: Any = field(default=None, repr=False)
    _themes_settled: bool = field(default=False, repr=False)
    #: The last message of a bundled theme that could not be installed (kept until the health handle exists).
    _bundled_failure: Optional[str] = field(default=None, repr=False)

    def bundled_problem(self, message: str) -> None:
        """A bundled theme could not be installed: an error entry in the health list (the log has it already)."""
        self._bundled_failure = message
        if self._health is not None:
            self._health.failing(message)

    def bundled_settled(self) -> None:
        """The install of the bundled themes is over: the health entry is ``ok`` unless one of them failed."""
        self._themes_settled = True
        if self._health is not None and not self._bundled_failure:
            self._health.ok()

    def isolation_problem(self, message: Optional[str]) -> None:
        """The read of the isolated hosts failed (``message``) or works again (``None``): the health entry ``site`` follows, a bundled theme's failure stays."""
        if self._health is None:
            return
        if message:
            self._health.failing(message)
        elif self._bundled_failure:
            self._health.failing(self._bundled_failure)
        else:
            self._health.ok()

    @property
    def mcp_providers(self) -> list[Any]:
        """The ``site_*`` MCP tools, served when the server's MCP endpoint is on."""
        try:
            from .mcp_tools import SiteMcpToolProvider
        except ImportError:  # without the server package
            return []
        return [SiteMcpToolProvider(self.service)]

    def set_event_bus(self, bus: Any) -> None:
        self.event_bus = bus
        # Another copy of the server changed something: the routing table is read again
        bus.subscribe(SITE_CHANGED_EVENT, lambda _event: self.service.invalidate_routing())
        # A source (this plugin on another copy, the content plugin, ...) changed rows: the cached rows are dropped
        bus.subscribe(SITE_DATA_CHANGED_EVENT, self._on_data_changed)

    def _on_data_changed(self, event: Any) -> None:
        data = getattr(event, "data", None)
        if data is None and isinstance(event, dict):
            data = event.get("data", event)
        source = data.get("source") if isinstance(data, dict) else None
        if isinstance(source, str):
            collection = data.get("collection")
            self.service.data.invalidate(source, collection if isinstance(collection, str) else None)
        else:
            self.service.data.invalidate()

    def on_mount(self, server: Any) -> None:
        """Hook called by ``QdServerResult.mount_plugin``: serves the published sites at the root, finds the jobs
        plugin's scheduler (mount it first) for the purge job (else an hourly timer) and prepares the store."""
        self._server = server
        # The bundled themes are an entry of the health list (``site``): ``failing`` with the message when one cannot be installed
        if self._health is not None:
            self._health.unregister()
        self._health = register_plugin_health(getattr(getattr(server, "builder", None), "plugin_services", None), "site", "Site builder", "The bundled themes")
        if self._bundled_failure:
            self._health.failing(self._bundled_failure)
        elif self._themes_settled:
            self._health.ok()
        self.service.on_isolation_health = self.isolation_problem
        app = getattr(server, "app", None)
        if app is not None:
            from starlette.middleware import Middleware

            # Not ``add_middleware``: a plugin installed from the marketplace is mounted after the app started, which Starlette refuses.
            # Innermost (appended): a request still passes the host guard, CORS and the sign-in middleware first
            app.user_middleware.append(Middleware(SiteRootMiddleware, service=self.service))
            # Outermost (index 0): a site that keeps the Console off its hosts (``isolateHost``) is answered before the host guard's neighbours, CORS and the sign-in
            # middleware can say anything else
            app.user_middleware.insert(0, Middleware(SiteHostGate, service=self.service))
            app.middleware_stack = None
            self._keep_gate_outermost(app)
        self.find_scheduler()
        self._spawn_ready()

    @staticmethod
    def _keep_gate_outermost(app: Any) -> None:
        """A plugin mounted after this one may insert its own middleware at index 0 (the Console's root redirect, the public API's): the host gate is moved back to
        the front each time the middleware stack is built, so no other middleware ever sees a request of an isolated host first."""
        if getattr(app, "_site_gate_first", False) or not hasattr(app, "build_middleware_stack"):
            return
        build = app.build_middleware_stack

        def build_with_gate_first() -> Any:
            stack = app.user_middleware
            gates = [m for m in stack if getattr(m, "cls", None) is SiteHostGate]
            stack[:] = [*gates, *(m for m in stack if getattr(m, "cls", None) is not SiteHostGate)]
            return build()

        app.build_middleware_stack = build_with_gate_first
        app._site_gate_first = True

    def _spawn_ready(self) -> None:
        try:
            self._ready_task = asyncio.get_running_loop().create_task(self.service.store.ready())
        except RuntimeError:
            return
        self.service.themes.ensure_started()

    def find_scheduler(self) -> bool:
        if not self._background:
            return False
        scheduler = self._scheduler
        if scheduler is None:
            services = getattr(getattr(self._server, "builder", None), "plugin_services", None)
            if services is not None and services.has("jobs.scheduler"):
                scheduler = services.get("jobs.scheduler")
        if scheduler is not None:
            self._scheduler = scheduler
            register_purge_job(scheduler, self.service)
            return True
        if self._timer is None:
            try:
                self._timer = asyncio.get_running_loop().create_task(self._purge_loop())
            except RuntimeError:
                pass
        return False

    async def _purge_loop(self) -> None:
        while True:
            await asyncio.sleep(3600)
            try:
                await self.service.purge_submissions()
            except Exception as err:  # noqa: BLE001
                self.service._warn(f"site: purging submissions failed: {err}")

    async def start(self) -> None:
        """Prepares the store (creates the schema).  Await it before the server serves requests to fail early.  The bundled themes are installed in the
        background (every read of a theme waits for it, the server does not): see :meth:`themes_ready`."""
        await self.service.store.ready()
        self.service.themes.ensure_started()

    async def themes_ready(self) -> None:
        """Resolves when the bundled themes are installed (never raises)."""
        await self.service.themes.when_ready()

    def dispose(self) -> None:
        """Stops the timer (the purge fallback) and takes the usage provider out of the filesystem plugin's registry."""
        unregister = getattr(self, "_usage_unregister", None)
        if unregister is not None:
            unregister()
            self._usage_unregister = None
        if self._health is not None:
            self._health.unregister()
            self._health = None
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        # the check of the trust the Plugin store gave
        self.service.stop_theme_trust_check()
        # the refusals counted in the last second are written (best effort; the store may be closed already)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._flush_refusals())
        self._flush_task = task

    async def _flush_refusals(self) -> None:
        try:
            await self.service.actions.flush_refusals()
        except Exception:  # noqa: BLE001
            pass


def _job_base() -> Any:
    from qodalis_server_abstractions.jobs import IQdJob

    return IQdJob


class _PurgeJob(_job_base()):  # type: ignore[misc]
    """``site-purge-submissions``: removes the form submissions older than the retention of their form."""

    def __init__(self, service: SiteService) -> None:
        self._service = service

    async def execute_async(self, context: Any, cancellation_event: asyncio.Event) -> None:
        removed = await self._service.purge_submissions()
        context.properties["removed"] = removed
        if removed == 0:
            context.discard()


def register_purge_job(scheduler: Any, service: SiteService) -> None:
    if PURGE_JOB_ID in scheduler.registrations:
        return
    from qodalis_server_abstractions.jobs import QdJobOptions

    scheduler.register(_PurgeJob(service), QdJobOptions(
        id=PURGE_JOB_ID, name="Site: purge old submissions", description="Removes the form submissions older than the retention of their form",
        group="site", tags=["site"], interval="1h", max_retries=0,
    ))


try:  # an older filesystem plugin does not tell who asks: its callers see the names as before
    from qodalis_server_filesystem import usage_caller as _usage_caller
except ImportError:  # pragma: no cover
    _usage_caller = None


def _for_caller(found: dict) -> dict:
    """The usages as the caller of the files request may see them: a site's name and its Console link only with ``site:read`` (``a site`` for anyone else; no caller
    known, or a server without sign-in, means everything is allowed)."""
    auth = _usage_caller.get() if _usage_caller is not None else None
    can = getattr(auth, "can", None) if auth is not None else None
    if auth is None or (callable(can) and can(SitePermissions.READ)):
        return found
    return {path: [{**u, "label": "a site", "link": None} for u in rows] for path, rows in found.items()}


class _SiteUsageProvider:
    """What the site plugin tells the filesystem plugin about the files it links: where they are used (``Site <name>: <n> pages``, linking to
    the site's Media tab), and the follow-up of a move or rename (``path`` and ``name`` of the link), an overwrite (the link is refreshed)
    and a delete (the link shows as missing: its status is computed)."""

    plugin = "site"

    def __init__(self, service: SiteService) -> None:
        self._service = service

    async def usages(self, paths: list[str]) -> dict:
        return _for_caller(await self._service.file_usages(paths))

    async def usages_under(self, folder: str) -> dict:
        return _for_caller(await self._service.file_usages_under(folder))

    async def on_moved(self, source: str, dest: str) -> None:
        await self._service.file_moved(source, dest)

    async def on_changed(self, path: str) -> None:
        await self._service.file_changed(path)

    def on_removed(self, path: str) -> None:  # a removed file is not marked: the status of a link is computed from the file when it is read
        return None


def _register_usage(service: SiteService, services: Any) -> Callable[[], None]:
    """Registers the provider with the usage registry of the server (``filesystem.usage``), else with the one of the process."""
    registry = services.get("filesystem.usage") if services is not None and services.has("filesystem.usage") else None
    if registry is None and get_file_usage_registry is not None:
        registry = get_file_usage_registry()
    if registry is None:  # a filesystem plugin of an older release has no usage registry: the media are not reported as in use there
        service._warn("site: this filesystem plugin has no file usage registry: the files of the media are not shown as in use (update the filesystem plugin)")
        return lambda: None
    return registry.register(_SiteUsageProvider(service))


class QdSiteBuilder:
    """The site plugin: several sites, a page tree of blocks, drafts and publishing, revisions, site versions with
    rollback, redirects, menus, forms, uploads, a zip export and the published sites, served at the server's root.
    Python does not render: the Console builds with the site engine and uploads the files.  In memory by default;
    :meth:`use_database` keeps it in the tables of a database of the databases plugin.

    Example::

        plugin = QdSiteBuilder().use_database(databases, "main").use_services(builder.plugin_services).build()
        result.mount_plugin(plugin)
    """

    def __init__(self) -> None:
        self._store: Optional[SiteStore] = None
        self._files: Optional[Callable[[], Any]] = None
        self._max_upload_mb = 10
        self._cache_seconds = 60
        self._submissions_per_hour = 10
        self._submissions_per_form_per_hour: Optional[int] = None
        self._keep_versions = 20
        self._data_max_rows = 1000
        self._data_cache_seconds: float = 30
        self._services: Any = None
        self._audit: Any = None
        self._notifications: Any = None
        self._scheduler: Any = None
        self._background = True
        self._console_dir: str | bool | None = None
        self._now: Optional[Callable[[], datetime]] = None
        self._log: Optional[logging.Logger] = None
        self._theme_scripts: str | Callable[[], str] = "allow"
        self._bundled_themes_dir: str | bool | None = None
        self._block_packs_disabled: Optional[Callable[[], list]] = None
        self._block_packs_save: Optional[Callable[[list], Awaitable[None]]] = None
        self._capabilities_of: Optional[Callable[[str], Optional[list]]] = None
        self._plugin_store: Optional[Callable[[], Any]] = None

    # -- store

    def use_memory(self) -> "QdSiteBuilder":
        """Keeps the sites in an in-memory store (the default; lost on a restart, uploads included)."""
        self._store = MemorySiteStore()
        return self

    def use_database(self, databases: Any, name: str = "main") -> "QdSiteBuilder":
        """Keeps the sites in a database of the databases plugin (``QdSite*``, migration source ``qd-site``, created when
        the plugin starts); ``databases``: its ``QdDatabases``, or the plugin result."""
        from .sql_store import SqlSiteStore

        registry = databases if hasattr(databases, "require") else databases.databases
        runner = registry.require(name)
        store = SqlSiteStore(runner.options.connection, table_prefix=runner.options.table_prefix,
                             schema=runner.options.schema, tables=dict(runner.options.tables or {}))
        if store.migration_source.name not in runner.source_names:
            runner.add_source(store.migration_source)
        self._store = store
        return self

    def use_connection(self, connection: Any, *, table_prefix: Optional[str] = None, schema: Optional[str] = None,
                       tables: Optional[dict[str, str]] = None) -> "QdSiteBuilder":
        """Keeps the sites in the database a ``QdSqlConnection`` opens, creating the tables itself."""
        from .sql_store import SqlSiteStore

        self._store = SqlSiteStore(connection, table_prefix=table_prefix, schema=schema, tables=tables)
        return self

    def use_store(self, store: SiteStore) -> "QdSiteBuilder":
        """Uses a store of your own."""
        self._store = store
        return self

    # -- options

    def use_files(self, files: Any) -> "QdSiteBuilder":
        """The file service of the filesystem plugin (``filesystem.files``), or a function returning it: the media of a site are files of
        Files.  :meth:`use_services` finds it on every use when this is not called."""
        self._files = files if callable(files) and not hasattr(files, "stat") else (lambda: files)
        return self

    def max_upload_mb(self, mb: float) -> "QdSiteBuilder":
        self._max_upload_mb = mb
        return self

    def cache_seconds(self, seconds: int) -> "QdSiteBuilder":
        """``Cache-Control: public, max-age=`` of the served pages (default 60 seconds)."""
        self._cache_seconds = int(seconds)
        return self

    def submissions_per_form_per_hour(self, count: int) -> "QdSiteBuilder":
        """The most form posts per hour one form takes in total, from all addresses (default 1000, as the press limiter's site limit)."""
        self._submissions_per_form_per_hour = int(count)
        return self

    def submissions_per_hour(self, count: int) -> "QdSiteBuilder":
        """The most form posts per hour from one address to one form (default 10)."""
        self._submissions_per_hour = int(count)
        return self

    def keep_versions(self, count: int) -> "QdSiteBuilder":
        """The versions kept per site, newest first (default 20; the active one is never deleted)."""
        self._keep_versions = int(count)
        return self

    def data_max_rows(self, count: int) -> "QdSiteBuilder":
        """The most rows fetched of a collection of a data source (default 1000, at most 5000)."""
        self._data_max_rows = int(count)
        return self

    def data_cache_seconds(self, seconds: float) -> "QdSiteBuilder":
        """How long the rows of a collection are kept per process (default 30 seconds; 0: not at all)."""
        self._data_cache_seconds = seconds
        return self

    def use_services(self, services: Any) -> "QdSiteBuilder":
        """The server's plugin services: where the data sources other plugins share (``site.sources:<id>``) and the data explorer are found, on every use."""
        self._services = services
        return self

    def theme_scripts(self, mode: str | Callable[[], str]) -> "QdSiteBuilder":
        """Whether the scripts of installed themes run on the sites: ``allow`` (default), ``official`` (only bundled and Plugin store themes) or ``deny``.
        Without them the pages are built without the scripts and the install says so.  A function is read on every use."""
        if not callable(mode) and mode not in ("allow", "official", "deny"):
            raise ValueError("theme_scripts: allow, official or deny")
        self._theme_scripts = mode
        return self

    def block_pack_settings(self, disabled: Callable[[], list], save: Callable[[list], Awaitable[None]]) -> "QdSiteBuilder":
        """The setting ``disabledBlockPacks``: ``disabled()`` gives the ids of the packs switched off (read on every use) and ``await save(ids)`` stores a change.  Without
        it the switches are kept in memory."""
        self._block_packs_disabled = disabled
        self._block_packs_save = save
        return self

    def capabilities_of(self, read: Callable[[str], Optional[list]]) -> "QdSiteBuilder":
        """The seam of the plugin capabilities: ``read(plugin id)`` gives what a loaded plugin declared (a pack with scripts needs ``visitor-scripts``, any pack
        ``site-blocks``), or ``None`` for a plugin the server did not load (not checked).  Not set (the default): the loader's record (the plugin service
        ``server.plugins``, looked up on every use; without it no plugin is checked)."""
        self._capabilities_of = read
        return self

    def use_plugin_store(self, store: Any) -> "QdSiteBuilder":
        """The Plugin store client (``PluginStoreApi`` of the admin plugin: ``url``, ``json``, ``download``, ``integrity``, ``unpack``) or a function returning it (read on every
        use).  Not set (the default): the plugin service ``plugin-store`` of the server, looked up on every use; without one every store route answers 503 ``store_unavailable``."""
        self._plugin_store = store if callable(store) and not hasattr(store, "json") else (lambda: store)
        return self

    def set_bundled_themes_dir(self, directory: str | bool) -> "QdSiteBuilder":
        """Where the packed bundled themes are (``<id>-<version>.zip`` made by ``scripts/pack_themes.py``); by default the folder inside the package.  ``False`` installs none."""
        self._bundled_themes_dir = directory
        return self

    def render(self, mode: str) -> "QdSiteBuilder":
        """Only ``client`` is supported: this server does not render, the Console builds and uploads (``/bundle`` and
        ``/versions``) and ``/publish`` answers 409 ``render_on_client``."""
        if mode != "client":
            raise ValueError("the Python site plugin cannot render on the server: render('client')")
        return self

    def use_jobs(self, scheduler: Any) -> "QdSiteBuilder":
        """The jobs plugin's scheduler: the job ``site-purge-submissions`` (found when mounted when not given)."""
        self._scheduler = scheduler
        return self

    def background(self, enabled: bool = True) -> "QdSiteBuilder":
        """Whether this process runs the purge of old submissions (default True)."""
        self._background = bool(enabled)
        return self

    def set_audit(self, audit: Any) -> "QdSiteBuilder":
        """Where changes are audited: ``async def audit(entry: dict)`` (``context.audit``), or an ``IAuditStore``."""
        if hasattr(audit, "log") and not callable(audit):
            store = audit

            async def to_store(entry: dict[str, Any]) -> None:
                from qodalis_server_abstractions import AuditEntry

                await store.log(AuditEntry(**entry))

            audit = to_store
        self._audit = audit
        return self

    def set_notifications(self, notifications: Any) -> "QdSiteBuilder":
        """The server's notifications (or a function returning them): a stored submission of a form with ``notify``
        notifies the holders of ``site:forms``."""
        self._notifications = notifications if callable(notifications) and not hasattr(notifications, "notify") else (lambda: notifications)
        return self

    def set_logger(self, log: logging.Logger) -> "QdSiteBuilder":
        self._log = log
        return self

    def set_clock(self, now: Callable[[], datetime]) -> "QdSiteBuilder":
        """The clock (tests)."""
        self._now = now
        return self

    def set_console_dir(self, directory: str | bool) -> "QdSiteBuilder":
        """Where the Console's Site page is; by default the copy inside the package (``console/``).  ``False`` leaves it out."""
        self._console_dir = directory
        return self

    # -- build

    def build(self) -> QdSitePlugin:
        store = self._store or MemorySiteStore()
        services = self._services
        files_raw = self._files or (lambda: services.get("filesystem.files") if services is not None and services.has("filesystem.files") else None)
        holder: dict[str, Any] = {}
        old_files = {"warned": False}

        def files() -> Any:
            """The file service when it can do what the media need; an older filesystem plugin has not: the media are then off, with one log line."""
            found = files_raw()
            if found is not None and not has_files_api(found):
                if not old_files["warned"]:
                    old_files["warned"] = True
                    plugin = holder.get("plugin")
                    warn = plugin.service._warn if plugin is not None else (lambda m: None)
                    warn(f"site: this filesystem plugin has no {', '.join(m for m in FILES_API_MEMBERS if not callable(getattr(found, m, None)))} (an older release): the media of the sites are off (update the filesystem plugin)")
                return None
            return found


        def loader_capabilities(plugin: str) -> Optional[list]:
            loader = services.get("server.plugins") if services is not None and callable(getattr(services, "has", None)) and services.has("server.plugins") else None
            read = getattr(loader, "capabilities_of", None)
            return read(plugin) if callable(read) else None

        async def publish_event(event_type: str, data: dict, chain: Optional[dict] = None) -> None:
            bus = holder.get("plugin") and holder["plugin"].event_bus
            if bus is not None:
                # what a step of a flow caused goes one hop deeper than its run, with the run's correlation id (the flows plugin's loop guard)
                options = QdEventPublishOptions(hops=chain["hops"], correlation_id=chain.get("correlationId")) if chain else None
                await bus.publish(event_type, data, options=options)

        async def changed(event: str, properties: dict) -> None:
            change = change_of(event)
            bus = holder["plugin"].event_bus if "plugin" in holder else None
            if bus is not None:
                try:
                    await bus.publish(SITE_CHANGED_EVENT, {"kind": change["kind"], "action": change["action"], "siteId": str(properties.get("siteId") or "")})
                except Exception:  # noqa: BLE001
                    pass

        async def scope_of(flow_id: str, version: Optional[int] = None) -> Optional[dict]:
            """What the flow belongs to as the running version declares it (the flows plugin's ``scope_of``), or None."""
            flows = services.get("flows") if services is not None and callable(getattr(services, "has", None)) and services.has("flows") else None
            finder = getattr(flows, "scope_of", None)
            return await finder(flow_id, version) if finder is not None else None

        version = _package_version()
        service = SiteService(SiteServiceOptions(
            store=store, files=files, version=version, render="client", max_upload_mb=self._max_upload_mb,
            cache_seconds=self._cache_seconds, submissions_per_hour=self._submissions_per_hour, submissions_per_form_per_hour=self._submissions_per_form_per_hour, keep_versions=self._keep_versions,
            data_max_rows=self._data_max_rows, data_cache_seconds=self._data_cache_seconds, services=self._services,
            sources=sources_of(self._services) if self._services is not None else None,
            explorer=explorer_of(self._services) if self._services is not None else None,
            flows=lambda: services.get("flows") if services is not None and callable(getattr(services, "has", None)) and services.has("flows") else None,
            tasks=lambda: services.get("tasks") if services is not None and callable(getattr(services, "has", None)) and services.has("tasks") else None,
            audit=self._audit, changed=changed, publish_event=publish_event, notifications=self._notifications, now=self._now, logger=self._log,
            theme_scripts=self._theme_scripts, bundled_themes_dir=self._bundled_themes_dir,
            block_packs_disabled=self._block_packs_disabled, block_packs_save=self._block_packs_save, capabilities_of=self._capabilities_of or loader_capabilities,
            plugin_store=self._plugin_store, background=self._background,
        ))
        # The bundled themes are installed once the store is ready; reads of themes wait for it, the server does not
        bundled = self._bundled_themes_dir
        service.themes.start_bundled(None if bundled is False else (bundled if isinstance(bundled, str) else default_bundled_themes_dir()), store.ready, service._warn,
                                     lambda m: holder["plugin"].bundled_problem(m) if "plugin" in holder else holder.setdefault("failure", m),
                                     lambda: holder["plugin"].bundled_settled() if "plugin" in holder else holder.setdefault("settled", True))
        from .commands import CliSiteCommandProcessor

        page = site_page(self._console_dir)
        plugin = QdSitePlugin(
            prefix=SITE_PREFIX,
            router=create_site_router(service),
            service=service,
            store=store,
            module=_SiteModule(CliSiteCommandProcessor(service), version),
            route_permissions=[QdRoutePermission(SITE_PREFIX, SitePermissions.READ, SitePermissions.READ)],
            permissions=[dict(p) for p in SITE_PERMISSION_ENTRIES],
            console_pages=[page] if page else [],
            extra_routers=[(SITE_PUBLIC_PREFIX, create_public_router(service))],
            public_qd_routes=[f"{SITE_PUBLIC_PREFIX}/*"],
            shared=[("site.blocks", service.blocks)],
            flow_steps={"plugin": "site", "steps": create_site_flow_steps(service, scope_of=scope_of)},
            _scheduler=self._scheduler,
            _background=self._background,
        )
        holder["plugin"] = plugin
        if holder.get("failure"):
            plugin._bundled_failure = holder["failure"]
        plugin._themes_settled = bool(holder.get("settled"))
        plugin._usage_unregister = _register_usage(service, services)
        # A live site at the root wins over the Console redirect of ``/`` (service ``server.root``), whatever order the plugins mount in
        root = self._services.get("server.root") if self._services is not None and callable(getattr(self._services, "get", None)) else None
        if root is not None:
            async def owns_root(scope: Any) -> bool:
                return await service.serves_root(scope)

            root.owners.append(owns_root)
        # Maintenance, and the root site's own 404 for what no route serves (the server runs its not-found owners after every route)
        pages = self._services.get("server.errorPages") if self._services is not None and callable(getattr(self._services, "get", None)) else None
        if pages is not None:
            pages.not_found.append(site_not_found_owner(service))
        return plugin
