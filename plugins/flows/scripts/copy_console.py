#!/usr/bin/env python3
"""Copy the Console's Flows page (@qodalis/console-module-flows) into the package (``console/``).

Sources, first found wins: the folder named by ``FLOWS_CONSOLE_DIST`` (a folder with extension.js: the ``modules/flows/dist`` of a
Console checkout or worktree), a sibling ``qodalis-console`` checkout, the npm package."""
import os
import shutil
import sys

here = os.path.dirname(os.path.abspath(__file__))
dest = os.path.join(here, '..', 'qodalis_server_flows', 'console')


def copy(src: str, origin: str) -> None:
    if os.path.exists(dest):
        shutil.rmtree(dest)
    shutil.copytree(src, dest)
    print(f'Flows page copied from {origin}: {os.path.abspath(src)}')
    sys.exit(0)


# Source 0: a build named by FLOWS_CONSOLE_DIST
named = os.environ.get('FLOWS_CONSOLE_DIST')
if named and os.path.isfile(os.path.join(os.path.abspath(named), 'extension.js')):
    copy(os.path.abspath(named), 'FLOWS_CONSOLE_DIST')

# Source 1: sibling repo (development): qodalis-console
dev_src = os.path.join(here, '..', '..', '..', '..', 'qodalis-console', 'modules', 'flows', 'dist')
if os.path.isfile(os.path.join(dev_src, 'extension.js')):
    copy(dev_src, 'the qodalis-console repo')

# Source 2: npm package (search upward for node_modules)
current = here
while current != os.path.dirname(current):
    candidate = os.path.join(current, 'node_modules', '@qodalis', 'console-module-flows', 'dist')
    if os.path.isfile(os.path.join(candidate, 'extension.js')):
        copy(candidate, '@qodalis/console-module-flows')
    current = os.path.dirname(current)

print('Warning: the flows page was not found; the Console will not show it', file=sys.stderr)
