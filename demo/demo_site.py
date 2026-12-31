"""The demo's site: "Harbor", a made-up shared inbox for small support teams, served at the root / (the Node demo's site, ``demo-site.ts`` and
``demo-site-interactions.ts``).  The Python server does not render pages (the Console builds them with the site engine and uploads the
files), so the seed makes the pages, forms, actions and theme as ordinary records and uploads a build the real engine made from the same
pages (``demo_site_build.json``, made by ``make_demo_site_build.py``: run it again when the pages, blocks, forms, actions or theme change).

The About page has the weather block of the weather plugin (its pack is registered at the plugins' load, which the demo's seed waits for).  The stand-in Plugin store with site themes is ``demo_theme_store.py``
(``QD_DEMO_THEME_STORE=1``)."""

from __future__ import annotations

import json
import os
from typing import Any, Optional

from qodalis_server_site import SYSTEM_CALLER, SiteService
from qodalis_server_site.service import item_address

HERE = os.path.dirname(os.path.abspath(__file__))
BUILD = os.path.join(HERE, "demo_site_build.json")
DOCUMENTS = os.path.join(HERE, "demo_site_documents.json")  # the home, landing and about pages: demo-site.ts of the Node demo, as JSON (page links as "@home", ...)

SITE = {
    "name": "Harbor",
    "title": "Harbor \u00b7 Shared inbox for small teams",
    "description": "Harbor puts your team\u2019s email, chat and contact forms in one calm shared inbox, so everyone sees who is answering what and nobody replies twice.",
    "pathPrefix": "",
}
#: The address the pre-built files were made for (``make_demo_site_build.py``); the seed puts the demo's own address in its place
BUILD_BASE_URL = "http://localhost:8048"


def demo_base_url() -> str:
    """The public address of the demo as it starts: ``QD_DEMO_BASE_URL``, else ``http://<HOST>:<PORT>`` (``localhost`` for a wildcard host), the way ``main.py`` reads them."""
    explicit = (os.environ.get("QD_DEMO_BASE_URL") or "").rstrip("/")
    if explicit:
        return explicit
    host = os.environ.get("HOST", "0.0.0.0")
    if host in ("", "0.0.0.0", "::", "[::]"):
        host = "localhost"
    return f"http://{host}:{os.environ.get('PORT', '8048')}"


CALLBACK_NAME = "Request a callback"
NOTIFY_NAME = "Notify me about posts like this"
ANNOUNCEMENT = "Harbor 4 is here: shared drafts and a calmer inbox."


def _links(value: Any, links: dict[str, str]) -> Any:
    if isinstance(value, str):
        return links.get(value, value) if value.startswith("@") else value
    if isinstance(value, list):
        return [_links(x, links) for x in value]
    if isinstance(value, dict):
        return {k: _links(x, links) for k, x in value.items()}
    return value


def document(name: str, links: dict[str, str]) -> dict:
    """The page document ``name`` (home, landing or about) with its links to the pages of the site (``links``: ``@home`` ... to page ids)."""
    with open(DOCUMENTS, encoding="utf-8") as f:
        return _links(json.load(f)[name], links)


def _doc(*blocks: dict) -> dict:
    return {"version": 1, "blocks": list(blocks)}


def _heading(id_: str, text: str) -> dict:
    return {"id": id_, "type": "heading", "settings": {"text": text, "level": "2", "align": "left"}}


def _text(id_: str, body: str) -> dict:
    return {"id": id_, "type": "richText", "settings": {"body": body, "align": "left", "width": "normal"}}


def _field(name: str, label: str, type_: str, **extra: Any) -> dict:
    return {"name": name, "label": label, "type": type_, "required": True, **extra}


LIST_SETTINGS = {"collection": "content/articles", "heading": "Latest articles", "layout": "cards", "titleField": "title", "textField": "excerpt",
                 "imageField": "coverUrl", "dateField": "publishedAt", "sortField": "publishedAt", "sortDir": "desc", "size": 6, "paged": True,
                 "linkTo": "item", "emptyText": "No articles yet."}


class DemoActions:
    """Makes the two actions of the demo site.  This one makes them the way the Console does, from recipes: a flow of the flows plugin starts on each press."""

    async def callback(self, service: SiteService, site: dict) -> tuple[str, Optional[str]]:
        made = await service.actions.from_recipe(site["id"], {
            "recipe": "create-task", "params": {"project": "DEMO", "title": "Call back a visitor of {{ trigger.data.pagePath }}"},
            "target": {"kind": "button", "pageId": site["homePageId"], "blockId": "callback", "field": "primaryLink"}, "name": CALLBACK_NAME,
            "success": {"type": "message", "text": "Thank you: we will call you back."}, "failure": "We could not take your request. Please write to us instead."},
            SYSTEM_CALLER)
        return made["action"]["id"], made["flow"]["id"]

    async def notify(self, service: SiteService, site: dict, blog_id: str) -> str:
        made = await service.actions.from_recipe(site["id"], {
            "recipe": "notify-me", "params": {"message": 'A visitor wants to hear about posts like "{{ trigger.data.fields.post }}".'},
            "target": {"kind": "button", "pageId": blog_id, "blockId": "blog-list", "field": "rowAction"}, "name": NOTIFY_NAME,
            "success": {"type": "message", "text": "Noted: we will tell you."}}, SYSTEM_CALLER)
        await service.actions.put(site["id"], made["action"]["id"], {**made["action"], "fields": [{"name": "post", "type": "text", "maxLength": 200}]}, SYSTEM_CALLER)
        return made["action"]["id"]


class PlainActions(DemoActions):
    """The actions of the build maker, which has no flows plugin: the same actions (names, messages, fields) on a stand-in flow."""

    async def callback(self, service: SiteService, site: dict) -> tuple[str, Optional[str]]:
        made = await service.actions.create(site["id"], {
            "name": CALLBACK_NAME, "flowId": "demo-flow", "success": {"message": "Thank you: we will call you back."},
            "failure": "We could not take your request. Please write to us instead."}, SYSTEM_CALLER)
        return made["id"], None

    async def notify(self, service: SiteService, site: dict, blog_id: str) -> str:
        made = await service.actions.create(site["id"], {
            "name": NOTIFY_NAME, "flowId": "demo-flow", "success": {"message": "Noted: we will tell you."}, "fields": [{"name": "post", "type": "text", "maxLength": 200}]}, SYSTEM_CALLER)
        return made["id"]


def _warn(what: str, err: BaseException) -> None:
    print(f"demo: {what}: {getattr(err, 'message', None) or err} {json.dumps(getattr(err, 'extra', None) or '', default=str)}")


async def _seed_parts(service: SiteService, site_id: str, chrome: bool) -> None:
    """The menu Main and, unless the theme brings its own, a custom header (logo, the menu and a button) and a footer."""
    pages = {p["slug"]: p for p in await service.store.list_pages(site_id) if p["parentId"] == ""}
    link = lambda slug: {"type": "page", "pageId": pages[slug]["id"]}  # noqa: E731
    wanted = ["landing", "about", "blog", "contact", "newsletter", "guestbook", "quote", "callback"]
    menu = await service.create_menu(site_id, {"name": "Main", "items": [{"label": pages[s]["title"], "link": link(s)} for s in wanted if s in pages]}, SYSTEM_CALLER)
    if not chrome:
        return
    header = await service.create_part(site_id, {"kind": "header", "name": "Main header", "document": _doc({
        "id": "hd", "type": "container", "settings": {"direction": "row", "justify": "between", "align": "center"}, "children": [
            {"id": "hd-logo", "type": "logo", "settings": {"text": "Harbor", "size": "large"}},
            {"id": "hd-menu", "type": "menu", "settings": {"menu": menu["id"], "layout": "bar", "align": "right"}},
            {"id": "hd-cta", "type": "buttons", "settings": {"items": [{"label": "Get started", "link": link("landing"), "style": "primary"}], "align": "right"}}]})}, SYSTEM_CALLER)
    footer = await service.create_part(site_id, {"kind": "footer", "name": "Main footer", "document": _doc({
        "id": "ft", "type": "container", "settings": {"direction": "column", "align": "center"}, "children": [
            {"id": "ft-menu", "type": "menu", "settings": {"menu": menu["id"], "layout": "inline", "align": "center"}},
            {"id": "ft-text", "type": "richText", "settings": {"body": "Made with the Qodalis site builder. Parts are shared by every page.", "align": "center"}}]})}, SYSTEM_CALLER)
    await service.update_site(site_id, {"header": header["id"], "footer": footer["id"]}, SYSTEM_CALLER)


async def create_demo_pages(service: SiteService, actions: Optional[DemoActions] = None, base_url: str = BUILD_BASE_URL) -> tuple[dict, dict[str, dict], dict[str, Any]]:
    """The site with all its records, as drafts (nothing is published): the pages Home, Landing, About, Blog (a paged list of the content plugin's
    articles, with its item page served at ``/blog/<slug>``), Contact, Newsletter, Guestbook, Quote and Callback; Customers when the data explorer is
    there; the forms, the data set, the actions (``actions``: none makes no callback and no row button), the menu Main, the theme ``harbor`` and the
    site text ``announcement``.  Returns the site, its pages by name and ``{"forms": {name: id}, "callback": id, "callbackFlow": id}``."""
    C = SYSTEM_CALLER
    site = await service.create_site({**SITE, "baseUrl": base_url}, C)
    home = site["homePageId"]
    landing = await service.create_page(site["id"], {"title": "Landing", "slug": "landing", "document": document("landing", {"@home": home})}, C)
    about = await service.create_page(site["id"], {"title": "About", "slug": "about", "document": document("about", {"@home": home, "@landing": landing["id"]})}, C)
    # Dynamic data: the Blog page starts empty so that the item page can be made under it; the list then names the item page
    await service.update_site(site["id"], {"dataCollections": ["content/articles"], "revision": site["revision"]}, C)
    blog = await service.create_page(site["id"], {"title": "Blog", "slug": "blog"}, C)
    article = await service.create_page(site["id"], {
        "title": "Article", "slug": "article", "parentId": blog["id"], "kind": "item", "itemCollection": "content/articles",
        "document": _doc({"id": "article-cover", "type": "data-image", "settings": {"field": "coverUrl"}}, {"id": "article-body", "type": "data-text", "settings": {"field": "body"}})}, C)
    await service.update_page(blog["id"], {"revision": blog["revision"], "document": _doc(
        {"id": "blog-list", "type": "data-list", "settings": {**LIST_SETTINGS, "itemPage": {"type": "page", "pageId": article["id"]}}})}, C)
    current_home = await service.get_page(home)
    await service.update_page(home, {"revision": current_home["revision"], "document": document("home", {"@home": home, "@landing": landing["id"], "@about": about["id"], "@blog": blog["id"]})}, C)

    # The data set (a query on the demo's SQLite data) and the forms; a server without the data explorer has no data sets, the rest is still made
    has_dataset = False
    try:
        await service.create_dataset({
            "id": "customers", "name": "Customers", "source": "demo-sqlite", "query": "SELECT id, name, country, plan FROM customers ORDER BY name",
            "keyField": "id", "fields": [{"name": "id", "type": "number"}, {"name": "name", "type": "text"}, {"name": "country", "type": "text"},
                                         {"name": "plan", "type": "text"}]}, C)
        has_dataset = True
    except Exception as err:  # noqa: BLE001
        _warn("the customers data set was not made", err)
    contact = await service.create_form(site["id"], {
        "name": "Contact", "fields": [_field("name", "Name", "text"), _field("email", "Email", "email"),
                                      _field("topic", "Topic", "select", options=["sales", "support", "other", "break"]), _field("message", "Message", "textarea")],
        "consentLabel": "I agree that Harbor may answer me by email.", "submitLabel": "Send message",
        "successMessage": "Thank you, we will answer within one working day."}, C)
    newsletter = await service.create_form(site["id"], {
        "name": "Newsletter", "fields": [_field("email", "Email", "email")], "consentLabel": "Send me the Harbor newsletter.", "submitLabel": "Subscribe",
        "successMessage": "Subscribed. A welcome email follows in about a minute."}, C)
    guestbook = await service.create_form(site["id"], {
        "name": "Guestbook", "fields": [{"name": "who", "label": "Name", "type": "text", "required": True}, {"name": "message", "label": "Message", "type": "textarea"}],
        "publicFields": ["who", "message"]}, C)
    quote = await service.create_form(site["id"], {
        "name": "Quote request", "fields": [_field("name", "Name", "text"), _field("email", "Email", "email"), _field("product", "Plan", "select", options=["starter", "pro", "enterprise"]),
                                            _field("seats", "Seats", "number"), {"name": "estimate", "label": "Estimate", "type": "text", "setByFlow": True}],
        "publicFields": ["product", "estimate"], "submitLabel": "Ask for a quote", "successMessage": "Thank you. The estimate is on its way by email."}, C)
    try:
        await service.submit_form(guestbook["id"], {"who": "Ada", "message": "Hello from the demo guestbook"}, None)
        submission = (await service.store.list_submissions(guestbook["id"], "new", 0, 1))["items"]
        if submission:
            await service.update_submission(submission[0]["id"], {"status": "approved"}, C)
    except Exception as err:  # noqa: BLE001
        _warn("the first guestbook entry was not made", err)
    # The collections a page may list: the articles, the customers, the answers of the guestbook and of the quote form
    gb_collection, quote_collection = f"forms/{guestbook['id'].lower()}", f"forms/{quote['id'].lower()}"
    fresh = await service.get_site(site["id"])
    await service.update_site(site["id"], {"dataCollections": ["content/articles", *(["datasets/customers"] if has_dataset else []), gb_collection, quote_collection],
                                           "revision": fresh["revision"]}, C)

    pages: dict[str, Any] = {"home": await service.get_page(home), "landing": landing, "about": about, "blog": blog, "article": article}
    if has_dataset:
        pages["customers"] = await service.create_page(site["id"], {"title": "Customers", "slug": "customers", "document": _doc(
            {"id": "customers-list", "type": "data-list", "settings": {
                "collection": "datasets/customers", "heading": "Customers", "layout": "list", "titleField": "name", "textField": "country",
                "sortField": "name", "sortDir": "asc", "size": 10, "paged": True, "emptyText": "No customers."}})}, C)

    # The actions: "Request a callback" is the second button of the landing hero, the "Notify me" button is on every row of the blog list
    callback, callback_flow = None, None
    if actions is not None:
        try:
            callback, callback_flow = await actions.callback(service, site)
        except Exception as err:  # noqa: BLE001
            _warn("the callback action was not made", err)
    try:
        if callback is not None:
            await service.edit_blocks({"pageId": landing["id"]}, {"landing-hero": {"secondaryLabel": "Request a callback", "secondaryLink": {"type": "action", "actionId": callback}}}, C)
        if actions is not None:
            notify = await actions.notify(service, site, blog["id"])
            await service.edit_blocks({"pageId": blog["id"]}, {"blog-list": {"rowActionLabel": NOTIFY_NAME, "rowAction": {
                "type": "action", "actionId": notify, "values": {"post": {"from": "row", "field": "title"}}}}}, C)
    except Exception as err:  # noqa: BLE001
        _warn("the landing and blog buttons were not made", err)

    # The pages of the forms: Contact, Newsletter, Guestbook, Quote, and Callback (a button on its own page)
    async def page(key: str, title: str, blocks: list[dict]) -> None:
        pages[key] = await service.create_page(site["id"], {"title": title, "slug": key, "document": _doc(*blocks)}, C)

    await page("contact", "Contact", [
        _heading("t", "Contact"),
        _text("what", "**Try it.** Pick a topic and send the form. *sales*: an email in the capture inbox (Console, Messaging, Captured) and a task in the project DEMO. *support*: an urgent task in DEMO. *other*: a notification in the Console bell. *break*: the flow fails on purpose, see the red run in Flows, Runs."),
        {"id": "f", "type": "form", "settings": {"form": contact["id"], "title": "Write to us"}}])
    await page("newsletter", "Newsletter", [
        _heading("t", "Newsletter"),
        _text("what", "**Try it.** Subscribe: the flow waits one minute (Flows, Runs shows it waiting) and then sends a welcome email to the capture inbox (Messaging, Captured)."),
        {"id": "f", "type": "form", "settings": {"form": newsletter["id"], "title": "Subscribe"}}])
    await page("guestbook", "Guestbook", [
        _heading("t", "Guestbook"),
        _text("what", "**Try it.** Sign the guestbook: the flow opens an approval task in DEMO and waits. Move it to *Done* and the entry shows below; move it to *Cancelled* and it never does."),
        {"id": "f", "type": "form", "settings": {"form": guestbook["id"], "title": "Sign the guestbook"}},
        {"id": "list", "type": "data-list", "settings": {"collection": gb_collection, "heading": "Guestbook", "layout": "list", "titleField": "who", "textField": "message",
                                                           "sortField": "createdAt", "sortDir": "desc", "size": 10, "emptyText": "No messages yet."}}])
    if callback is not None:
        await page("callback", "Callback", [
            _heading("t", "Request a callback"),
            _text("what", "**Try it.** Press the button: it starts a flow (the action *Request a callback*), which makes a task in DEMO and a second flow mails the capture inbox. No form: the button is a small form of its own, with a hidden check against robots."),
            {"id": "cb", "type": "hero", "settings": {"title": "Want us to call you?", "primaryLabel": "Request a callback", "primaryLink": {"type": "action", "actionId": callback}}}])
    await page("quote", "Quote", [
        _heading("t", "Quote"),
        _text("what", "**Try it.** Ask for a quote: the flow computes an estimate from the plan and the seats and emails it to the capture inbox (Messaging, Captured), writes it into the request and marks the request approved, so that it appears in the list below with its estimate."),
        {"id": "f", "type": "form", "settings": {"form": quote["id"], "title": "Ask for a quote"}},
        {"id": "list", "type": "data-list", "settings": {"collection": quote_collection, "heading": "Recent quote requests", "layout": "list", "titleField": "product",
                                                           "textField": "estimate", "sortField": "createdAt", "sortDir": "desc", "size": 5, "emptyText": "No requests yet."}}])

    # The menu first, then the theme harbor (header, footer and look; its menu blocks show the menu "Main"), so that the demo shows a real theme from the first second
    try:
        await _seed_parts(service, site["id"], False)
        await service.apply_theme(site["id"], {"themeId": "harbor"}, C)
    except Exception as err:  # noqa: BLE001
        _warn("putting the theme on the site failed", err)
        try:
            if not await service.store.list_parts(site["id"]):
                await _seed_parts(service, site["id"], True)
        except Exception as err2:  # noqa: BLE001
            _warn("seeding the site's header and footer parts failed", err2)

    # The announcement bar: the banner of the home page shows the site text `announcement`, which a flow changes
    await service.set_text(site["id"], "announcement", {"value": ANNOUNCEMENT}, C)
    await service.edit_blocks({"pageId": home}, {"home-banner": {"text": {"bind": {"text": "announcement"}}}}, C)
    forms = {"contact": contact["id"], "newsletter": newsletter["id"], "guestbook": guestbook["id"], "quote": quote["id"]}
    return site, pages, {"forms": forms, "callback": callback, "callbackFlow": callback_flow}


def _page_ids(pages: dict[str, Any]) -> list[str]:
    return [p["id"] for p in pages.values() if isinstance(p, dict)]


async def identities(service: SiteService, site_id: str, bundle: dict) -> dict[str, str]:
    """The ids a build contains, by a name that is the same in every run (the ids are random): the site, its pages (by path), forms, actions and menus."""
    ids = {"site": site_id}
    for p in bundle["pages"]:
        ids[f"page:{p['path']}"] = p["id"]
    for f in (await service.list_forms(site_id, {"size": "100"}))["items"]:
        ids[f"form:{f['name']}"] = f["id"]
    for a in (await service.store.get_site(site_id)).get("actions") or []:
        ids[f"action:{a['name']}"] = a["id"]
    for m in (await service.list_menus(site_id, {"size": "100"}))["items"]:
        ids[f"menu:{m['name']}"] = m["id"]
    return ids


def _route_key(page: dict) -> str:
    """The route of a page of a bundle: an item page's file is ``<parent>/[key]``."""
    return item_address(page["path"]) if page.get("kind") == "item" else page["path"]


async def seed_demo_site(service: SiteService, flows_plugin: Any = None, tasks_plugin: Any = None, flows_caller: Any = None) -> None:
    """Seeds the demo site; a failed seed is logged and the server still starts.  The site it had made is deleted again, so that the next start
    (which skips the seed when a site exists) tries once more instead of serving a half-made site."""
    before: set[str] = set()
    try:
        await service.store.ready()
        before = {s["id"] for s in await service.store.list_sites()}
        await _seed_demo_site(service, flows_plugin, tasks_plugin, flows_caller)
    except Exception as err:  # noqa: BLE001
        _warn("seeding the demo site failed; the server starts without it", err)
        try:
            for site in await service.store.list_sites():
                if site["id"] not in before:
                    await service.delete_site(site["id"], SYSTEM_CALLER)
        except Exception as err2:  # noqa: BLE001
            _warn("removing the half-made demo site failed", err2)


async def _seed_demo_site(service: SiteService, flows_plugin: Any = None, tasks_plugin: Any = None, flows_caller: Any = None) -> None:
    """Creates and publishes the demo site when the store has no site yet (version 1 is the committed engine build), then its flows (when the flows plugin
    is there).  Everything is made once, as ordinary records: the Console edits them."""
    await service.store.ready()
    if await service.store.count_sites() > 0:
        return
    with_flows = flows_plugin is not None and tasks_plugin is not None and flows_caller is not None
    if with_flows:
        await _make_tasks_admin(tasks_plugin)
    base_url = demo_base_url()
    site, pages, extra = await create_demo_pages(service, DemoActions() if with_flows else None, base_url)
    ids = _page_ids(pages)
    made = await service.bundle(site["id"], {"publish": ids}, SYSTEM_CALLER)
    with open(BUILD, encoding="utf-8") as f:
        built: dict[str, Any] = json.load(f)
    # The build was made for the pages the maker created; a missing data set (no data explorer here) leaves its pages out
    by_path = {_route_key(p): p["id"] for p in made["bundle"]["pages"]}
    routes = [{"pageId": by_path[r["path"]], "path": r["path"]} for r in built["routes"] if r["path"] in by_path]
    files = built["files"]
    mine = await identities(service, site["id"], made["bundle"])
    for key, old in built.get("ids", {}).items():  # the ids of the build are the maker's: this site has its own
        new = mine.get(key)
        if new and new != old:
            files = [x if x.get("encoding") == "base64" else {**x, "content": x["content"].replace(old, new).replace(old.lower(), new.lower())} for x in files]
    if base_url != BUILD_BASE_URL:  # the build's links, canonical and sitemap addresses name the address it was made for
        files = [x if x.get("encoding") == "base64" else {**x, "content": x["content"].replace(BUILD_BASE_URL, base_url)} for x in files]
    published = [p for p in ids if p in {r["pageId"] for r in routes}]
    await service.create_version(
        site["id"], {"stamp": made["stamp"], "publish": published, "note": "Seeded by the demo", "files": files, "routes": routes}, SYSTEM_CALLER)
    if with_flows:
        from demo_site_flows import seed_site_flows

        await seed_site_flows(flows_plugin, tasks_plugin, flows_caller, site, extra["forms"], extra["callback"])


async def _make_tasks_admin(tasks_plugin: Any) -> None:
    """A recipe that makes tasks adds its flow to the project's members, and a project needs a person who is admin to be edited."""
    from datetime import datetime, timezone

    project = await tasks_plugin.store.get_project({"key": "DEMO"})
    if not project:
        return
    members = await tasks_plugin.store.get_members(project["id"])
    if not any(m["kind"] != "flow" and m["role"] == "admin" for m in members):
        await tasks_plugin.store.replace_members(project["id"], [*members, {"projectId": project["id"], "kind": "group", "subjectId": "admins", "role": "admin"}],
                                                 datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z")


async def seed_demo_articles(content_plugin: Any) -> None:
    """Three published articles (no pictures) on a new content database, so the site's Blog list and its row button show something at once."""
    from qodalis_server_content.service import SYSTEM

    service = content_plugin.service
    if (await service.list_articles({"size": 1}))["total"] > 0:
        return
    for title, excerpt, body in (
            ("Shared inboxes without the chaos", "Five habits that keep a team from answering the same email twice.",
             "When two people answer the same customer, the customer notices. Put every conversation in one place, show who is typing, and let replies wait for a name."),
            ("What a calm inbox looks like", "Fewer tabs, one queue, and a clear owner for every message.",
             "A calm inbox is not an empty one. It is one where every message has an owner, a status and a next step, and where nothing needs to be forwarded to be seen."),
            ("Harbor 4: shared drafts", "Write a reply together before it goes out.",
             "Shared drafts let a colleague suggest a sentence or approve a tricky answer, without copying text between chats and mail.")):
        await service.create_article({"title": title, "excerpt": excerpt, "body": body, "status": "published", "language": "en", "authors": ["Harbor team"]}, SYSTEM)
