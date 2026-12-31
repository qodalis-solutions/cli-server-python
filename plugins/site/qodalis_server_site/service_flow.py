"""What the flow steps of the site plugin need from the service (the Node plugin's ``withFlow``, ``editBlocks``, ``setMenuItem``, ``findMenu``,
``ownerSiteId`` and ``reportNotFound``).  A mixin of :class:`qodalis_server_site.service.SiteService`.

A step of a flow runs inside :meth:`with_flow`: the events the work raises are one hop deeper than the run and carry its correlation id, so the flows
plugin's loop guard stops a flow that changes what starts it."""

from __future__ import annotations

import asyncio
import copy
import re
import time
from typing import Any, Awaitable, Callable, Optional, TypeVar

from .model import SiteError, SitePermissions, Record
from .service_base import ID_PATTERN, SiteCaller
from .service_parts import _is_chrome

Json = dict[str, Any]
T = TypeVar("T")

_FILE_EXTENSION = re.compile(r"\.[A-Za-z0-9]{1,6}$", re.ASCII)


class SiteFlowMixin:
    # ``self._cause`` (a ContextVar: ``{hops?, correlationId?, cause: 'flow'}`` for a step of a flow, or nothing) and ``self._not_found_seen`` are set by
    # :class:`SiteServiceBase`.

    async def with_flow(self, flow: Optional[Json], work: Callable[[], Awaitable[T]]) -> T:
        """Runs ``work`` as a step of a flow run: the events it raises are one hop deeper than the run (``flow``: ``{hops?, correlationId?}``).
        Without a flow, just runs it."""
        if not flow:
            return await work()
        token = self._cause.set({"hops": int(flow.get("hops") or 0), **({"correlationId": flow["correlationId"]} if flow.get("correlationId") else {}), "cause": "flow"})
        try:
            return await work()
        finally:
            self._cause.reset(token)

    def cause_now(self) -> str:
        """``flow`` for what a step of a flow caused, ``person`` otherwise."""
        ctx = self._cause.get()
        return ctx["cause"] if ctx else "person"

    def event_chain(self) -> Optional[Json]:
        """The chain an event raised now carries: one hop deeper than the flow run behind the work, with its correlation id; ``None`` outside a flow."""
        ctx = self._cause.get()
        if not ctx or ctx.get("hops") is None:
            return None
        return {"hops": ctx["hops"] + 1, **({"correlationId": ctx["correlationId"]} if ctx.get("correlationId") else {})}

    # -- what the steps look up

    async def find_menu(self, site_id: str, ref: str) -> Optional[Json]:
        """A menu of a site by id or exact name."""
        menus = await self.store.list_menus(site_id)  # type: ignore[attr-defined]
        found = next((m for m in menus if m["id"] == ref), None) or next((m for m in menus if m["name"] == ref), None)
        return {"id": found["id"], "name": found["name"]} if found else None

    async def owner_site_id(self, kind: str, ident: str) -> str:
        """The site a page, a part or a menu belongs to (for a step that keeps a flow inside its site)."""
        found: Optional[Record] = None
        if ID_PATTERN.fullmatch(ident or ""):
            store = self.store  # type: ignore[attr-defined]
            found = await (store.get_page(ident) if kind == "page" else store.get_part(ident) if kind == "part" else store.get_menu(ident))
        if not found:
            raise SiteError(f"{kind} not found", 404, None, "not_found")
        return found["siteId"]

    # -- what the steps change

    async def edit_blocks(self, target: Json, edits: dict[str, Json], caller: SiteCaller) -> Json:
        """Sets fields of blocks of a page (draft) or of a part by block id: ``edits`` is ``{<blockId>: {<field>: <value>}}``; the values replace the
        block's settings of the same name.  An unknown block is 400 ``unknown_block``.  The page is saved as a new revision (a draft until published);
        a header or footer part needs ``site:design``.  ``target``: ``{"pageId"}`` or ``{"partId"}``."""
        self.require(caller, SitePermissions.EDIT)  # type: ignore[attr-defined]

        def apply(document: Json) -> Json:
            missing = set(edits)
            doc = copy.deepcopy(document)

            def visit(blocks: Any) -> None:
                for block in blocks or []:
                    if block.get("id") in edits:
                        block["settings"] = {**(block.get("settings") or {}), **edits[block["id"]]}
                        missing.discard(block["id"])
                    visit(block.get("children"))

            visit(doc.get("blocks"))
            if missing:
                raise SiteError(f"no block with the id {', '.join(sorted(missing))} in the document", 400, "block", "unknown_block")
            return doc

        if "pageId" in target:
            page, _ = await self.require_page(target["pageId"])  # type: ignore[attr-defined]
            return await self.update_page(page["id"], {"revision": page["revision"], "document": apply(page["document"])}, caller)  # type: ignore[attr-defined]
        part, _ = await self._require_part(target["partId"])  # type: ignore[attr-defined]
        if _is_chrome(part["kind"]):
            self.require(caller, SitePermissions.DESIGN)  # type: ignore[attr-defined]
        return await self.update_part(part["id"], {"revision": part["revision"], "document": apply(part["document"])}, caller)  # type: ignore[attr-defined]

    async def set_menu_item(self, menu_id: str, change: Json, caller: SiteCaller) -> Json:
        """Adds, changes or removes an item of a menu (by its label, at the top level): ``{op: 'add', label, link, position?}``, ``{op: 'set', label, newLabel?,
        link?}``, ``{op: 'remove', label}``; a link is ``{type: 'url', url}`` or ``{type: 'page', pageId}`` (a path such as ``/about`` is read as the page of
        the site).  Needs ``site:edit`` (``site:design`` for a header or footer menu)."""
        self.require(caller, SitePermissions.EDIT)  # type: ignore[attr-defined]
        menu = await self.store.get_menu(menu_id)  # type: ignore[attr-defined]
        if not menu:
            raise SiteError("menu not found", 404)

        async def link(value: Any) -> Any:
            if not isinstance(value, dict):
                raise SiteError('link must be an object: { type: "url", url } or { type: "page", pageId }', 400, "link")
            if value.get("type") == "page" and isinstance(value.get("pageId"), str) and value["pageId"].startswith("/"):
                found = await self.find_page(menu["siteId"], value["pageId"])  # type: ignore[attr-defined]
                if not found:
                    raise SiteError(f"the site has no page {value['pageId']}", 400, "link", "unknown_page")
                return {"type": "page", "pageId": found["id"]}
            return value

        items = [dict(i) for i in menu["items"]]
        at = next((n for n, i in enumerate(items) if i["label"] == change["label"]), -1)
        op = change["op"]
        if op == "add":
            if at >= 0:
                raise SiteError(f'the menu already has an item "{change["label"]}"', 409, "label", "item_exists")
            item = {"label": change["label"], "link": await link(change.get("link"))}
            position = change.get("position")
            index = min(max(len(items) if position is None else int(position), 0), len(items))
            items.insert(index, item)
        else:
            if at < 0:
                raise SiteError(f'the menu has no item "{change["label"]}"', 404, "label", "unknown_item")
            if op == "remove":
                del items[at]
            else:
                items[at] = {**items[at], "label": change.get("newLabel") or items[at]["label"],
                             **({"link": await link(change["link"])} if change.get("link") is not None else {})}
        return await self.update_menu(menu_id, {"items": items}, caller)  # type: ignore[attr-defined]

    # -- broken links

    def report_not_found(self, site_id: str, path: str, referrer: str) -> None:
        """A visitor asked a live site for an address it does not have: raises ``site:page-not-found`` ``{path, referrer}``, sampled (the same address
        at most once a minute, the site at most ten a minute, nothing for files with an extension: pictures and scripts are not "pages") so that a
        crawler cannot flood the bus.  ``path`` is the full request path (with the site's prefix).  Never waits for the event."""
        if _FILE_EXTENSION.search(path) or len(path) > 300:
            return
        now = time.monotonic()
        key = f"{site_id}\n{path}"
        if self._not_found_seen.get(key, -1e9) > now - 60:
            return
        recent = sum(1 for k, at in self._not_found_seen.items() if k.startswith(f"{site_id}\n") and at > now - 60)
        if recent >= 10:
            return
        if len(self._not_found_seen) > 2000:
            self._not_found_seen.clear()
        self._not_found_seen[key] = now

        async def report() -> None:
            try:
                site = await self.store.get_site(site_id)  # type: ignore[attr-defined]
                if site:
                    await self.emit("site:page-not-found", site, {"path": path[:300], "referrer": referrer[:300]})  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001
                pass

        try:
            task = asyncio.get_running_loop().create_task(report())
        except RuntimeError:
            return
        self._background_events.add(task)  # type: ignore[attr-defined]
        task.add_done_callback(self._background_events.discard)  # type: ignore[attr-defined]
