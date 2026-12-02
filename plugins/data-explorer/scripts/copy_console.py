#!/usr/bin/env python3
"""Copy the Console's Data explorer page (@qodalis/console-module-data-explorer, formerly @qodalis/cli-dashboard-module-data-explorer) into
the package (``console/``)."""
import os
import shutil
import sys

here = os.path.dirname(os.path.abspath(__file__))
dest = os.path.join(here, '..', 'qodalis_cli_data_explorer', 'console')


def copy(src: str, origin: str) -> None:
    if os.path.exists(dest):
        shutil.rmtree(dest)
    shutil.copytree(src, dest)
    print(f'Data explorer page copied from {origin}: {os.path.abspath(src)}')
    sys.exit(0)


# Source 1: sibling repo (development): qodalis-console, else its old name cli-server-dashboard
for repo in ('qodalis-console', 'cli-server-dashboard'):
    dev_src = os.path.join(here, '..', '..', '..', '..', repo, 'modules', 'data-explorer', 'dist')
    if os.path.isfile(os.path.join(dev_src, 'extension.js')):
        copy(dev_src, f'the {repo} repo')

# Source 2: npm package, the new name first (search upward for node_modules)
for package in ('console-module-data-explorer', 'cli-dashboard-module-data-explorer'):
    current = here
    while current != os.path.dirname(current):
        candidate = os.path.join(current, 'node_modules', '@qodalis', package, 'dist')
        if os.path.isfile(os.path.join(candidate, 'extension.js')):
            copy(candidate, f'@qodalis/{package}')
        current = os.path.dirname(current)

print('Warning: the data explorer page was not found; the Console will not show it', file=sys.stderr)
