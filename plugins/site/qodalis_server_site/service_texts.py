"""The named texts of a site and the maintenance of one site (the Node plugin's ``service.ts``, sections "site texts" and ``setMaintenance``).  A
mixin of :class:`qodalis_server_site.service.SiteService`.  This server does not render: a text change answers
``{rebuilt: false, live: false, reason: "render_on_client"}`` (the bundle of the client carries the texts)."""

from __future__ import annotations

import copy
from typing import Any, Optional

from . import inputs as v
from .model import RevisionConflictError, SiteError, SitePermissions, snapshot_of
from .service_base import SiteCaller, actor_name
from .site_texts import validate_site_texts
from .tree import has_text_binding, parse_source

Json = dict[str, Any]


def _bound_names(node: Any, found: list[str]) -> None:
    """Every ``{"bind": {"text": <name>}}`` in a document (the bind object holds nothing else), in document order."""
    if isinstance(node, list):
        for x in node:
            _bound_names(x, found)
    elif isinstance(node, dict):
        bound = node.get("bind")
        if isinstance(bound, dict) and len(bound) == 1 and isinstance(bound.get("text"), str):
            found.append(bound["text"])
        for x in node.values():
            _bound_names(x, found)


def _freeze(node: Any, name: str, value: str) -> Any:
    """The document with every value that is only the binding to ``name`` replaced by ``value`` as plain text."""
    if isinstance(node, list):
        return [_freeze(x, name, value) for x in node]
    if isinstance(node, dict):
        bound = node.get("bind")
        if len(node) == 1 and isinstance(bound, dict) and len(bound) == 1 and bound.get("text") == name:
            return value
        return {k: _freeze(x, name, value) for k, x in node.items()}
    return node


def _has_binding(document: Any, name: str) -> bool:
    found: list[str] = []
    _bound_names(document, found)
    return name in found


class SiteTextsMixin:
    async def _text_usage(self, site: Json) -> dict[str, list[Json]]:
        """Where each text is bound in the draft documents of the pages and parts: name -> ``{pageId, pageTitle}`` or ``{partId, partName}``."""
        out: dict[str, list[Json]] = {}
        if not (site.get("texts") or {}):
            return out

        def scan(document: Any, ref: Json) -> None:
            names: list[str] = []
            _bound_names(document, names)
            for name in names:
                refs = out.setdefault(name, [])
                if ref not in refs:
                    refs.append(ref)

        for p in await self.store.list_pages(site["id"]):  # type: ignore[attr-defined]
            scan(p["document"], {"pageId": p["id"], "pageTitle": p["title"]})
        for part in await self.store.list_parts(site["id"]):  # type: ignore[attr-defined]
            scan(part["document"], {"partId": part["id"], "partName": part["name"]})
        return out

    async def list_texts(self, site_id: str, query: Any, caller: SiteCaller) -> Json:
        """``GET /sites/{id}/texts``: the named texts of a site, by name, paged, with where each is used.  Needs ``site:read``."""
        self.require(caller, SitePermissions.READ)  # type: ignore[attr-defined]
        site = await self.require_site(site_id)  # type: ignore[attr-defined]
        usage = await self._text_usage(site)
        texts = site.get("texts") or {}
        items = [{"name": n, "value": texts[n], "usedBy": usage.get(n, [])} for n in sorted(texts)]
        return self.paged(items, query)  # type: ignore[attr-defined]

    async def set_text(self, site_id: str, name: str, body: Any, caller: SiteCaller) -> Json:
        """``PUT /sites/{id}/texts/{name}`` ``{value}``: sets one named text (a-z, 0-9 and ``_``, starting with a letter, at most 40 characters; at most 100
        texts, 2000 characters each, no control characters).  Needs ``site:edit``."""
        if not isinstance(body, dict):
            raise SiteError("the body must be a JSON object")
        self.require(caller, SitePermissions.EDIT)  # type: ignore[attr-defined]
        value = body.get("value")
        if not isinstance(value, str):
            raise SiteError("value must be text", 400, "value")
        return await self._change_texts(site_id, caller, lambda texts: {**texts, name: value}, name, "set")

    async def delete_text(self, site_id: str, name: str, caller: SiteCaller, force: bool = False) -> None:
        """``DELETE /sites/{id}/texts/{name}``: removes a text.  A text a page or a part shows is 409 ``text_in_use`` (with ``usedBy``) unless
        ``force``: its last value then stays there as plain text.  Needs ``site:edit``."""
        self.require(caller, SitePermissions.EDIT)  # type: ignore[attr-defined]
        site = await self.require_site(site_id)  # type: ignore[attr-defined]
        if name in (site.get("texts") or {}):
            used = (await self._text_usage(site)).get(name, [])
            if used and not force:
                raise SiteError(f'the text "{name}" is shown by {len(used)} page(s) or part(s); delete it with force=1 to keep its last value as plain text there',
                                409, "name", "text_in_use", {"usedBy": used})
            if used:
                await self._freeze_text(site, name, caller)

        def change(texts: Json) -> Json:
            if name not in texts:
                raise SiteError(f'the site has no text "{name}"', 404, "name", "not_found")
            return {k: x for k, x in texts.items() if k != name}

        await self._change_texts(site_id, caller, change, name, "delete")

    async def _change_texts(self, site_id: str, caller: SiteCaller, change: Any, name: str, action: str) -> Json:
        async with self._lock_site(site_id):  # type: ignore[attr-defined]
            site = await self.require_site(site_id)  # type: ignore[attr-defined]
            texts = change(dict(site.get("texts") or {}))
            errors = validate_site_texts(texts)
            if errors:
                raise SiteError(errors[0]["message"], 400, "name", errors[0]["code"])
            if texts == (site.get("texts") or {}):
                done, changed = site, False
            else:
                done = {**site, "texts": texts, "revision": site["revision"] + 1, "updatedAt": self.iso()}  # type: ignore[attr-defined]
                # a text the live pages do not show changes nothing there: it does not make them out of date (the source the live version was published from says what it shows;
                # a live version without a stored source is taken to show it).  This server does not rebuild by itself, so no rebuild bookkeeping follows.
                live_source = await self.store.get_version_source(site["activeVersionId"]) if site.get("activeVersionId") else None  # type: ignore[attr-defined]
                shown = bool(site.get("activeVersionId")) and (not live_source or has_text_binding(parse_source(live_source), name))
                try:
                    await self.store.save_site(done, create=False, expected_revision=site["revision"], built=not shown)  # type: ignore[attr-defined]
                except RevisionConflictError:
                    raise SiteError("the site was changed by someone else", 409, "revision", "conflict") from None
                await self.audit(f"site.text.{action}", caller, f"site:{site_id}",  # type: ignore[attr-defined]
                                 f'Text "{name}" {"set" if action == "set" else "deleted"}', {"siteId": site_id, "name": name})
                changed = True
        # This server does not render: the texts travel in the bundle of the client, which builds the pages again
        live: Json = {"rebuilt": False}
        if changed and done.get("activeVersionId"):
            live = {"rebuilt": False, "live": False, "reason": "render_on_client"}
        return {"name": name, **({"value": (done.get("texts") or {}).get(name, "")} if action == "set" else {}), "changed": changed, **live}

    async def _freeze_text(self, site: Json, name: str, caller: SiteCaller) -> None:
        """Replaces every binding to the text in the pages and parts with the text's last value, as plain text (a deleted text must not leave empty fields)."""
        value = (site.get("texts") or {}).get(name, "")
        async with self._lock_site(site["id"]):  # type: ignore[attr-defined]
            now = self.iso()  # type: ignore[attr-defined]
            for page in await self.store.list_pages(site["id"]):  # type: ignore[attr-defined]
                if not _has_binding(page["document"], name):
                    continue
                nxt = {**page, "document": _freeze(copy.deepcopy(page["document"]), name, value), "revision": page["revision"] + 1,
                       "updatedAt": now, "updatedBy": actor_name(caller)}
                await self._write_page(nxt, create=False, expected_revision=page["revision"], revision={  # type: ignore[attr-defined]
                    "pageId": page["id"], "revision": nxt["revision"], "snapshot": snapshot_of(nxt), "createdAt": now,
                    "createdBy": actor_name(caller)})
            for part in await self.store.list_parts(site["id"]):  # type: ignore[attr-defined]
                if not _has_binding(part["document"], name):
                    continue
                await self._write_part({**part, "document": _freeze(copy.deepcopy(part["document"]), name, value), "revision": part["revision"] + 1,  # type: ignore[attr-defined]
                                        "updatedAt": now, "updatedBy": actor_name(caller)}, create=False, expected_revision=part["revision"])

    async def set_maintenance(self, site_id: str, body: Any, caller: SiteCaller) -> Json:
        """``POST /sites/{id}/maintenance`` ``{on, message?, retryAfter?}``: puts one site in maintenance (every address of it answers 503 with the message, up to 300
        characters, and ``Retry-After: <retryAfter>``, 1 to 86400 seconds, 300 when not given) or takes it out.  Needs ``site:admin``.  The server-wide maintenance of the admin plugin stays what it is."""
        if not isinstance(body, dict):
            raise SiteError("the body must be a JSON object")
        self.require(caller, SitePermissions.ADMIN)  # type: ignore[attr-defined]
        on = v.boolean(body, "on")
        if on is None:
            raise SiteError("on must be true or false", 400, "on")
        message: Optional[str] = v.text(body, "message", 300) or ""
        retry = body.get("retryAfter")
        if retry is not None and (isinstance(retry, bool) or not isinstance(retry, (int, float)) or retry != int(retry) or not 1 <= retry <= 86400):
            raise SiteError("retryAfter must be a whole number of seconds from 1 to 86400", 400, "retryAfter")
        retry_after = int(retry) if isinstance(retry, (int, float)) and retry != 300 else None
        async with self._lock_site(site_id):  # type: ignore[attr-defined]
            site = await self.require_site(site_id)  # type: ignore[attr-defined]
            nxt = {**site, "maintenance": ({"message": message, **({"retryAfter": retry_after} if retry_after else {})}) if on else None, "revision": site["revision"] + 1, "updatedAt": self.iso()}  # type: ignore[attr-defined]
            try:
                await self.store.save_site(nxt, create=False, expected_revision=site["revision"])  # type: ignore[attr-defined]
            except RevisionConflictError:
                raise SiteError("the site was changed by someone else", 409, "revision", "conflict") from None
            await self.audit("site.site.maintenance", caller, f"site:{site_id}", f"Maintenance {'on' if on else 'off'}",  # type: ignore[attr-defined]
                             {"siteId": site_id, "on": on})
            return {"siteId": site_id, "maintenance": on, "message": message if on else "", "retryAfter": (retry_after or 300) if on else None}
