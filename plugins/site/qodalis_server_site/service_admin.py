"""Administration rules (CHOICES.md, "Administration rules"): the address check, the search of the list of sites, a live root site
and the move of a live site.  A mixin placed before the base so that ``list_sites`` and ``update_site`` are wrapped, not copied."""

from __future__ import annotations

from typing import Any, Optional

from . import inputs as v
from .model import SiteError

Json = dict[str, Any]
#: What the build bakes into its files (every link, the canonical and sitemap addresses): changing it needs a new build.


class SiteAdminMixin:
    def _service(self, name: str) -> Any:
        services = getattr(self.options, "services", None)  # type: ignore[attr-defined]
        return services.get(name) if services is not None and callable(getattr(services, "get", None)) else None

    def error_pages(self) -> Any:
        """The server's ``server.errorPages`` service (Maintenance, the server's pages), or ``None`` without one."""
        return self._service("server.errorPages")

    async def list_sites(self, query: Any) -> Json:
        """``q`` (trimmed, case-insensitive): a part of the name, the path prefix or a host name; ``total`` counts the matches."""
        p = v.page_params(query)
        q = (v.query_string(query, "q") or "").strip().lower()
        every = await self.store.list_sites()  # type: ignore[attr-defined]
        found = [s for s in every if any(q in t.lower() for t in (s["name"], s["pathPrefix"], *s["hosts"]))] if q else every
        page = found[p["skip"]: p["skip"] + p["size"]]
        return {"items": [await self._site_json(s) for s in page], "total": len(found)}  # type: ignore[attr-defined]

    async def find_clash(self, site_id: Optional[str], path_prefix: str, hosts: list[str]) -> Optional[dict]:
        """The site that has the same address, if any: equal prefixes and either no hosts or a shared host."""
        for other in await self.store.list_sites():  # type: ignore[attr-defined]
            if other["id"] == site_id or other["pathPrefix"] != path_prefix:
                continue
            if not other["hosts"] or not hosts or any(h in hosts for h in other["hosts"]):
                return other
        return None

    async def check_site_address(self, body: Any, origin: str) -> Json:
        """Checks an address without saving it, with the readers and the clash test of the save path."""
        if not isinstance(body, dict):
            raise SiteError("the body must be a JSON object")
        site_id = body.get("siteId") if isinstance(body.get("siteId"), str) and body.get("siteId") else None
        if site_id:
            await self.require_site(site_id)  # type: ignore[attr-defined]
        errors: list[Json] = []
        path_prefix = ""
        hosts: list[str] = []

        def attempt(read: Any) -> Any:
            try:
                return read()
            except SiteError as err:
                errors.append({"field": err.field or "pathPrefix", "code": err.code, "message": err.message})
                return None

        path_prefix = attempt(lambda: self._read_prefix(body)) or ""  # type: ignore[attr-defined]
        hosts = attempt(lambda: self._read_hosts(body)) or []  # type: ignore[attr-defined]
        addresses: list[Json] = []
        if not errors:
            clash = await self.find_clash(site_id, path_prefix, hosts)
            if clash:
                errors.append({"field": "pathPrefix", "code": "address_taken",
                               "message": f'the site "{clash["name"]}" already has this address (path prefix and hosts)'})
            policy = self._service("server.hosts")
            origin_host = origin.split("://", 1)[-1]
            for host in hosts or [origin_host]:
                taken = clash if clash and (not clash["hosts"] or not hosts or host in clash["hosts"]) else None
                if taken:
                    state = "taken"
                elif hosts and policy is not None and policy.enforcing and not policy.knows(host):
                    state = "host_not_allowed"
                else:
                    state = "served"
                entry: Json = {"url": f"{'https://' + host if hosts else origin}{path_prefix or '/'}", "host": host, "state": state}
                if taken:
                    entry["takenBy"] = {"id": taken["id"], "name": taken["name"]}
                addresses.append(entry)
        notes: list[str] = []
        root = self._service("server.root")
        if not errors and path_prefix == "" and root is not None and root.redirects_to_console():
            notes.append("console_root_redirect")
        return {"ok": not errors, "addresses": addresses, "errors": errors, "notes": notes}

    async def serves_root(self, scope: Any) -> bool:
        """Whether a live site answers ``GET /`` for this request (its host read as the site middleware reads it)."""
        from .serve import pick_site, request_hostname  # serve imports the service

        return pick_site(await self.routing_table(), request_hostname(scope), "/") is not None  # type: ignore[attr-defined]

    async def update_site(self, site_id: str, body: Any, caller: Any, info: Optional[Json] = None, request_host: Optional[str] = None) -> Json:
        """Moving a live site: this server does not render, so a change this request makes to what the build bakes in (path prefix,
        base URL) of a site that has an active version is saved and answered ``rebuildNeeded: true`` (like every change that feeds the pages; the old version stays served;
        the Console builds again and uploads a version with the note ``Address changed``).  Decided from what the base read inside
        the per-site lock."""
        seen: Json = {}
        result = await super().update_site(site_id, body, caller, seen, request_host)  # type: ignore[misc]
        if info is not None:
            info.update(seen)
        if not seen.get("touched"):
            return result
        # ``rebuildNeeded`` is in every site answer (the counter of changes that feed the pages against the live version)
        result["rebuilt"] = False
        return result
