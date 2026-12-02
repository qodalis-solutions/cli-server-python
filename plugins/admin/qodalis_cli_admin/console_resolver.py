"""Resolves the Qodalis Console's build directory at runtime.  The old module
:mod:`qodalis_cli_admin.dashboard_resolver` re-exports it (``resolve_dashboard_dir``)."""

import os

#: The npm packages of the Console, the new name first.
CONSOLE_PACKAGES = (("@qodalis", "console"), ("@qodalis", "cli-server-dashboard"))
#: The Console repo's folder names (development), the new name first.
CONSOLE_REPOS = ("qodalis-console", "cli-server-dashboard")


def resolve_console_dir(explicit_path: str | None = None) -> str | None:
    """Resolve the Console's build directory.

    Searches in order: explicit path, bundled directory (``console/``, by ``scripts/copy_console.py``), the npm
    package (``node_modules/@qodalis/console/dist``, else its old name
    ``node_modules/@qodalis/cli-server-dashboard/dist``), and relative development paths (``qodalis-console``, else
    its old name ``cli-server-dashboard``).

    Returns:
        The absolute path to the Console's directory, or ``None``.
    """
    if explicit_path and os.path.isdir(explicit_path):
        return os.path.abspath(explicit_path)

    bundled = os.path.join(os.path.dirname(os.path.abspath(__file__)), "console")
    if os.path.isdir(bundled):
        return bundled

    for scope, name in CONSOLE_PACKAGES:
        current = os.getcwd()
        while current != os.path.dirname(current):
            candidate = os.path.join(current, "node_modules", scope, name, "dist")
            if os.path.isdir(candidate):
                return os.path.abspath(candidate)
            current = os.path.dirname(current)

    this_dir = os.path.dirname(os.path.abspath(__file__))
    dev_paths = [
        *(os.path.join(this_dir, "..", "..", "..", "..", repo, "dist") for repo in CONSOLE_REPOS),
        *(os.path.join(os.getcwd(), "..", repo, "dist") for repo in CONSOLE_REPOS),
    ]

    for path in dev_paths:
        if os.path.isdir(path):
            return os.path.abspath(path)

    return None


#: Deprecated: use :func:`resolve_console_dir`.
resolve_dashboard_dir = resolve_console_dir
