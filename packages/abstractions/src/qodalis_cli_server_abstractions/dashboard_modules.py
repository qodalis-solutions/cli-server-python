"""Deprecated module: use :mod:`qodalis_cli_server_abstractions.console_modules` (the admin UI became the Qodalis
Console). Every name, old and new, is re-exported from there."""

from .console_modules import *  # noqa: F401,F403
from .console_modules import __all__  # noqa: F401
from .console_modules import _MODULE_BANNER, _content_hash  # noqa: F401 (used by code written against the old module)
