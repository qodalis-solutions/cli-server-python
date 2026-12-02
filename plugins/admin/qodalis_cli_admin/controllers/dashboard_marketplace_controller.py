"""Deprecated module: use :mod:`qodalis_cli_admin.controllers.console_marketplace_controller` (the admin UI became
the Qodalis Console)."""

from .console_marketplace_controller import (  # noqa: F401
    create_console_marketplace_router,
    create_dashboard_marketplace_router,
)
