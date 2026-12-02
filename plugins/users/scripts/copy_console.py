#!/usr/bin/env python3
"""Copy the Console's pages of this plugin into the package: API tokens (@qodalis/console-module-tokens, into
``console``) and Users + Account (@qodalis/console-module-users, into ``console_users``); formerly
@qodalis/cli-dashboard-module-tokens and -users."""
import os
import shutil
import sys

here = os.path.dirname(os.path.abspath(__file__))
package = os.path.join(here, '..', 'qodalis_cli_users')

MODULES = [
    ('tokens', 'API tokens page', 'console'),
    ('users', 'Users page', 'console_users'),
]


def copy(src: str, dest: str, title: str, origin: str) -> None:
    if os.path.exists(dest):
        shutil.rmtree(dest)
    shutil.copytree(src, dest)
    print(f'{title} copied from {origin}: {os.path.abspath(src)}')


def find(name: str):
    # Source 1: sibling repo (development): qodalis-console, else its old name cli-server-dashboard
    for repo in ('qodalis-console', 'cli-server-dashboard'):
        dev_src = os.path.join(here, '..', '..', '..', '..', repo, 'modules', name, 'dist')
        if os.path.isfile(os.path.join(dev_src, 'extension.js')):
            return dev_src, f'the {repo} repo'
    # Source 2: npm package, the new name first (search upward for node_modules)
    for npm_package in (f'console-module-{name}', f'cli-dashboard-module-{name}'):
        current = here
        while current != os.path.dirname(current):
            candidate = os.path.join(current, 'node_modules', '@qodalis', npm_package, 'dist')
            if os.path.isfile(os.path.join(candidate, 'extension.js')):
                return candidate, f'@qodalis/{npm_package}'
            current = os.path.dirname(current)
    return None, None


for name, title, folder in MODULES:
    src, origin = find(name)
    if src:
        copy(src, os.path.join(package, folder), title, origin)
    else:
        print(f'Warning: the {title} was not found; the Console will not show it', file=sys.stderr)
