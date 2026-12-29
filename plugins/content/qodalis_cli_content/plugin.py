"""The content plugin's entry point (``qodalis_cli.plugins``, ``builder.add_plugin``): articles and news links, feed importers
and comments, kept in memory or in a database of the databases plugin, managed from the Console, the terminal (``content``)
and MCP, and served to the host's site through the public API (``/api/qcli/content/public``).  The importer and the
scheduled publishing are jobs of the jobs plugin when it is loaded."""

from __future__ import annotations

from typing import Any

from qodalis_cli_server_abstractions import CliPluginEntryInfo
from qodalis_cli_server_abstractions.config import CliConfigConnectionDeclaration, CliConfigSettingDefinition, CliConfigValidation, add_config_hints
from qodalis_cli_server_abstractions.connections import chosen_sql_name

from .builder import CliContentBuilder

#: The plugin, for ``builder.add_plugin`` (the marketplace's record says it for an installed copy).  The databases plugin is
#: optional: loaded first when present (the jobs plugin is found when the server starts, whatever its order).
plugin = CliPluginEntryInfo(
    id="content", package="qodalis-cli-server-plugin-content", title="Content", icon="📰",
    optional={"databases": "*"},
)


def _settings() -> list[CliConfigSettingDefinition]:
    """Its settings (code options of the same keys are their defaults; ``store``, ``sources``, ``fetcher`` from code)."""
    restart = {"requires_restart": True}
    return [
        CliConfigSettingDefinition(key="database", label="Database", type="connection", requires_restart=True,
                                   description="The database that keeps the content; empty: the default SQL connection; None: in memory (lost on a restart)",
                                   connection=CliConfigConnectionDeclaration(kind="sql", optional=True, none_label="None (in memory)", legacy={"emptyMeans": "none"})),
        CliConfigSettingDefinition(key="publicBaseUrl", label="Public base URL",
                                   description="Where the articles live on the site (https://example.com/blog): feed and sitemap links are <url>/<slug>",
                                   type="string", default="", validation=CliConfigValidation(pattern=r"^(|https?://\S+)$"), **restart),
        CliConfigSettingDefinition(key="publicApiBaseUrl", label="Public API base URL",
                                   description="The server's address from outside (https://api.example.com): the feeds' self links; empty: taken from the request",
                                   type="string", default="", validation=CliConfigValidation(pattern=r"^(|https?://\S+)$"), **restart),
        CliConfigSettingDefinition(key="cacheSeconds", label="Cache (seconds)", description="max-age of the public API's responses",
                                   type="number", default=60, validation=CliConfigValidation(min=0, max=86400), **restart),
        CliConfigSettingDefinition(key="feedTitle", label="Feed title", description="The title of the RSS and Atom feeds",
                                   type="string", default="Articles", validation=CliConfigValidation(max=200), **restart),
        CliConfigSettingDefinition(key="feedDescription", label="Feed description", description="The RSS channel description (default: the title)",
                                   type="string", default="", validation=CliConfigValidation(max=500), **restart),
    ]


def settings() -> list[CliConfigSettingDefinition]:
    """The settings with the hints of the form: groups, units, placeholders, visibility and choices (keys, defaults and stored values unchanged)."""
    return add_config_hints(_settings(), {
        "publicBaseUrl": {"placeholder": "https://example.com/blog"},
        "publicApiBaseUrl": {"placeholder": "https://api.example.com"},
        "cacheSeconds": {"unit": "seconds"},
    })


def legacy_settings() -> list[CliConfigSettingDefinition]:
    """The settings of a server without connections (a host that loads the plugin before the connections service exists): the database is a name."""
    return [CliConfigSettingDefinition(key="database", label="Database",
                                   description="The databases plugin's database to keep the content in (its name); empty: in memory, lost on restart",
                                   type="string", default="", validation=CliConfigValidation(max=64), requires_restart=True) if s.key == "database" else s for s in settings()]


async def create_plugin(context: Any) -> Any:
    provider = await context.settings(title="Content", description="Articles, feed importers and comments", settings=settings() if getattr(context, "connections", None) is not None else legacy_settings())

    def text(key: str) -> str:
        return str(provider.value("settings", key) or "").strip()

    builder = CliContentBuilder().set_audit(context.audit).set_logger(context.logger)
    if context.notifications is not None:
        builder.set_notifications(context.notifications)
    store = context.options.get("store")
    # The connection the setting names (empty: the default SQL one; none: no database); a server without connections reads the old name
    named = text("database")
    database = chosen_sql_name(getattr(context, "connections", None), named)
    if database and not named and not (context.options.get("databases") or context.services.has("databases")):
        context.logger.warning("content: the databases plugin is not loaded: the content stays in memory")
        database = ""
    if store is not None:
        builder.use_store(store)
    elif database:
        databases = context.options.get("databases") or context.services.get("databases")
        if databases is None:
            return context.needs_configuration("the databases plugin (install databases, or add it before content)")
        builder.use_database(databases, database)
    if text("publicBaseUrl"):
        builder.public_base_url(text("publicBaseUrl"))
    if text("publicApiBaseUrl"):
        builder.public_api_base_url(text("publicApiBaseUrl"))
    if text("feedTitle") or text("feedDescription"):
        builder.feed_title(text("feedTitle") or "Articles", text("feedDescription") or None)
    max_age = provider.value("settings", "cacheSeconds")
    if max_age is None:
        max_age = provider.value("settings", "cacheMaxAge")
    if isinstance(max_age, (int, float)) and not isinstance(max_age, bool):
        builder.cache_max_age(int(max_age))
    for source in context.options.get("sources") or []:
        builder.add_source(**source)
    fetcher = context.options.get("fetcher")
    if fetcher is not None:
        builder.set_fetcher(fetcher)
    if context.options.get("on_import") is not None:
        builder.on_import(context.options["on_import"])
    if context.options.get("author_avatars") is not None:
        builder.author_avatars(context.options["author_avatars"])
    if context.options.get("background") is False:
        builder.background(False)
    if context.options.get("import_on_start") is True or context.options.get("importOnStart") is True:
        builder.import_on_start(True)
    result = builder.build()
    context.services.set("content", result)
    await result.start()
    return result
