"""Deprecated module: use :mod:`qodalis_server_admin.services.console_marketplace` (the admin UI became the Qodalis
Console).  Every name of that module, the new ones and the deprecated old ones, is available here."""

from . import console_marketplace as _module

globals().update({k: v for k, v in vars(_module).items() if not k.startswith("__")})
del _module
