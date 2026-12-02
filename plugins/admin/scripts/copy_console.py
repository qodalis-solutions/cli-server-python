#!/usr/bin/env python3
"""Copy the Qodalis Console's build into the package for embedding (``console/``)."""
import os
import shutil
import sys

here = os.path.dirname(os.path.abspath(__file__))
dest = os.path.join(here, '..', 'qodalis_cli_admin', 'console')


def copy(src: str, origin: str) -> None:
    if os.path.exists(dest):
        shutil.rmtree(dest)
    shutil.copytree(src, dest)
    print(f'Console copied from {origin}: {os.path.abspath(src)}')
    sys.exit(0)


# Source 1: sibling repo (development): qodalis-console, else its old name cli-server-dashboard
for repo in ('qodalis-console', 'cli-server-dashboard'):
    dev_src = os.path.join(here, '..', '..', '..', '..', repo, 'dist')
    if os.path.isdir(dev_src):
        copy(dev_src, f'the {repo} repo')

# Source 2: npm package, the new name first (search upward for node_modules)
for package in ('console', 'cli-server-dashboard'):
    current = here
    while current != os.path.dirname(current):
        candidate = os.path.join(current, 'node_modules', '@qodalis', package, 'dist')
        if os.path.isdir(candidate):
            copy(candidate, f'@qodalis/{package}')
        current = os.path.dirname(current)

print('Warning: the Console build was not found; the Qodalis Console will not be available', file=sys.stderr)
