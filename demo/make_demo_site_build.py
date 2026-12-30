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

from qodalis_server_site import SYSTEM_CALLER, MemorySiteStore, QdSiteBuilder  # noqa: E402

from demo_site import create_demo_pages  # noqa: E402


async def main(engine_dir: str) -> None:
    plugin = QdSiteBuilder().use_memory().background(False).set_console_dir(False).build()
    service = plugin.service
    await service.store.ready()
    site, pages = await create_demo_pages(service)
    ids = [site["homePageId"], *[p["id"] for p in pages.values()]]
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
    out = {"files": built["files"], "routes": [{"path": r["path"]} for r in built["routes"]], "paths": sorted(paths.values())}
    with open(os.path.join(HERE, "demo_site_build.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print(f"{len(out['files'])} files, routes {[r['path'] for r in out['routes']]}")


asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "..", "..", "site-engine")))
