"""Demo CLI server with sample processors.

This demo showcases core CLI commands, the weather plugin, the jobs plugin,
the admin plugin (the Qodalis Console), and the pluggable file-storage provider system.
By default the server uses an in-memory file store, but you can switch to any
of the available providers by uncommenting the relevant section below.
"""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import uvicorn

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(name)s] %(levelname)s: %(message)s',
)
logger = logging.getLogger(__name__)

# Allow importing from the project root so ``plugins`` is accessible.
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi import APIRouter, Depends, Query

from qodalis_server import (
    QdMcpOptions,
    QdPermission,
    QdServerConfigOptions,
    QdServerOptions,
    QdServerRestartOptions,
    QdShellOptions,
    create_qd_server,
    CliHttpCommandProcessor,
    FileSystemOptions,
    InMemoryFileStorageProvider,
    OsFileStorageProvider,
    OsProviderOptions,
    install_log_redaction,
)
from qodalis_server_abstractions import DataExplorerProviderOptions
from qodalis_server_abstractions.config import (
    QdConfigSectionDefinition,
    QdConfigSettingDefinition,
    QdConfigValidation,
    QdStoredConfigProvider,
    JsonFileConfigStore,
)
from qodalis_server_abstractions.jobs import QdJobOptions

from qodalis_server_jobs import QdJobsBuilder
from qodalis_server_admin import QdAdminBuilder, AdminBuildDeps
from qodalis_server_users import QdUsersBuilder, InMemoryUserStore, QdCaller
from qodalis_server_public_api import QdPublicApiBuilder, PublicApiQuota
from qodalis_server_docs import QdDocsBuilder
from qodalis_server_portal import QdPortalBuilder

from demo_events import register_demo_events
from demo_module import DemoModule
from demo_reports import DEMO_REPORTS, RestJsonProvider, demo_signups, rest_sources, seed_demo_sales_data

from qodalis_server_weather import plugin as weather_plugin
from plugins.aws.qodalis_server_aws import AwsModule
from qodalis_server_data_explorer import plugin as data_explorer_plugin
from qodalis_server_data_explorer_sql import SqlDataExplorerProvider
from qodalis_server_data_explorer_postgres import PostgresDataExplorerProvider
from qodalis_server_data_explorer_mysql import MysqlDataExplorerProvider
from qodalis_server_data_explorer_mssql import MssqlDataExplorerProvider
from qodalis_server_data_explorer_redis import RedisDataExplorerProvider
from qodalis_server_data_explorer_elasticsearch import ElasticsearchDataExplorerProvider
from qodalis_server_data_explorer_sql import plugin as data_explorer_sql_plugin
from qodalis_server_data_explorer_postgres import plugin as data_explorer_postgres_plugin
from qodalis_server_data_explorer_mysql import plugin as data_explorer_mysql_plugin
from qodalis_server_data_explorer_mssql import plugin as data_explorer_mssql_plugin
from qodalis_server_data_explorer_mongo import plugin as data_explorer_mongo_plugin
from qodalis_server_data_explorer_redis import plugin as data_explorer_redis_plugin
from qodalis_server_data_explorer_elasticsearch import plugin as data_explorer_elasticsearch_plugin
from qodalis_server_abstractions import (
    DataExplorerLanguage,
    DataExplorerOutputFormat,
    DataExplorerTemplate,
)
from jobs import SampleHealthCheckJob
from demo_shell import shell_token_from_env
from demo_flows import CREATE_ACCOUNT_ACTION, demo_user_id, GREET_ACTION, HELLO_FROM_CODE_FLOW, ROLL_DICE_STEP, seed_demo_flow, seed_demo_people, seed_demo_tasks

# The demo folder: the example flow and job files live in ``flows/`` and ``jobs/`` next to this file
DEMO_DIR = os.path.dirname(os.path.abspath(__file__))


def _from_env(builder, method, variable):
    """``builder.<method>(<value of the environment variable>)`` when the variable is set (a Console build to serve instead of the packaged one)."""
    value = os.environ.get(variable)
    return getattr(builder, method)(value) if value else builder


# Hosts the HTTP step of flows and HTTP jobs may call: the weather-check flow and the ping-site job
DEMO_HTTP_HOSTS = ["api.open-meteo.com", "cli.qodalis.com"]

# ---------------------------------------------------------------------------
# File storage providers
# ---------------------------------------------------------------------------
# The CLI server ships with a pluggable IFileStorageProvider system.  Pick one
# of the providers below and pass it to ``builder.set_file_storage_provider()``
# inside the configure callback.
#
# 1) In-memory (default — files are lost when the server restarts):
#
#    provider = InMemoryFileStorageProvider()
#
# 2) OS / local filesystem (reads & writes real files; paths must be
#    explicitly allowed):
#
#    provider = OsFileStorageProvider(
#        OsProviderOptions(allowed_paths=["/tmp", "/app/data"])
#    )
#
# 3) JSON file (all files serialised into a single JSON file):
#
#    import importlib
#    _json_mod = importlib.import_module("plugins.filesystem-json")
#    provider = _json_mod.JsonFileStorageProvider(
#        _json_mod.JsonFileProviderOptions(file_path="./data.json")
#    )
#
# 4) SQLite (files stored in a local SQLite database):
#
#    import importlib
#    _sqlite_mod = importlib.import_module("plugins.filesystem-sqlite")
#    provider = _sqlite_mod.SqliteFileStorageProvider(
#        _sqlite_mod.SqliteProviderOptions(db_path="./files.db")
#    )
#
# 5) AWS S3 (files stored in an S3 bucket — requires boto3):
#
#    import importlib
#    _s3_mod = importlib.import_module("plugins.filesystem-s3")
#    provider = _s3_mod.S3FileStorageProvider(
#        _s3_mod.S3ProviderOptions(bucket="my-cli-files", region="us-east-1")
#    )
# ---------------------------------------------------------------------------

# Choose a provider (default: in-memory).
file_storage_provider = InMemoryFileStorageProvider()


DEMO_DIR = os.path.dirname(os.path.abspath(__file__))

# The demo's SQLite database (the data explorer source ``demo-sqlite``): sample customers and orders for the reports plugin
DEMO_SQLITE = os.environ.get("QD_DEMO_SQLITE") or "demo.db"


def create_demo_server():  # noqa: ANN201
    """The demo server (``QdServerResult``), without running it."""

    # -----------------------------------------------------------------------
    # Config stores: settings changed from the Console's Config page,
    # `config set` or MCP `config_set` are kept and applied again at the next
    # start.  Each provider may keep its settings in a store of its own:
    #
    #   - the default store, for every provider without one: a JSON file
    #     (QD_DEMO_CONFIG).  To keep them in a section of the app's own
    #     settings file instead: JsonFileConfigStore("config/app.json", section="qd")
    #   - `jobs` (history retention): the demo's SQLite database when it has one
    #     (QD_DEMO_DB, a file path), table QdConfig, set by id with
    #     `stores` (the host's choice wins over the plugin's); else the default store
    #   - `demo` (the app's own settings below): Redis when QD_DEMO_REDIS_URL
    #     is set (redis://localhost:6379/0), through the provider's own `store`;
    #     else the default store
    #
    # `config list` and GET /api/v1/qd/config show the store of every provider.
    # -----------------------------------------------------------------------
    import tempfile

    # Sample data for the reports plugin (customers and orders in the demo SQLite database)
    seed_demo_sales_data(DEMO_SQLITE)

    config_store = JsonFileConfigStore(
        os.environ.get("QD_DEMO_CONFIG") or os.path.join(tempfile.gettempdir(), "qd-demo-config.json"),
    )
    config_stores: dict = {}
    demo_db_path = os.environ.get("QD_DEMO_DB")
    if demo_db_path:
        import sqlite3

        from qodalis_server_databases import QdDatabaseConfigStore, sqlite_connection

        # The table is created by the store itself at startup (config.ready())
        config_stores["jobs"] = QdDatabaseConfigStore(
            sqlite_connection(sqlite3.connect(demo_db_path, check_same_thread=False)),
            database=os.path.basename(demo_db_path),
        )
    redis_config_store = None
    if os.environ.get("QD_DEMO_REDIS_URL"):
        from qodalis_server_config_redis import QdRedisConfigStore

        redis_config_store = QdRedisConfigStore(url=os.environ["QD_DEMO_REDIS_URL"])
    # A host app's own settings: what the demo's greeting says, and a secret it never shows
    greeting: dict = {"text": "Hello from the Qodalis CLI demo", "api_key": None}
    demo_config = QdStoredConfigProvider(
        id="demo",
        title="Demo app",
        description="The demo host application's own settings",
        # Its own store: Redis with QD_DEMO_REDIS_URL, else (None) the default store
        store=redis_config_store,
        sections=[QdConfigSectionDefinition(id="greeting", title="Greeting", settings=[
            QdConfigSettingDefinition(
                key="text", label="Greeting", type="string", default=greeting["text"],
                validation=QdConfigValidation(required=True, max=120),
                apply=lambda v: greeting.__setitem__("text", str(v)),
            ),
            QdConfigSettingDefinition(
                key="apiKey", label="Partner API key", description="Never shown, only whether it is set",
                type="secret", apply=lambda v: greeting.__setitem__("api_key", v),
            ),
        ])],
    )

    def configure(builder):  # noqa: ANN001
        # Host permission of the public API (a host token is created with it).
        builder.add_permissions([
            QdPermission(name="demo:read", description="Read the demo's public API", group="Demo"),
        ])
        builder.add_config_provider(demo_config)
        # The data explorer provider plugins through their entry points: each brings its source type and tests the connections of its types, so the Console
        # can add a source (and test a connection) of any of them. The sources the demo registers in code below stay.
        for entry in (data_explorer_sql_plugin, data_explorer_postgres_plugin, data_explorer_mysql_plugin, data_explorer_mssql_plugin,
                      data_explorer_mongo_plugin, data_explorer_redis_plugin, data_explorer_elasticsearch_plugin):
            builder.add_plugin(entry)
        builder \
            .add_module(DemoModule()) \
            .add_processor(CliHttpCommandProcessor()) \
            .add_plugin(weather_plugin) \
            .add_plugin(data_explorer_plugin) \
            .add_module(AwsModule()) \
            .add_data_explorer_provider(
                SqlDataExplorerProvider(DEMO_SQLITE),
                DataExplorerProviderOptions(
                    name="demo-sqlite",
                    # the visual query builder of the reports plugin needs the dialect
                    dialect="sqlite",
                    description="Demo SQLite database (customers and orders)",
                ),
            ) \
            .set_file_storage_provider(file_storage_provider) \
            .add_filesystem(FileSystemOptions(allowed_paths=["/tmp", "/app", "/home"]))

        # Docker: opt-in, only when an endpoint is given (QD_DOCKER_ENDPOINT=unix:///var/run/docker.sock)
        if os.environ.get("QD_DOCKER_ENDPOINT"):
            from qodalis_server_docker import plugin as docker_plugin

            builder.add_plugin(docker_plugin, {
                "endpoint": os.environ["QD_DOCKER_ENDPOINT"],
                "allowUnprotected": os.environ.get("QD_DOCKER_ALLOW_UNPROTECTED") == "true",
                "composeRoots": [r for r in os.environ.get("QD_DOCKER_COMPOSE_ROOTS", "").split(",") if r],
            })

        # -----------------------------------------------------------
        # Data Explorer — MongoDB Provider
        # -----------------------------------------------------------
        # QD_DEMO_DATA_WRITABLE=true lets the external demo sources below change data (writes and their confirmation step).
        demo_writable = os.environ.get("QD_DEMO_DATA_WRITABLE") == "true"
        mongo_conn = os.environ.get("MONGO_CONNECTION_STRING")
        if mongo_conn:
            from qodalis_server_data_explorer_mongo import MongoDataExplorerProvider
            builder.add_data_explorer_provider(
                MongoDataExplorerProvider(mongo_conn, "demo"),
                DataExplorerProviderOptions(
                    name="demo-mongo",
                    read_only=not demo_writable,
                    description="Demo MongoDB database",
                    language=DataExplorerLanguage.JSON,
                    default_output_format=DataExplorerOutputFormat.JSON,
                    templates=[
                        DataExplorerTemplate("show_collections", "show collections", "List all collections"),
                        DataExplorerTemplate("find_all", "db.users.find({})", "Find all documents in users collection"),
                    ],
                ),
            )

        # -----------------------------------------------------------
        # Data Explorer — PostgreSQL Provider
        # -----------------------------------------------------------
        pg_conn = os.environ.get("POSTGRES_CONNECTION_STRING")
        if pg_conn:
            builder.add_data_explorer_provider(
                PostgresDataExplorerProvider(pg_conn),
                DataExplorerProviderOptions(
                    name="demo-postgres",
                    read_only=not demo_writable,
                    dialect="postgres",
                    description="Demo PostgreSQL database",
                    language=DataExplorerLanguage.SQL,
                    default_output_format=DataExplorerOutputFormat.TABLE,
                ),
            )

            # The same database with masked columns, to show a restricted source.  QD_DEMO_MASKING picks the mode
            # (strict, results, off).
            demo_masking = os.environ.get("QD_DEMO_MASKING")
            if demo_masking in ("strict", "results", "off"):
                builder.add_data_explorer_provider(
                    PostgresDataExplorerProvider(pg_conn),
                    DataExplorerProviderOptions(
                        name="demo-postgres-masked",
                        read_only=True,
                        dialect="postgres",
                        description="Demo PostgreSQL database with masked columns",
                        language=DataExplorerLanguage.SQL,
                        default_output_format=DataExplorerOutputFormat.TABLE,
                        mask_columns=["email", "*phone*"],
                        masking=demo_masking,
                    ),
                )

        # -----------------------------------------------------------
        # Data Explorer — MySQL Provider
        # -----------------------------------------------------------
        mysql_conn = os.environ.get("MYSQL_CONNECTION_STRING")
        if mysql_conn:
            builder.add_data_explorer_provider(
                MysqlDataExplorerProvider(mysql_conn),
                DataExplorerProviderOptions(
                    name="demo-mysql",
                    read_only=not demo_writable,
                    dialect="mysql",
                    description="Demo MySQL database",
                    language=DataExplorerLanguage.SQL,
                    default_output_format=DataExplorerOutputFormat.TABLE,
                ),
            )

        # -----------------------------------------------------------
        # Data Explorer — MS SQL Provider
        # -----------------------------------------------------------
        mssql_conn = os.environ.get("MSSQL_CONNECTION_STRING")
        if mssql_conn:
            builder.add_data_explorer_provider(
                MssqlDataExplorerProvider(mssql_conn),
                DataExplorerProviderOptions(
                    name="demo-mssql",
                    read_only=not demo_writable,
                    dialect="mssql",
                    description="Demo MS SQL Server database",
                    language=DataExplorerLanguage.SQL,
                    default_output_format=DataExplorerOutputFormat.TABLE,
                ),
            )

        # -----------------------------------------------------------
        # Data Explorer — Redis Provider
        # -----------------------------------------------------------
        redis_conn = os.environ.get("REDIS_CONNECTION_STRING")
        if redis_conn:
            builder.add_data_explorer_provider(
                RedisDataExplorerProvider(redis_conn),
                DataExplorerProviderOptions(
                    name="demo-redis",
                    read_only=not demo_writable,
                    description="Demo Redis instance",
                    language=DataExplorerLanguage.REDIS,
                    default_output_format=DataExplorerOutputFormat.TABLE,
                ),
            )

        # -----------------------------------------------------------
        # Data Explorer — Elasticsearch Provider
        # -----------------------------------------------------------
        es_node = os.environ.get("ELASTICSEARCH_NODE")
        if es_node:
            builder.add_data_explorer_provider(
                ElasticsearchDataExplorerProvider(es_node),
                DataExplorerProviderOptions(
                    name="demo-elasticsearch",
                    read_only=not demo_writable,
                    description="Demo Elasticsearch cluster",
                    language=DataExplorerLanguage.ELASTICSEARCH,
                    default_output_format=DataExplorerOutputFormat.JSON,
                ),
            )

    # Local dev origins (docs/demos on 4200, 4300-4303).  Used for CORS and
    # the WebSocket Origin check.  The server's own origin (the bundled admin
    # Console) needs no entry: same-origin requests are always allowed.
    dev_ports = [4200, 4300, 4301, 4302, 4303]
    allowed_origins = [
        f"http://{h}:{p}" for p in dev_ports for h in ("localhost", "127.0.0.1")
    ]

    result = create_qd_server(
        QdServerOptions(
            configure=configure,
            allowed_origins=allowed_origins,
            config=QdServerConfigOptions(store=config_store, stores=config_stores),
            # Restart from the Console or `admin restart --yes`: the demo runs bare (python demo/main.py, nohup),
            # with no supervisor, so it runs itself again ("self": the same command, environment, working directory
            # and output).  Under Docker, systemd or PM2 leave the mode out ("auto" exits with 75 for the supervisor
            # to start it again).
            restart=QdServerRestartOptions(mode="self"),
            # Opt-in remote shell.  The users plugin is mounted below, so the
            # shell runs in "users" mode: a WebSocket ticket of a session with
            # the shell:execute permission (root has '*').  Without the users
            # plugin, set shell=QdShellOptions(token=os.environ["QD_SHELL_TOKEN"])
            # instead; with neither, the shell would stay locked (4401).  The demo
            # reads QD_SHELL_TOKEN itself: when set, the token must be presented
            # besides the session ticket (the token of the users mode is a second check).
            enable_shell=True,
            shell=QdShellOptions(token=shell_token_from_env(), idle_timeout=15 * 60, max_sessions_per_user=3),
            # MCP endpoint (POST /api/qd/mcp): commands, files, data explorer
            # and jobs as MCP tools.  The users plugin authenticates it — use an
            # API token (`token create mcp` in the CLI, or POST /api/v1/qd/tokens):
            #   claude mcp add --transport http qd http://localhost:8048/api/qd/mcp \
            #     --header "Authorization: Bearer <token>"
            mcp=QdMcpOptions(
                instructions="Qodalis CLI demo server: run CLI commands, browse files, "
                             "query data sources and manage background jobs.",
            ),
        )
    )

    # Users plugin: protects every route and socket of this server (login,
    # version discovery and health stay public).  Seeded and started in the
    # app lifespan below.  The demo signs in as root / root (a well-known password, for the demo only).
    # It mounts the audit plugin too (the audit log, /api/v1/qd/audit).
    users_plugin = QdUsersBuilder().set_user_store(InMemoryUserStore(demo_user_id)).set_default_admin_password("root").build()
    result.mount_plugin(users_plugin)

    # Identity: "Continue with GitHub" when QD_GITHUB_CLIENT_ID and QD_GITHUB_CLIENT_SECRET are set (a GitHub OAuth app whose
    # callback is <server>/api/v1/qd/identity/github/callback).  QD_PUBLIC_URL is the address GitHub redirects to (default: the
    # request's own); QD_IDENTITY_SIGN_UP=true creates an account for a person who has none.
    if os.environ.get("QD_GITHUB_CLIENT_ID") and os.environ.get("QD_GITHUB_CLIENT_SECRET"):
        from qodalis_server_identity import QdIdentityBuilder
        from qodalis_server_identity_github import github_identity_provider

        identity_builder = QdIdentityBuilder().add_provider(
            github_identity_provider(os.environ["QD_GITHUB_CLIENT_ID"], os.environ["QD_GITHUB_CLIENT_SECRET"]))
        if os.environ.get("QD_PUBLIC_URL"):
            identity_builder.set_public_url(os.environ["QD_PUBLIC_URL"])
        if os.environ.get("QD_IDENTITY_SIGN_UP") == "true":
            identity_builder.allow_sign_up()
        result.mount_plugin(identity_builder.build(users_plugin))

    # Build the jobs plugin
    jobs_plugin = (
        _from_env(QdJobsBuilder(), "set_console_dir", "QD_DEMO_JOBS_CONSOLE")
        .add_job(SampleHealthCheckJob(), QdJobOptions(
            name="health-check",
            description="Periodic health check",
            group="monitoring",
            tags=["health", "demo"],
            interval="30s",
        ))
        # demo/jobs/*.job.yaml are read-only file jobs that follow their files (prune-flow-runs, ping-site, daily-hello, greet, pack-order)
        .add_job_directory(os.path.join(DEMO_DIR, "jobs"), base_dir=DEMO_DIR, id="demo-jobs", title="demo/jobs")
        .set_http_allowed_hosts(lambda: DEMO_HTTP_HOSTS)
        .set_notifications(lambda: result.builder.notifications)
        .build()  # job:* events go to the server's event bus once mounted
    )

    result.mount_plugin(jobs_plugin)

    # Content plugin: articles and news links, a feed source (off until enabled in the Console), moderated comments
    # and the public API (/api/qd/content/public: anonymous, with RSS/Atom feeds and a sitemap).  In memory here: with
    # a database use `.use_database(databases_plugin, "main")`.  Mounted after the jobs plugin: the import and the
    # scheduled publishing are jobs.
    from qodalis_server_content import QdContentBuilder

    content_plugin = (
        QdContentBuilder()
        .public_base_url(os.environ.get("QD_DEMO_BLOG_URL", "http://localhost:8048/blog"))
        .add_source(id="demo-news", name="Hacker News front page", feed_url="https://hnrss.org/frontpage", enabled=False,
                    require_approval=True, interval_minutes=60, terms={"topics": ["tech"]})
        .build()
    )
    result.mount_plugin(content_plugin)

    # Site plugin: a site builder (the Console's Site page, `site` commands, MCP tools); published sites are served by the server
    # itself.  One site, Harbor, is seeded and published at / (the Node demo's, see demo_site.py): a blog (the content plugin's articles, at
    # /blog/<slug>), a Customers page (a data set on the demo-sqlite source), forms (Contact, Newsletter, Guestbook, Quote), the callback and
    # notify buttons, the theme harbor and the flows they start (demo_site_flows.py).  Its version 1 is a build of the real site engine, committed in
    # demo_site_build.json (Python does not render; run make_demo_site_build.py again when the pages change).  The sites live in the demo
    # SQLite database (tables QdSite*, migration source qd-site), so they survive a restart.
    import sqlite3

    from qodalis_server_databases import sqlite_connection
    from qodalis_server_site import QdSiteBuilder
    from demo_site import seed_demo_articles, seed_demo_site
    from qodalis_server_flows import SYSTEM_CALLER as FLOWS_SYSTEM_CALLER

    site_plugin = (
        _from_env(_from_env(QdSiteBuilder(), "set_console_dir", "QD_DEMO_SITE_CONSOLE"), "media_dir", "QD_DEMO_SITE_MEDIA")
        .use_connection(sqlite_connection(sqlite3.connect(DEMO_SQLITE, check_same_thread=False)))
        .use_services(result.builder.plugin_services)  # the content plugin's articles and the data explorer, for the dynamic data
        .use_jobs(jobs_plugin.scheduler)
        .set_audit(users_plugin.audit_store)
        .set_notifications(lambda: result.builder.notifications)
        .build()
    )
    result.mount_plugin(site_plugin)

    # Messaging plugin: email, push and chat through providers (smtp, resend, fcm, telegram are separate packages, found by
    # themselves); here the development provider keeps every message in the capture inbox (Console: Messaging).  In memory:
    # with a database use `.use_database(databases_plugin, "main")`.
    from qodalis_server_messaging import QdMessagingBuilder

    messaging_plugin = QdMessagingBuilder().dev_provider("capture").secret(os.environ.get("QD_DEMO_MESSAGING_SECRET", "demo-secret")).build()
    result.mount_plugin(messaging_plugin)

    # Reports plugin: two code reports on the demo SQLite data (customers and orders; stats with previous-period compare, weekly
    # bars, a donut, a table, a text block) and one on a custom data provider (`rest`, below), plus the ones admins build in the
    # Console (visual or SQL; kept in memory here: with a database use `.use_database(databases_plugin, "main")`).  Exports: CSV,
    # JSON, HTML, SVG, XLSX, PDF and PNG (PDF and PNG need Chromium: `playwright install chromium`, or QD_DEMO_CHROMIUM=<path>).
    # Schedules are jobs of the jobs plugin; the delivery goes through the capture messaging provider.  The Console's Reports
    # page (/qd/modules/reports), `reports` commands and MCP tools.  Mounted after the jobs and messaging plugins it uses.
    from qodalis_server_reports import QdReportsBuilder
    from qodalis_server_reports_pdf import BrowserPool, PdfSettings, create_pdf_exporter, create_png_exporter
    from qodalis_server_reports_xlsx import xlsx_exporter
    from qodalis_server_abstractions import DATA_EXPLORER_SERVICE

    port = int(os.environ.get("PORT", "8048"))
    pdf_settings = PdfSettings(chromium_path=os.environ.get("QD_DEMO_CHROMIUM", ""), page_size="A4", landscape=False, max_concurrent=2)
    pdf_pool = BrowserPool(lambda: pdf_settings)
    reports_builder = (
        QdReportsBuilder()
        .use_jobs(jobs_plugin.scheduler)
        .use_data_explorer(lambda: result.builder.plugin_services.get(DATA_EXPLORER_SERVICE))
        .use_messaging(messaging_plugin.service)
        .public_base_url(f"http://localhost:{port}")
        .add_exporter(xlsx_exporter)
        .add_exporter(create_pdf_exporter(pdf_pool, lambda: pdf_settings))
        .add_exporter(create_png_exporter(pdf_pool))
        # A custom data provider (see demo_reports.py): a dataset names it as {"provider": "rest", "source": "signups"}
        .add_data_provider(RestJsonProvider(rest_sources(f"http://127.0.0.1:{port}")))
        .set_audit(users_plugin.audit_store)
    )
    for report in DEMO_REPORTS:
        reports_builder = reports_builder.add_report(report)
    # Report definitions from files (demo/reports/*.json): a definition source, watched; code reports (read-only in the Console)
    reports_builder = reports_builder.add_definition_files(["reports/*.json"], base_dir=os.path.dirname(os.path.abspath(__file__)))
    reports_plugin = reports_builder.build()
    result.mount_plugin(reports_plugin)
    result.restart.on_shutdown("reports-pdf", pdf_pool.close)

    # Flows plugin: automations of triggers, commands, HTTP calls, events and notifications, kept in memory here (`use_database(...)` keeps
    # them in a database of the databases plugin).  The jobs plugin runs the schedule triggers and the daily prune of old runs; the
    # `flows` commands, MCP tools and the Console's Flows page come with it.  Mounted after the jobs plugin it uses.
    from qodalis_server_flows import QdFlowsBuilder
    from qodalis_server_abstractions import COMMANDS_EXECUTOR_SERVICE

    plugin_services = result.builder.plugin_services
    flows_plugin = (
        _from_env(QdFlowsBuilder(), "set_console_dir", "QD_DEMO_FLOWS_CONSOLE")
        .use_memory()
        .add_step(ROLL_DICE_STEP)
        .add_flow(HELLO_FROM_CODE_FLOW)
        .add_action(GREET_ACTION)
        .add_action(CREATE_ACCOUNT_ACTION)
        # demo/flows/*.flow.yaml are read-only flows that follow their files; tasks wait for days without using up maxRunSeconds
        .add_flow_directory(os.path.join(DEMO_DIR, "flows"), base_dir=DEMO_DIR, id="demo-flows", title="demo/flows")
        .set_settings(lambda: {"httpAllowedHosts": DEMO_HTTP_HOSTS})
        .set_scheduler(jobs_plugin.scheduler)
        .set_executor(lambda: plugin_services.get(COMMANDS_EXECUTOR_SERVICE))
        .set_event_catalog(lambda: plugin_services.get("events.catalog"))
        .set_notifications(lambda: result.builder.notifications)
        .build()
    )
    result.mount_plugin(flows_plugin)

    # Tasks: projects with a board, tasks, comments and My work (/api/v1/qd/tasks), kept in the demo SQLite database (tables QdTasks*).
    # A project DEMO with a few tasks is made at the start when the database holds no project yet (anyone with tasks:use sees it).
    import sqlite3

    from qodalis_server_databases import sqlite_connection
    from qodalis_server_tasks import SYSTEM_CALLER, QdTasksBuilder

    tasks_plugin = (
        _from_env(QdTasksBuilder(), "set_console_dir", "QD_DEMO_TASKS_CONSOLE")
        .use_connection(sqlite_connection(sqlite3.connect(DEMO_SQLITE, check_same_thread=False)))
        .set_audit(users_plugin.audit_store)
        .set_scheduler(jobs_plugin.scheduler)
        .build()
    )
    result.mount_plugin(tasks_plugin)

    # The JSON list the `rest` provider reads: sign-ups per day in `data.items`, filtered by `from` and `to`
    demo_api = APIRouter()

    @demo_api.get("/qd/demo-api/signups", include_in_schema=False)
    async def demo_signups_list(from_: str | None = Query(None, alias="from"), to: str | None = None) -> dict:
        items = [x for x in demo_signups() if (not from_ or x["day"] >= from_[:10]) and (not to or x["day"] < to[:10])]
        return {"data": {"items": items}}

    result.app.include_router(demo_api)

    # Build the admin plugin — the Console logs in through the users plugin
    # (requires the admin:access permission; root has '*').
    admin_builder = _from_env(QdAdminBuilder(), "set_console_path", "QD_DEMO_CONSOLE_DIST")
    # QD_DEMO_THEME_STORE=1: a stand-in Plugin store with a few site themes (QD_DEMO_THEME_STORE_PORT, default 18147, 127.0.0.1 only), so the Themes page's Store tab has
    # something to show.  It is plain http, so nothing from it is trusted by the rule: a theme with scripts installs sandboxed (the administrator's trust switch can be tried).
    if os.environ.get("QD_DEMO_THEME_STORE") == "1":
        from demo_theme_store import start_demo_theme_store

        store_port = int(os.environ.get("QD_DEMO_THEME_STORE_PORT") or 18147)
        try:
            theme_store = start_demo_theme_store(store_port, os.path.join(DEMO_DIR, "..", "plugins", "site", "qodalis_server_site", "bundled_themes"))
            logger.info("Demo theme store on %s", theme_store.url)
            # a name, not an IP literal: a download from an IP-literal host is refused
            admin_builder.set_marketplace({"url": f"http://localhost:{store_port}"})
        except OSError as err:
            logger.error("Demo theme store did not start: %s", err)
    admin_plugin = (
        admin_builder
        .set_users_plugin(users_plugin)
        .build(AdminBuildDeps(
            registry=result.registry,
            event_socket_manager=result.event_socket_manager,
            builder=result.builder,
            # log:entry events go to the server's event bus (audience logs:read) once mounted
            enabled_features=["jobs"],
        ))
    )

    result.mount_plugin(admin_plugin)

    # Register the module registry as a processor filter so that toggling
    # a plugin off in the Qodalis Console actually blocks command execution.
    if admin_plugin.module_registry and result.executor:
        result.executor.add_filter(admin_plugin.module_registry)

    # Wire the jobs scheduler and users plugin lifecycles into the app lifespan
    original_lifespan = result.app.router.lifespan_context

    @asynccontextmanager
    async def lifespan_with_plugins(app: object) -> AsyncIterator[None]:
        await jobs_plugin.scheduler.start()
        await users_plugin.startup()
        await seed_demo_people(users_plugin)
        await seed_demo_tasks(tasks_plugin, SYSTEM_CALLER)
        await seed_demo_flow(flows_plugin, tasks_plugin, users_plugin)
        await content_plugin.start()
        await seed_demo_articles(content_plugin)  # three published articles, so the site's Blog list (and its row button) show something at once
        await site_plugin.start()
        await messaging_plugin.start()
        await result.server_plugins.ready()  # the weather plugin registers its block pack with the site plugin: the About page uses it, so it must be there before the seed
        # The site, its forms, actions and flows (the flows send email through the capture provider and make tasks in DEMO), after the plugins they use
        await seed_demo_site(site_plugin.service, flows_plugin, tasks_plugin, FLOWS_SYSTEM_CALLER)
        await reports_plugin.start()
        try:
            async with original_lifespan(app) as state:  # type: ignore[arg-type]
                yield state
        finally:
            reports_plugin.dispose()
            await pdf_pool.close()
            await messaging_plugin.dispose()
            await users_plugin.shutdown()
            await jobs_plugin.scheduler.stop()
            if redis_config_store is not None:
                await redis_config_store.close()

    result.app.router.lifespan_context = lifespan_with_plugins

    # A restart's graceful shutdown stops the jobs and disposes the mounted plugins itself, then runs the server
    # again before the lifespan above unwinds: the users plugin and the Redis config store are closed as its steps
    result.restart.on_shutdown("users plugin", users_plugin.shutdown)
    if redis_config_store is not None:
        result.restart.on_shutdown("redis config store", redis_config_store.close)

    # -----------------------------------------------------------------------
    # Public API, guides and the portal
    # -----------------------------------------------------------------------
    # A public route guarded by host API tokens (create one for a user with
    # users_plugin.api_tokens.create(..., ApiTokenCreateOptions(audience="host",
    # permissions=["demo:read"]))), 1000 requests a day and 60 a minute per
    # account; its OpenAPI document at /qd/api/openapi.json, Swagger UI at
    # /qd/api/swagger, guides at /qd/docs/pages and the portal at
    # /qd/portal.
    public = APIRouter()
    public_api = (
        QdPublicApiBuilder()
        .set_users(users_plugin)
        .set_openapi(public)
        .set_title("Demo API")
        .set_quota(lambda caller: PublicApiQuota(requests_per_day=1000, requests_per_minute=60))
        .build()
    )

    @public.get("/v1/demo/time", tags=["Demo"])
    async def demo_time(caller: QdCaller = Depends(public_api.guard("demo:read"))) -> dict:
        from datetime import datetime, timezone

        return {"utc": datetime.now(timezone.utc).isoformat(), "account": caller.user_name}

    result.app.include_router(public)
    result.mount_plugin(public_api)

    docs_plugin = (
        QdDocsBuilder()
        .set_name("Qodalis CLI demo")
        .add_folder(os.path.join(DEMO_DIR, "docs"))
        .build()
    )
    result.mount_plugin(docs_plugin)
    portal_plugin = (
        QdPortalBuilder()
        .set_name("Qodalis CLI demo")
        .add_section(docs_plugin)
        .add_section(public_api)
        .build()
    )
    result.mount_plugin(portal_plugin)
    result.demo_admin_plugin = admin_plugin  # type: ignore[attr-defined]
    result.demo_portal_plugin = portal_plugin  # type: ignore[attr-defined]
    register_demo_events(result.event_catalog, result.event_bus)
    return result


def main() -> None:
    port = int(os.environ.get("PORT", "8048"))
    host = os.environ.get("HOST", "0.0.0.0")
    result = create_demo_server()
    admin_plugin = result.demo_admin_plugin  # type: ignore[attr-defined]

    logger.info("Qodalis CLI Demo Server (Python) running on http://%s:%d", host, port)
    logger.info("  API: http://%s:%d/api/qd", host, port)
    logger.info("  Users API: http://%s:%d/api/v1/qd/users", host, port)
    logger.info("  Audit API: http://%s:%d/api/v1/qd/audit", host, port)
    logger.info("  Admin API: http://%s:%d/api/v1/qd/admin", host, port)
    if admin_plugin.console_app:
        logger.info("  Console: http://%s:%d/qd/admin/", host, port)
    logger.info("  Site (Harbor): http://%s:%d/", host, port)
    logger.info("  MCP: http://%s:%d/api/qd/mcp", host, port)
    logger.info("  Public API: http://%s:%d/qd/api/swagger", host, port)
    if result.demo_portal_plugin.site_dir:  # type: ignore[attr-defined]
        logger.info("  Portal: http://%s:%d/qd/portal", host, port)
    logger.info("  WebSocket: ws://%s:%d/ws/qd/events", host, port)
    logger.info("  File storage: %s", type(file_storage_provider).__name__)

    # uvicorn logs paths with query strings (tickets, tokens, shell commands).
    install_log_redaction()
    uvicorn.run(result.app, host=host, port=port)


if __name__ == "__main__":
    main()
