#!/usr/bin/env python3
"""Copy the Console's Databases page (@qodalis/console-module-databases, formerly @qodalis/cli-dashboard-module-databases) into
the package (``console/``)."""
import os
import shutil
import sys

here = os.path.dirname(os.path.abspath(__file__))
dest = os.path.join(here, '..', 'qodalis_cli_databases', 'console')


def copy(src: str, origin: str) -> None:
    if os.path.exists(dest):
        shutil.rmtree(dest)
    shutil.copytree(src, dest)
    print(f'Databases page copied from {origin}: {os.path.abspath(src)}')
    sys.exit(0)


# Source 1: sibling repo (development): qodalis-console, else its old name cli-server-dashboard
for repo in ('qodalis-console', 'cli-server-dashboard'):
    dev_src = os.path.join(here, '..', '..', '..', '..', repo, 'modules', 'databases', 'dist')
    if os.path.isfile(os.path.join(dev_src, 'extension.js')):
        copy(dev_src, f'the {repo} repo')

# Source 2: npm package, the new name first (search upward for node_modules)
for package in ('console-module-databases', 'cli-dashboard-module-databases'):
    current = here
    while current != os.path.dirname(current):
        candidate = os.path.join(current, 'node_modules', '@qodalis', package, 'dist')
        if os.path.isfile(os.path.join(candidate, 'extension.js')):
            copy(candidate, f'@qodalis/{package}')
        current = os.path.dirname(current)

print('Warning: the databases page was not found; the Console will not show it', file=sys.stderr)
