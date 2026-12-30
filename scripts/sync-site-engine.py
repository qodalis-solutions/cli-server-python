#!/usr/bin/env python3
"""Copy what the site plugin needs from a checkout of the site engine (qodalis-solutions/site-engine).

    python scripts/sync-site-engine.py [path-to-site-engine]     (default: ../site-engine next to this repo)

dist/catalog.json            -> plugins/site/qodalis_server_site/catalog.json   (shipped in the wheel)
package.json "version"       -> plugins/site/qodalis_server_site/engine_version.txt
vectors/validation.json,
vectors/normalize.json       -> tests/fixtures/site/
"""
import json
import os
import shutil
import sys

root = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
engine = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.join(root, '..', 'site-engine'))

package_dir = os.path.join(root, 'plugins', 'site', 'qodalis_server_site')
fixtures_dir = os.path.join(root, 'tests', 'fixtures', 'site')

copies = [
    (os.path.join(engine, 'dist', 'catalog.json'), os.path.join(package_dir, 'catalog.json')),
    (os.path.join(engine, 'vectors', 'validation.json'), os.path.join(fixtures_dir, 'validation.json')),
    (os.path.join(engine, 'vectors', 'normalize.json'), os.path.join(fixtures_dir, 'normalize.json')),
]

missing = [src for src, _ in copies if not os.path.isfile(src)]
if missing:
    sys.exit('Missing in the engine checkout (run `npm run build` there for dist/catalog.json): ' + ', '.join(missing))

with open(os.path.join(engine, 'package.json'), encoding='utf-8') as f:
    version = json.load(f)['version']

os.makedirs(fixtures_dir, exist_ok=True)
for src, dest in copies:
    shutil.copyfile(src, dest)
    print(f'{os.path.relpath(src, engine)} -> {os.path.relpath(dest, root)}')

with open(os.path.join(package_dir, 'engine_version.txt'), 'w', encoding='utf-8', newline='\n') as f:
    f.write(version + '\n')
print(f'engine version {version} -> {os.path.relpath(os.path.join(package_dir, "engine_version.txt"), root)}')
