#!/usr/bin/env python3
"""Copy what the site plugin needs from a checkout of the site engine (qodalis-solutions/site-engine).

    python scripts/sync-site-engine.py [path-to-site-engine]     (default: ../site-engine next to this repo)

dist/index.js (node)         -> plugins/site/qodalis_server_site/engine_data.json   (the page templates, the default theme and the theme presets)
dist/catalog.json            -> plugins/site/qodalis_server_site/catalog.json   (shipped in the wheel)
package.json "version"       -> plugins/site/qodalis_server_site/engine_version.txt
vectors/validation.json,
vectors/normalize.json,
vectors/markdown-lite.json, theme.json, parts.json, warnings.json,
vectors/data/*, vectors/template/*, vectors/render/*, vectors/site-theme/*, vectors/site-scripts/*, vectors/site-actions/*,
vectors/site-texts/*   -> tests/fixtures/site/ (the same folders)
vectors/npm-tarballs.json -> tests/fixtures/site/ (the strict npm tarball reader's corpus, tests/test_npm_tarball_corpus.py)
"""
import json
import os
import shutil
import subprocess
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

engine_data = subprocess.run(
    ['node', '-e', "const e=require(process.argv[1]);process.stdout.write(JSON.stringify({templates:e.templates,defaultTheme:e.defaultTheme,presets:e.themePresets},null,2)+'\\n')",
     os.path.join(engine, 'dist', 'index.js')],
    check=True, capture_output=True, text=True).stdout
with open(os.path.join(package_dir, 'engine_data.json'), 'w', encoding='utf-8', newline='\n') as f:
    f.write(engine_data)
print('templates and default theme -> ' + os.path.relpath(os.path.join(package_dir, 'engine_data.json'), root))

os.makedirs(fixtures_dir, exist_ok=True)
for name in ('markdown-lite.json', 'theme.json', 'parts.json', 'warnings.json', 'npm-tarballs.json'):
    copies.append((os.path.join(engine, 'vectors', name), os.path.join(fixtures_dir, name)))
for folder in ('data', 'template', 'render', 'site-theme', 'site-scripts', 'site-actions', 'site-texts'):
    os.makedirs(os.path.join(fixtures_dir, folder), exist_ok=True)
    for name in sorted(os.listdir(os.path.join(engine, 'vectors', folder))):
        copies.append((os.path.join(engine, 'vectors', folder, name), os.path.join(fixtures_dir, folder, name)))
for src, dest in copies:
    shutil.copyfile(src, dest)
    print(f'{os.path.relpath(src, engine)} -> {os.path.relpath(dest, root)}')

with open(os.path.join(package_dir, 'engine_version.txt'), 'w', encoding='utf-8', newline='\n') as f:
    f.write(version + '\n')
print(f'engine version {version} -> {os.path.relpath(os.path.join(package_dir, "engine_version.txt"), root)}')
