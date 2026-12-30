"""The site plugin's entry point (``qodalis_server.plugins``, ``builder.add_plugin``): a site builder.  Several sites, pages
made of blocks, drafts and publishing, revisions, site versions with rollback, redirects, menus, forms and uploads, with the
Console's Site page, the ``site`` terminal commands, MCP tools, the admin API (``/api/v1/qd/site``), the public routes
(``/api/qd/site/public``) and the published sites themselves, served at the server's root by host name or path.  With a
``database`` setting it keeps everything in that database of the databases plugin (``QdSite*`` tables); without one, in
memory.  Uploads are files under ``mediaDir``.  This server does not render: the Console builds and uploads."""

from __future__ import annotations

import os
from typing import Any

from qodalis_server_abstractions import QdPluginEntryInfo
from qodalis_server_abstractions.config import QdConfigConnectionDeclaration, QdConfigSettingDefinition, QdConfigValidation, add_config_hints
from qodalis_server_abstractions.connections import chosen_sql_name

from .builder import QdSiteBuilder

#: The plugin, for ``builder.add_plugin`` (the marketplace's record says it for an installed copy).  The databases and jobs
#: plugins are optional: loaded first when present.
plugin = QdPluginEntryInfo(
    id="site", package="qodalis-server-plugin-site", title="Site", icon="🌐",
    optional={"databases": "*", "jobs": "*"},
)

#: After the databases plugin and the jobs plugin whose database and scheduler it uses.
order = 60


def _settings() -> list[QdConfigSettingDefinition]:
    """Its settings (code options of the same keys are their defaults)."""
    return [
        QdConfigSettingDefinition(key="database", label="Database", type="connection", requires_restart=True,
                                   description="The database that keeps the sites; empty: the default SQL connection; None: in memory (lost on a restart)",
                                   connection=QdConfigConnectionDeclaration(kind="sql", optional=True, none_label="None (in memory)", legacy={"emptyMeans": "none"})),
        QdConfigSettingDefinition(key="mediaDir", label="Uploads directory", description="Where uploaded files are kept; empty: <dataDir>/site/media",
                                   type="string", default="", requires_restart=True, validation=QdConfigValidation(max=500)),
        QdConfigSettingDefinition(key="maxUploadMb", label="Largest upload", description="The largest file a site accepts as an upload",
                                   type="number", default=10, validation=QdConfigValidation(min=1, max=1024), requires_restart=True),
        QdConfigSettingDefinition(key="cacheSeconds", label="Cache seconds", description="Cache-Control max-age of the served pages",
                                   type="number", default=60, validation=QdConfigValidation(min=0, max=86400)),
        QdConfigSettingDefinition(key="submissionsPerHour", label="Submissions per hour", description="The most form posts per hour from one address to one form",
                                   type="number", default=10, validation=QdConfigValidation(min=1, max=10000)),
        QdConfigSettingDefinition(key="dataMaxRows", label="Rows fetched per collection", description="The most rows a site fetches of a collection of a data source",
                                   type="number", default=1000, validation=QdConfigValidation(min=1, max=5000)),
        QdConfigSettingDefinition(key="dataCacheSeconds", label="Data cache seconds", description="How long the rows of a collection are kept per process (0: not at all)",
                                   type="number", default=30, validation=QdConfigValidation(min=0, max=86400)),
        QdConfigSettingDefinition(key="keepVersions", label="Versions kept", description="The versions kept per site, newest first (the live one is never deleted)",
                                   type="number", default=20, validation=QdConfigValidation(min=1, max=1000)),
    ]


def settings() -> list[QdConfigSettingDefinition]:
    """The settings with the hints of the form (keys, defaults and stored values unchanged)."""
    return add_config_hints(_settings(), {
        "maxUploadMb": {"unit": "MB"}, "cacheSeconds": {"unit": "seconds"}, "dataCacheSeconds": {"unit": "seconds"}, "submissionsPerHour": {"unit": "per hour"},
    })


def legacy_settings() -> list[QdConfigSettingDefinition]:
    """The settings of a server without connections: the database is a name."""
    return [QdConfigSettingDefinition(key="database", label="Database",
                                      description="The name of a database of the databases plugin that keeps the sites; empty: in memory (lost on a restart)",
                                      type="string", default="", validation=QdConfigValidation(max=64), requires_restart=True) if s.key == "database" else s for s in settings()]


async def create_plugin(context: Any) -> Any:
    provider = await context.settings(title="Site", description="Sites, pages, publishing, forms and uploads",
                                      settings=settings() if getattr(context, "connections", None) is not None else legacy_settings())

    def text(key: str) -> str:
        return str(provider.value("settings", key) or "").strip()

    def number(key: str) -> Any:
        value = provider.value("settings", key)
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    builder = QdSiteBuilder().set_audit(context.audit).set_logger(context.logger)
    named = text("database")
    database = chosen_sql_name(getattr(context, "connections", None), named)
    databases = context.options.get("databases") or (context.services.get("databases") if context.services.has("databases") else None)
    store = context.options.get("store")
    if store is not None:
        builder.use_store(store)
    elif database:
        if databases is None:
            if named:
                return context.needs_configuration("the databases plugin (install databases, or add it before site, or empty the database setting)")
            context.logger.warning("site: the databases plugin is not loaded: the sites stay in memory")
            database = ""
        else:
            builder.use_database(databases, database)
    directory = text("mediaDir")
    if directory:
        builder.media_dir(directory if os.path.isabs(directory) else os.path.join(context.server_data_dir, directory))
    elif database or store is not None:
        builder.media_dir(os.path.join(context.server_data_dir, "site", "media"))
    if number("maxUploadMb") is not None:
        builder.max_upload_mb(number("maxUploadMb"))
    if number("cacheSeconds") is not None:
        builder.cache_seconds(int(number("cacheSeconds")))
    if number("submissionsPerHour") is not None:
        builder.submissions_per_hour(int(number("submissionsPerHour")))
    if number("keepVersions") is not None:
        builder.keep_versions(int(number("keepVersions")))
    if number("dataMaxRows") is not None:
        builder.data_max_rows(int(number("dataMaxRows")))
    if number("dataCacheSeconds") is not None:
        builder.data_cache_seconds(number("dataCacheSeconds"))
    builder.use_services(context.services)
    if context.options.get("background") is False:
        builder.background(False)
    if context.notifications is not None:
        builder.set_notifications(lambda: context.notifications)
    scheduler = context.services.get("jobs.scheduler") if context.services.has("jobs.scheduler") else None
    if scheduler is not None:
        builder.use_jobs(scheduler)
    configure = context.options.get("configure")
    if callable(configure):
        configure(builder)
    result = builder.build()
    context.services.set("site", result.service)
    await result.start()
    return result
