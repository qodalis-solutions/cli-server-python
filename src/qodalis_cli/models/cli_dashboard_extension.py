"""Deprecated module: use :mod:`qodalis_cli.models.cli_console_extension` (the admin UI became the Qodalis
Console). ``CliDashboardExtension`` is ``CliConsoleExtension``."""

from .cli_console_extension import (  # noqa: F401
    CONSOLE_EXTENSION_GROUPS,
    DASHBOARD_EXTENSION_GROUPS,
    CliConsoleExtension,
    CliDashboardExtension,
)
