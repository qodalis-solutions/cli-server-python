#!/usr/bin/env python3
"""Copy the Console's Reports page (@qodalis/console-module-reports) into
the package (``console/``)."""
import os
import shutil
import sys

here = os.path.dirname(os.path.abspath(__file__))
dest = os.path.join(here, '..', 'qodalis_server_reports', 'console')


def copy(src: str, origin: str) -> None:
    if os.path.exists(dest):
        shutil.rmtree(dest)
    shutil.copytree(src, dest)
    print(f'Reports page copied from {origin}: {os.path.abspath(src)}')
    sys.exit(0)


# Source 1: sibling repo (development): qodalis-console
for repo in ('qodalis-console',):
    dev_src = os.path.join(here, '..', '..', '..', '..', repo, 'modules', 'reports', 'dist')
    if os.path.isfile(os.path.join(dev_src, 'extension.js')):
        copy(dev_src, f'the {repo} repo')

# Source 2: npm package (search upward for node_modules)
for package in ('console-module-reports',):
    current = here
    while current != os.path.dirname(current):
        candidate = os.path.join(current, 'node_modules', '@qodalis', package, 'dist')
        if os.path.isfile(os.path.join(candidate, 'extension.js')):
            copy(candidate, f'@qodalis/{package}')
        current = os.path.dirname(current)

print('Warning: the reports page was not found; the Console will not show it', file=sys.stderr)
