"""The tasks plugin's entry point (``qodalis_cli.plugins``, ``builder.add_plugin``): projects with a board and a list, tasks with a status,
people, comments and a history, and one inbox per person (My work).  With a ``database`` setting it keeps them in that database of the
databases plugin; without one, in memory.  The users plugin says who the accounts are (assignees, mentions, who sees a private project); the
jobs plugin runs the daily removal of deleted tasks and the reminders.  Other plugins add entries to My work through the shared service
``tasks`` (``tasks.my_work.register``)."""

from __future__ import annotations

from typing import Any

from qodalis_cli_server_abstractions import CliPluginEntryInfo
from qodalis_cli_server_abstractions.config import CliConfigConnectionDeclaration, CliConfigSettingDefinition, CliConfigValidation, add_config_hints
from qodalis_cli_server_abstractions.connections import chosen_sql_name

from .builder import CliTasksBuilder
from .model import CATEGORIES, DEFAULT_STATUSES, LIMITS
from .notifications import DEFAULT_NOTIFY_SETTINGS, NOTIFY_KINDS
from .flow_rules import DEFAULT_FLOW_TASKS_PER_HOUR, DEFAULT_FLOW_TASKS_PER_RUN
from .service import DEFAULT_TASKS_SETTINGS
from .when import is_time_zone

#: The plugin, for ``builder.add_plugin``.
plugin = CliPluginEntryInfo(
    id="tasks", package="qodalis-cli-server-plugin-tasks", title="Tasks", icon="✅",
    requires={"users": "*", "databases": "*"}, optional={"jobs": "*"}, provides=["tasks"],
)

#: After the users, databases and jobs plugins whose accounts, database and scheduler it uses (and after flows, which adds to its My work).
order = 65

#: The setting of each kind of notification (the server's notifications have no per-person preferences, so a kind is on or off for everyone).
NOTIFY_SETTING_KEYS = {"assigned": "notifyAssigned", "mentioned": "notifyMentioned", "comment": "notifyComments", "status": "notifyStatus", "due": "notifyDue", "overdue": "notifyOverdue"}
_NOTIFY_LABELS = {
    "assigned": ("Notify: assigned to you", "Tell a person when a task is assigned to them"),
    "mentioned": ("Notify: mentioned", "Tell a person when a task or comment mentions them"),
    "comment": ("Notify: comments", "Tell the assignees and watchers of a task about a new comment"),
    "status": ("Notify: status changed", "Tell the watchers of a task when its status changes"),
    "due": ("Notify: due tomorrow", "Put the tasks due tomorrow in the daily digest of their assignees (needs the jobs plugin)"),
    "overdue": ("Notify: overdue", "Put the tasks that became overdue (the last 7 days) in the daily digest of their assignees (needs the jobs plugin)"),
}


def _settings() -> list[CliConfigSettingDefinition]:
    """Its settings (code options of the same keys are their defaults)."""
    return [
        CliConfigSettingDefinition(key="database", label="Database", type="connection", requires_restart=True,
                                   description="The database that keeps projects and tasks; empty: the default SQL connection. Without a database the tasks are kept in memory (lost on a restart)",
                                   connection=CliConfigConnectionDeclaration(kind="sql", optional=True, none_label="None (in memory)", legacy={"emptyMeans": "none"})),
        CliConfigSettingDefinition(key="timeZone", label="Time zone", description="The IANA time zone (Europe/Chisinau) whose calendar days decide what is overdue, due today or this week, My work and the daily reminders (08:00 in this zone); empty: the time zone of the server",
                                   type="string", default="", requires_restart=True, validation=CliConfigValidation(max=64)),
        CliConfigSettingDefinition(key="allowProjectCreation", label="Who may create projects", description="everyone: every account with tasks:use; admins: only tasks:admin",
                                   type="enum", default="everyone", validation=CliConfigValidation(options=["everyone", "admins"])),
        CliConfigSettingDefinition(key="deletedTaskDays", label="Deleted task days", description="A deleted task is kept this many days, then removed for good by the daily cleanup",
                                   type="number", default=30, validation=CliConfigValidation(min=1, max=3650)),
        CliConfigSettingDefinition(key="defaultStatuses", label="Default statuses",
                                   description="The statuses of a new project, in order: a list of { name, category (todo, active, done), color? }; it keeps at least one todo and one done status and at most 20",
                                   type="json", default=[{"name": s["name"], "category": s["category"], "color": s["color"]} for s in DEFAULT_STATUSES]),
        CliConfigSettingDefinition(key="flowTasksPerRun", label="Tasks a flow creates per run", description="The most tasks the steps of one run of a flow create; the next one fails with limit_reached. 0: no limit",
                                   type="number", default=DEFAULT_FLOW_TASKS_PER_RUN, validation=CliConfigValidation(min=0, max=100000)),
        CliConfigSettingDefinition(key="flowTasksPerHour", label="Tasks a flow creates per hour", description="The most tasks the steps of one flow create in an hour, over all its runs; the next one fails with limit_reached. 0: no limit",
                                   type="number", default=DEFAULT_FLOW_TASKS_PER_HOUR, validation=CliConfigValidation(min=0, max=1000000)),
        *[CliConfigSettingDefinition(key=NOTIFY_SETTING_KEYS[kind], label=_NOTIFY_LABELS[kind][0], description=_NOTIFY_LABELS[kind][1], type="boolean", default=DEFAULT_NOTIFY_SETTINGS[kind])
          for kind in NOTIFY_KINDS],
    ]


_STATUS_ROW_FIELDS = [
    CliConfigSettingDefinition(key="name", label="Name", type="string", required=True, validation=CliConfigValidation(max=60), placeholder="In review"),
    CliConfigSettingDefinition(key="category", label="Category", type="enum", required=True, validation=CliConfigValidation(options=list(CATEGORIES))),
    CliConfigSettingDefinition(key="color", label="Color", type="string", validation=CliConfigValidation(max=20), placeholder="#3b82f6"),
]


def _check_default_statuses(value: Any) -> str | None:
    """The rules of a workflow: at most ``LIMITS['statusesPerProject']`` statuses, one ``todo`` and one ``done`` at least."""
    if not isinstance(value, list):
        return None
    if len(value) > LIMITS["statusesPerProject"]:
        return f"at most {LIMITS['statusesPerProject']} statuses"
    if value and not any(isinstance(r, dict) and r.get("category") == "todo" for r in value):
        return "needs at least one todo status"
    if value and not any(isinstance(r, dict) and r.get("category") == "done" for r in value):
        return "needs at least one done status"
    return None


def settings() -> list[CliConfigSettingDefinition]:
    """The settings with the hints of the form: groups, units, placeholders, visibility and choices (keys, defaults and stored values unchanged)."""
    return add_config_hints(_settings(), {
        "database": {"group": "Storage"},
        "timeZone": {
            "group": "General", "placeholder": "Europe/Chisinau", "choices": {"provider": "time-zones", "allowCustom": True},
            # A zone the server's list does not name but the runtime knows (an old alias) is accepted
            "validate": lambda value: f"{value.strip()} is not an IANA time zone" if isinstance(value, str) and value.strip() and not is_time_zone(value.strip()) else None,
        },
        "allowProjectCreation": {"group": "General"},
        "deletedTaskDays": {"group": "General", "unit": "days"},
        "defaultStatuses": {"group": "Projects", "items": {"fields": _STATUS_ROW_FIELDS}, "validate": _check_default_statuses},
        "flowTasksPerRun": {"group": "Flows", "unit": "tasks"},
        "flowTasksPerHour": {"group": "Flows", "unit": "tasks"},
        **{NOTIFY_SETTING_KEYS[kind]: {"group": "Notifications"} for kind in NOTIFY_KINDS},
    })


def legacy_settings() -> list[CliConfigSettingDefinition]:
    """The settings of a server without connections (a host that loads the plugin before the connections service exists): the database is a name."""
    return [CliConfigSettingDefinition(key="database", label="Database", description="The name of a database of the databases plugin that keeps projects and tasks; empty: in memory (lost on a restart)",
                                   type="string", default="", requires_restart=True, validation=CliConfigValidation(max=64)) if s.key == "database" else s for s in settings()]


async def create_plugin(context: Any) -> Any:
    provider = await context.settings(title="Tasks", description="Projects, tasks, a board and My work", settings=settings() if getattr(context, "connections", None) is not None else legacy_settings())

    def text(key: str) -> str:
        return str(provider.value("settings", key) or "").strip()

    def count(key: str, fallback: int) -> int:
        value = provider.value("settings", key)
        return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0 else fallback

    def read_settings() -> dict[str, Any]:
        days = provider.value("settings", "deletedTaskDays")
        raw = provider.value("settings", "defaultStatuses")
        if isinstance(raw, list):
            statuses = [s for s in raw if isinstance(s, dict) and isinstance(s.get("name"), str) and s.get("category") in CATEGORIES][:LIMITS["statusesPerProject"]]
        else:
            statuses = DEFAULT_TASKS_SETTINGS["defaultStatuses"]
        return {
            "allowProjectCreation": "admins" if text("allowProjectCreation") == "admins" else "everyone",
            "deletedTaskDays": days if isinstance(days, (int, float)) and not isinstance(days, bool) and days > 0 else 30,
            "defaultStatuses": statuses or DEFAULT_TASKS_SETTINGS["defaultStatuses"],
            "flowTasksPerRun": count("flowTasksPerRun", DEFAULT_FLOW_TASKS_PER_RUN),
            "flowTasksPerHour": count("flowTasksPerHour", DEFAULT_FLOW_TASKS_PER_HOUR),
            "notify": {kind: provider.value("settings", NOTIFY_SETTING_KEYS[kind]) is not False for kind in NOTIFY_KINDS},
        }

    builder = CliTasksBuilder()
    store = context.options.get("store")
    # The connection the setting names (empty: the default SQL one; none: no database); a server without connections reads the old name
    named = text("database")
    database = chosen_sql_name(getattr(context, "connections", None), named)
    if database and not named and not (context.options.get("databases") or context.services.has("databases")):
        context.logger.warning("tasks: the databases plugin is not loaded: tasks stay in memory")
        database = ""
    if store is not None:
        builder.use_store(store)
    elif database:
        services = context.services
        databases = context.options.get("databases") or (services.get("databases") if services.has("databases") else None)
        if databases is None:
            raise RuntimeError("the databases plugin is not loaded: add it (builder.add_plugin) before tasks, or empty the database setting")
        prefix = context.options.get("table_prefix") or context.options.get("tablePrefix")
        builder.use_database(databases, database, **({"table_prefix": str(prefix)} if prefix else {}))
    else:
        builder.use_memory()
    time_zone = text("timeZone")
    if time_zone:
        if is_time_zone(time_zone):
            builder.set_time_zone(time_zone)
        else:
            context.logger.warning("tasks: the time zone %s is not an IANA time zone: using the server's", time_zone)
    builder.set_notifications(lambda: context.notifications).set_settings(read_settings).set_audit(context.audit).set_logger(context.logger)
    scheduler = context.services.get("jobs.scheduler") if context.services.has("jobs.scheduler") else None
    if scheduler is not None:
        builder.set_scheduler(scheduler)
    if context.options.get("background") is False:
        builder.background(False)
    configure = context.options.get("configure")
    if callable(configure):
        configure(builder)
    result = builder.build()
    result.set_services(context.services)
    await result.start()
    if callable(context.provide):
        context.provide("tasks", result.service)
    else:
        context.services.set("tasks", result.service)
    return result
