"""Terminal commands: ``site`` (the Node plugin's ``commands/index.ts``): everything the Console does to a site, one group per area.  A site is named by
its id, name or address; ``site <group>`` lists a group and ``help site <group>`` shows its commands.  Each command declares the permission it needs and the
service checks the finer ones with the caller of the shell user.  Lists take ``--page``/``--size`` (or ``--skip``/``--take``) and ``--json``; a command that
changes or removes something asks for ``--yes``.  A server that does not render (always the case in Python) refuses the build steps."""

from __future__ import annotations

from qodalis_server_abstractions import CliCommandProcessor, CliOutput, CliProcessCommand, ICliCommandProcessor, col

from ..service import SiteService
from .actions import actions_group, automations_group
from .blocks import blocks_group
from .data import data_group
from .forms import forms_group
from .helpers import terminal_caller
from .media import media_group
from .menus import menus_group
from .pages import pages_group
from .parts import parts_group
from .scripts import scripts_group
from .publish import export_command, flows_group, publish_command, redirects_group, versions_group
from .sites import info_commands, sites_group
from .texts import texts_group
from .theme import theme_group
from .themes import themes_group

__all__ = ["CliSiteCommandProcessor", "terminal_caller"]


#: Marks of the commands (the Node plugin's ``mark:`` lines), by tool name (``site`` and the command path joined with ``_``): ``readOnly`` commands only read;
#: ``destructive`` ones delete, cannot be undone, make something public or run code in visitors' browsers.  Every other command changes something.  A group is
#: left unmarked (a child cannot opt out of its parent's mark), except ``site flows`` whose only child reads.  The tools ``site_publish`` and ``site_script_set``
#: are MCP tools that shadow their commands: they carry the annotation ``destructiveHint`` (``mcp_tools.py``), the commands the mark.
READ_ONLY_COMMANDS = frozenset({
    "site_actions_recipes",
    "site_actions_stats",
    "site_actions_usage",
    "site_blocks_list",
    "site_data_rows",
    "site_data_sets_list",
    "site_data_sets_show",
    "site_export",
    "site_flows",
    "site_flows_list",
    "site_forms_export",
    "site_forms_list",
    "site_forms_show",
    "site_forms_submission_show",
    "site_forms_submissions",
    "site_info",
    "site_media_list",
    "site_media_show",
    "site_media_usage",
    "site_menus_items_get",
    "site_menus_list",
    "site_menus_show",
    "site_pages_doc_get",
    "site_pages_revisions",
    "site_pages_show",
    "site_parts_doc_get",
    "site_parts_show",
    "site_parts_usage",
    "site_redirects_list",
    "site_scripts_presets",
    "site_sites_check-address",
    "site_sites_show",
    "site_stats",
    "site_texts_list",
    "site_theme_presets",
    "site_theme_show",
    "site_themes_download",
    "site_themes_preview",
    "site_themes_show",
    "site_themes_store",
    "site_versions_export",
    "site_versions_list",
    "site_versions_show",
})
DESTRUCTIVE_COMMANDS = frozenset({
    "site_actions_remove",
    "site_automations_remove",
    "site_data_sets_rm",
    "site_forms_rm",
    "site_forms_submission_rm",
    "site_media_rm",
    "site_menus_rm",
    "site_pages_publish",
    "site_pages_rm",
    "site_pages_unpublish",
    "site_parts_rm",
    "site_redirects_rm",
    "site_scripts_add",
    "site_scripts_enable",
    "site_scripts_remove",
    "site_scripts_set",
    "site_sites_rm",
    "site_texts_rm",
    "site_themes_rm",
    "site_themes_trust",
    "site_versions_activate",
    "site_versions_rm",
    "site_publish",
    "site_script_set",
})


def _mark(processor: ICliCommandProcessor, name: str) -> None:
    if name in DESTRUCTIVE_COMMANDS:
        processor.destructive = True  # type: ignore[misc]
    elif name in READ_ONLY_COMMANDS:
        processor.read_only = True  # type: ignore[misc]
    for child in getattr(processor, "processors", None) or []:
        _mark(child, f"{name}_{child.command}")


class CliSiteCommandProcessor(CliCommandProcessor):
    """``site``: ``info``, ``stats``, ``sites``, ``pages``, ``parts``, ``menus``, ``media``, ``forms``, ``data``, ``scripts``, ``theme``, ``themes``, ``blocks``, ``publish``, ``versions``,
    ``redirects``, ``export``, ``flows``, ``actions`` and ``automations``."""

    command = "site"
    description = "Site builder: everything the Console does to a site (sites, pages, parts, menus, media, forms, data, theme, publishing, versions, redirects)"
    module = "site"
    icon = "🌐"
    value_required = False
    required_permissions: list[str] = []

    def __init__(self, service: SiteService) -> None:
        self._processors: list[ICliCommandProcessor] = [
            *info_commands(service), sites_group(service), pages_group(service), parts_group(service), menus_group(service), media_group(service), forms_group(service),
            data_group(service), texts_group(service), scripts_group(service), theme_group(service), themes_group(service), blocks_group(service), publish_command(service), versions_group(service), redirects_group(service), export_command(service), flows_group(service), actions_group(service), automations_group(service),
        ]
        for processor in self._processors:
            _mark(processor, f"site_{processor.command}")

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return self._processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        out.text("Everything the Console does to a site; a site is named by its id, name or address. `site <group>` lists a group, `help site <group>` shows its commands.")
        out.table([[p.command, p.description] for p in self._processors], [col.code("Group"), col.text("What it does")])
        return 0
