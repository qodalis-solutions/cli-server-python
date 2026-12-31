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

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return self._processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        out.text("Everything the Console does to a site; a site is named by its id, name or address. `site <group>` lists a group, `help site <group>` shows its commands.")
        out.table([[p.command, p.description] for p in self._processors], [col.code("Group"), col.text("What it does")])
        return 0
