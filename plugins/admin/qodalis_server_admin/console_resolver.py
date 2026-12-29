"""Resolves the Qodalis Console's build directory at runtime."""

import os

#: The npm package of the Console.
CONSOLE_PACKAGES = (("@qodalis", "console"),)
#: The Console repo's folder name (development).
CONSOLE_REPOS = ("qodalis-console",)


def resolve_console_dir(explicit_path: str | None = None) -> str | None:
    """Resolve the Console's build directory.

    Searches in order: explicit path, bundled directory (``console/``, by ``scripts/copy_console.py``), the npm
    package (``node_modules/@qodalis/console/dist``), and relative development paths (``qodalis-console``).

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

