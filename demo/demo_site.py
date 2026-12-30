"""The demo's site: one "Demo site" served at /site.  The Python server does not render pages (the Console builds them with the
site engine and uploads the files), so the demo publishes a tiny build made here: the title and the text of every block."""

from __future__ import annotations

import html

from qodalis_server_site import SYSTEM_CALLER, SiteService


def _text_of(block: dict) -> str:
    settings = block.get("settings") or {}
    parts = [f"<p>{html.escape(settings[k])}</p>" for k in ("title", "subtitle", "heading", "text", "body") if isinstance(settings.get(k), str) and settings[k]]
    return "".join(parts) + "".join(_text_of(c) for c in block.get("children") or [])


def _build(bundle: dict) -> dict:
    base = bundle["site"]["basePath"]
    files = []
    routes = []
    for page in bundle["pages"]:
        body = "".join(_text_of(b) for b in page["document"]["blocks"])
        menu = "".join(f'<a href="{base if p["path"] == "/" else base + p["path"]}">{html.escape(p["title"])}</a> ' for p in bundle["pages"])
        files.append({"path": page["path"], "contentType": "text/html",
                      "content": f"<!doctype html><html lang=\"{bundle['site']['language']}\"><head><meta charset=\"utf-8\"><title>{html.escape(page['title'])}</title></head>"
                                 f"<body><nav>{menu}</nav><h1>{html.escape(page['title'])}</h1>{body}</body></html>"})
        routes.append({"pageId": page["id"], "path": page["path"]})
    files.append({"path": "/404", "contentType": "text/html", "status": 404, "content": "<!doctype html><title>Not found</title><h1>Not found</h1>"})
    files.append({"path": "/robots.txt", "contentType": "text/plain", "content": "User-agent: *\nAllow: /\n"})
    return {"files": files, "routes": routes}


async def seed_demo_site(service: SiteService) -> None:
    """Creates and publishes the demo site when the store has no site yet."""
    await service.store.ready()
    if await service.store.count_sites() > 0:
        return
    site = await service.create_site({"name": "Demo site", "pathPrefix": "/site", "description": "A site made with the Qodalis site builder"}, SYSTEM_CALLER)
    landing = await service.create_page(site["id"], {"title": "Landing", "slug": "landing", "template": "landing"}, SYSTEM_CALLER)
    about = await service.create_page(site["id"], {"title": "About", "template": "about"}, SYSTEM_CALLER)
    pages = [site["homePageId"], landing["id"], about["id"]]
    made = await service.bundle(site["id"], {"publish": pages}, SYSTEM_CALLER)
    built = _build(made["bundle"])
    await service.create_version(
        site["id"], {"stamp": made["stamp"], "publish": pages, "note": "Seeded by the demo", "files": built["files"], "routes": built["routes"]}, SYSTEM_CALLER)
