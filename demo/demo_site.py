"""The demo's site: one "Demo site" served at /site.  The Python server does not render pages (the Console builds them with the site
engine and uploads the files), so the seed uploads a build the real engine made from the seeded pages (``demo_site_build.json``,
made by ``make_demo_site_build.py``)."""

from __future__ import annotations

import json
import os
from typing import Any

from qodalis_server_site import SYSTEM_CALLER, SiteService
from qodalis_server_site.service import item_address

BUILD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "demo_site_build.json")


LIST_SETTINGS = {"collection": "content/articles", "heading": "Latest articles", "layout": "cards", "titleField": "title", "textField": "excerpt",
                 "imageField": "coverUrl", "dateField": "publishedAt", "sortField": "publishedAt", "sortDir": "desc", "size": 6, "paged": True,
                 "linkTo": "item", "emptyText": "No articles yet."}


async def create_demo_pages(service: SiteService) -> tuple[dict, dict[str, dict]]:
    """The site and its pages: landing and about from the engine's templates, the Blog (a paged list of the content plugin's articles) with its
    item page (served at ``/site/blog/<slug>``), and, when the data explorer is there, Customers (a data set) and Guestbook (a form with public
    fields and one approved submission).  ``pages["guestbookCollection"]`` is the id of the guestbook's collection."""
    site = await service.create_site({"name": "Demo site", "pathPrefix": "/site", "description": "A site made with the Qodalis site builder"}, SYSTEM_CALLER)
    landing = await service.create_page(site["id"], {"title": "Landing", "slug": "landing", "template": "landing"}, SYSTEM_CALLER)
    about = await service.create_page(site["id"], {"title": "About", "template": "about"}, SYSTEM_CALLER)
    # Dynamic data: the Blog page starts empty so that the item page can be made under it; the list then names the item page
    await service.update_site(site["id"], {"dataCollections": ["content/articles"], "revision": site["revision"]}, SYSTEM_CALLER)
    blog = await service.create_page(site["id"], {"title": "Blog", "slug": "blog"}, SYSTEM_CALLER)
    article = await service.create_page(site["id"], {
        "title": "Article", "slug": "article", "parentId": blog["id"], "kind": "item", "itemCollection": "content/articles",
        "document": {"version": 1, "blocks": [{"id": "article-cover", "type": "data-image", "settings": {"field": "coverUrl"}},
                                              {"id": "article-body", "type": "data-text", "settings": {"field": "body"}}]},
    }, SYSTEM_CALLER)
    await service.update_page(blog["id"], {"revision": blog["revision"], "document": {"version": 1, "blocks": [
        {"id": "blog-list", "type": "data-list", "settings": {**LIST_SETTINGS, "itemPage": {"type": "page", "pageId": article["id"]}}}]}}, SYSTEM_CALLER)
    pages: dict[str, Any] = {"landing": landing, "about": about, "blog": blog, "article": article}
    # A data set (a query on the demo's SQLite data) and a form with public fields and one approved submission
    try:
        await service.create_dataset({
            "id": "customers", "name": "Customers", "source": "demo-sqlite", "query": "SELECT id, name, country, plan FROM customers ORDER BY name",
            "keyField": "id", "fields": [{"name": "id", "type": "number"}, {"name": "name", "type": "text"}, {"name": "country", "type": "text"},
                                         {"name": "plan", "type": "text"}]}, SYSTEM_CALLER)
        guestbook = await service.create_form(site["id"], {
            "name": "Guestbook", "fields": [{"name": "who", "label": "Name", "type": "text", "required": True}, {"name": "message", "label": "Message", "type": "textarea"}],
            "publicFields": ["who", "message"]}, SYSTEM_CALLER)
        await service.submit_form(guestbook["id"], {"who": "Ada", "message": "Hello from the demo guestbook"}, None)
        submission = (await service.store.list_submissions(guestbook["id"], "new", 0, 1))["items"]
        if submission:
            await service.update_submission(submission[0]["id"], {"status": "approved"}, SYSTEM_CALLER)
        current = await service.get_site(site["id"])
        await service.update_site(site["id"], {"dataCollections": ["content/articles", "datasets/customers"], "revision": current["revision"]}, SYSTEM_CALLER)
        collection = f"forms/{guestbook['id'].lower()}"
        pages["customers"] = await service.create_page(site["id"], {"title": "Customers", "slug": "customers", "document": {"version": 1, "blocks": [
            {"id": "customers-list", "type": "data-list", "settings": {
                "collection": "datasets/customers", "heading": "Customers", "layout": "list", "titleField": "name", "textField": "country",
                "sortField": "name", "sortDir": "asc", "size": 10, "paged": True, "emptyText": "No customers."}}]}}, SYSTEM_CALLER)
        pages["guestbook"] = await service.create_page(site["id"], {"title": "Guestbook", "slug": "guestbook", "document": {"version": 1, "blocks": [
            {"id": "guests-list", "type": "data-list", "settings": {
                "collection": collection, "heading": "Guestbook", "layout": "list", "titleField": "who", "textField": "message",
                "sortField": "createdAt", "sortDir": "desc", "size": 10, "emptyText": "No messages yet."}}]}}, SYSTEM_CALLER)
        pages["guestbookCollection"] = collection
    except Exception as err:  # noqa: BLE001
        print(f"demo: seeding the site's data set and form failed: {err}")
    return site, pages


def _page_ids(pages: dict[str, Any]) -> list[str]:
    return [p["id"] for p in pages.values() if isinstance(p, dict)]


def _route_key(page: dict) -> str:
    """The route of a page of a bundle: an item page's file is ``<parent>/[key]``."""
    return item_address(page["path"]) if page.get("kind") == "item" else page["path"]


async def seed_demo_site(service: SiteService) -> None:
    """Creates and publishes the demo site when the store has no site yet (version 1 is the committed engine build)."""
    await service.store.ready()
    if await service.store.count_sites() > 0:
        return
    site, pages = await create_demo_pages(service)
    ids = [site["homePageId"], *_page_ids(pages)]
    made = await service.bundle(site["id"], {"publish": ids}, SYSTEM_CALLER)
    with open(BUILD, encoding="utf-8") as f:
        built: dict[str, Any] = json.load(f)
    # The build was made for the pages the maker created; a missing data set (no data explorer here) leaves its pages out
    by_path = {_route_key(p): p["id"] for p in made["bundle"]["pages"]}
    routes = [{"pageId": by_path[r["path"]], "path": r["path"]} for r in built["routes"] if r["path"] in by_path]
    files = built["files"]
    old, new = built.get("guestbookCollection"), pages.get("guestbookCollection")
    if old and new and old != new:  # the guestbook's form has its own id here
        files = [{**x, "content": x["content"].replace(old, new)} for x in files]
    published = [p for p in ids if p in {r["pageId"] for r in routes}]
    await service.create_version(
        site["id"], {"stamp": made["stamp"], "publish": published, "note": "Seeded by the demo", "files": files, "routes": routes}, SYSTEM_CALLER)
