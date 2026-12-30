"""The demo's site: one "Demo site" served at /site.  The Python server does not render pages (the Console builds them with the site
engine and uploads the files), so the seed uploads a build the real engine made from the seeded pages (``demo_site_build.json``,
made by ``make_demo_site_build.py``)."""

from __future__ import annotations

import json
import os
from typing import Any

from qodalis_server_site import SYSTEM_CALLER, SiteService

BUILD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "demo_site_build.json")


async def create_demo_pages(service: SiteService) -> tuple[dict, dict[str, dict]]:
    """The site and its pages (landing, about) from the engine's templates."""
    site = await service.create_site({"name": "Demo site", "pathPrefix": "/site", "description": "A site made with the Qodalis site builder"}, SYSTEM_CALLER)
    landing = await service.create_page(site["id"], {"title": "Landing", "slug": "landing", "template": "landing"}, SYSTEM_CALLER)
    about = await service.create_page(site["id"], {"title": "About", "template": "about"}, SYSTEM_CALLER)
    return site, {"landing": landing, "about": about}


async def seed_demo_site(service: SiteService) -> None:
    """Creates and publishes the demo site when the store has no site yet (version 1 is the committed engine build)."""
    await service.store.ready()
    if await service.store.count_sites() > 0:
        return
    site, pages = await create_demo_pages(service)
    ids = [site["homePageId"], pages["landing"]["id"], pages["about"]["id"]]
    made = await service.bundle(site["id"], {"publish": ids}, SYSTEM_CALLER)
    with open(BUILD, encoding="utf-8") as f:
        built: dict[str, Any] = json.load(f)
    by_path = {p["path"]: p["id"] for p in made["bundle"]["pages"]}
    routes = [{"pageId": by_path[r["path"]], "path": r["path"]} for r in built["routes"]]
    await service.create_version(
        site["id"], {"stamp": made["stamp"], "publish": ids, "note": "Seeded by the demo", "files": built["files"], "routes": routes}, SYSTEM_CALLER)
