#!/usr/bin/env python3
"""Builds ``demo_site_build.json``: the pages of the seeded demo site as the real site engine renders them (this server does not
render).  Needs Node.js and the engine (``../site-engine/dist``): ``python demo/make_demo_site_build.py [engine-dir]``.  The seed
(``demo_site.py``) uploads these files, so the demo's version 1 is a real build."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
sys.path.insert(0, HERE)

from types import SimpleNamespace  # noqa: E402

from qodalis_server_content import QdContentBuilder  # noqa: E402
from qodalis_server_content.site_source import create_content_site_source  # noqa: E402
from qodalis_server_site import SYSTEM_CALLER, QdSiteBuilder  # noqa: E402
from qodalis_server_weather.weather_block_pack import weather_block_pack  # noqa: E402

from demo_site import PlainActions, _page_ids, create_demo_pages, identities  # noqa: E402


class _FlowsPort:
    async def get(self, caller, flow_id):
        return {"id": flow_id}

    async def create(self, caller, body):
        return {"id": "flow"}


class _Services:
    """What the site plugin looks up on a server: the content plugin's source, a data explorer that knows the demo's SQLite source (the
    build needs the shape of the collections, not their rows), and a flows port so that the buttons that start a flow are in the build."""

    def __init__(self) -> None:
        content = QdContentBuilder().build()
        explorer = SimpleNamespace(sources=lambda: [SimpleNamespace(name="demo-sqlite")], can_query=lambda caller, source: True)
        self.items = {"site.sources:content": create_content_site_source(content.service), "data-explorer": explorer, "flows": _FlowsPort()}

    def get(self, name: str):
        return self.items.get(name)

    def has(self, name: str) -> bool:
        return name in self.items

    def names(self, prefix: str = ""):
        return [n for n in self.items if n.startswith(prefix)]


async def main(engine_dir: str) -> None:
    plugin = QdSiteBuilder().use_memory().use_services(_Services()).background(False).set_console_dir(False).build()
    service = plugin.service
    service.blocks.register(weather_block_pack(), "weather")  # the About page has a weather block, which the weather plugin brings
    await service.store.ready()
    await plugin.themes_ready()  # the theme harbor is a bundled one
    site, pages, _ = await create_demo_pages(service, PlainActions())
    ids = [site["homePageId"], *_page_ids(pages)]
    made = await service.bundle(site["id"], {"publish": ids}, SYSTEM_CALLER)
    with tempfile.TemporaryDirectory() as tmp:
        source, target = os.path.join(tmp, "bundle.json"), os.path.join(tmp, "built.json")
        with open(source, "w", encoding="utf-8") as f:
            json.dump(made["bundle"], f)
        script = ("const e=require(process.argv[1]);const fs=require('fs');const o=e.buildSite(JSON.parse(fs.readFileSync(process.argv[2],'utf8')));"
                  "fs.writeFileSync(process.argv[3],JSON.stringify({files:o.files,routes:o.routes}))")
        subprocess.run(["node", "-e", script, os.path.abspath(os.path.join(engine_dir, "dist", "index.js")), source, target], check=True)
        with open(target, encoding="utf-8") as f:
            built = json.load(f)
    paths = {p["id"]: p["path"] for p in made["bundle"]["pages"]}
    # The ids of the records the files name: the seed replaces them with the ones of its own site
    out = {"files": built["files"], "routes": [{"path": r["path"]} for r in built["routes"]], "paths": sorted(paths.values()),
           "ids": await identities(service, site["id"], made["bundle"])}
    with open(os.path.join(HERE, "demo_site_build.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print(f"{len(out['files'])} files, routes {[r['path'] for r in out['routes']]}")


asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "..", "..", "site-engine")))
