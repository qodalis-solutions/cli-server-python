"""Terminal commands: ``site`` — ``sites list``, ``pages list|publish|unpublish|rm``, ``parts list|show|rm``, ``publish``, ``versions list|activate``,
``redirects list|add|rm``, ``forms list|submissions``, ``media list|rm``, ``data collections|sets`` and ``export`` (the Node plugin's ``commands.ts``).  Each
subcommand declares the permission it needs; the service checks the finer ones with the caller of the shell user.  Lists take
``--skip`` / ``--take`` and ``--json``.  A server that does not render (always the case in Python) refuses the publishing commands."""

from __future__ import annotations

import json
from typing import Any, Optional

from qodalis_server_abstractions import (
    CliCommandExample,
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliOutput,
    CliProcessCommand,
    ICliCommandProcessor,
    QdPageRequest,
    QdPaging,
    col,
    get_positionals,
    has_qd_permission,
)

from .controller import SITE_PREFIX
from .model import SiteError, SitePermissions
from .service import SiteService
from .service_base import SYSTEM_CALLER, SiteCaller, explorer_caller

__all__ = ["CliSiteCommandProcessor", "terminal_caller"]

STATUS_TONES = {"published": "success", "changed": "info", "draft": "warning", "new": "warning", "read": "muted", "spam": "error"}
CLIENT_RENDER = "this server does not render sites: publish from the Console or with `site-engine publish`"

_JSON = CliCommandParameterDescriptor("json", "Print the result as JSON", False, "boolean")


def terminal_caller() -> SiteCaller:
    """The caller of the terminal command being run: the signed-in user, or (a server without sign-in) one who may do everything."""
    try:
        from qodalis_server import get_qd_caller  # the server package, optional here
    except ImportError:
        return SYSTEM_CALLER
    caller = get_qd_caller()
    if caller is None:
        return SYSTEM_CALLER
    permissions = caller.permissions
    return SiteCaller(name=caller.user_name, user_id=caller.user_id, signed_in=True, can=lambda p: has_qd_permission(permissions, p),
                      explorer=explorer_caller(caller.user_id, caller.user_name, lambda p: has_qd_permission(permissions, p)))


def _flag(command: CliProcessCommand, name: str) -> bool:
    value = (command.args or {}).get(name)
    return value is True or (isinstance(value, str) and value.lower() in ("true", "1", ""))


def _arg(command: CliProcessCommand, name: str) -> Optional[str]:
    """An option's text (``--state draft``), or None when it is missing or empty."""
    value = (command.args or {}).get(name)
    if value is True:
        return "true"
    return value if isinstance(value, str) and value else None


def _js(value: Any) -> str:
    """``String(value)`` as JavaScript prints it (``true``, ``null``)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return "null" if value is None else str(value)


def _fail(out: CliOutput, error: BaseException) -> int:
    out.error(f"Error: {error.message if isinstance(error, SiteError) else error}")
    return 1


class _Sub(CliCommandProcessor):
    value_required = False

    def __init__(self, service: SiteService) -> None:
        self.service = service

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        """Runs ``run``, answering errors as ``Error: ...`` and exit code 1."""
        try:
            return await self.run(command, out) or 0
        except Exception as exc:  # noqa: BLE001 - shown to the user
            return _fail(out, exc)

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:  # pragma: no cover - abstract
        raise NotImplementedError

    @staticmethod
    def one(command: CliProcessCommand, usage: str) -> str:
        ref = (get_positionals(command) or [""])[0]
        if not ref:
            raise SiteError(usage)
        return ref

    @staticmethod
    def paging(command: CliProcessCommand) -> tuple[QdPageRequest, dict[str, str]]:
        page = QdPaging.from_command(command)
        return page, {"page": str(page.skip // page.take + 1), "size": str(page.take)}


def _print_json(out: CliOutput, result: dict[str, Any]) -> int:
    out.text(json.dumps({"items": result["items"], "total": result["total"]}, indent=2, ensure_ascii=False))
    return 0


class _Group(CliCommandProcessor):
    """A command group: the bare group runs its list."""

    value_required = False
    required_permissions: list[str] = []

    def __init__(self, subs: list[ICliCommandProcessor]) -> None:
        self._subs = subs

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return self._subs

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return await self._subs[0].handle_output(command, out)


class _SitesList(_Sub):
    command = "list"
    description = "Lists the sites: address, pages and whether a version is live"
    required_permissions = [SitePermissions.READ]
    parameters = [_JSON, *QdPaging.parameters()]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        page, query = self.paging(command)
        result = await self.service.list_sites(query)
        if _flag(command, "json"):
            return _print_json(out, result)
        items = result["items"]
        if not items:
            out.info("No sites.")
            return 0
        out.table(
            [[s["id"], s["name"], s["url"], ", ".join(s["hosts"]), s["pageCount"], "live" if s["activeVersionId"] else "not published"] for s in items],
            [col.code("Id"), col.text("Name"), col.text("Address"), col.text("Hosts"), col.number("Pages"), col.text("State")],
            page=page, total=result["total"], row_command=[f"site pages list {s['id']}" for s in items],
        )
        return 0


class _SitesGroup(_Group):
    command = "sites"
    description = "Sites: list"


class _PagesList(_Sub):
    command = "list"
    description = "Lists the pages of a site in tree order: path, state and layout"
    required_permissions = [SitePermissions.READ]
    parameters = [CliCommandParameterDescriptor("state", "draft, published or changed", False, "string"), _JSON, *QdPaging.parameters()]
    examples = [CliCommandExample("site pages list 01H... --state changed", "Pages with unpublished changes")]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        site_id = self.one(command, "name the site: site pages list <site>")
        page, query = self.paging(command)
        state = _arg(command, "state")
        result = await self.service.list_pages(site_id, {**query, **({"state": state} if state else {})})
        if _flag(command, "json"):
            return _print_json(out, result)
        items = result["items"]
        if not items:
            out.info("No pages.")
            return 0
        out.table(
            [[p["id"], p["path"], p["title"], p["layout"], p["state"], p["updatedAt"]] for p in items],
            [col.code("Id"), col.code("Path"), col.text("Title"), col.text("Layout"), col.status("State", STATUS_TONES), col.datetime("Updated")],
            page=page, total=result["total"],
        )
        return 0


class _PagesPublish(_Sub):
    """``site pages publish|unpublish <page>...``: one publish per site (the pages' sites)."""

    required_permissions = [SitePermissions.PUBLISH]
    command = ""

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        ids = get_positionals(command)
        if not ids:
            raise SiteError(f"name the pages: site pages {self.command} <page>...")
        if self.service.render != "server":
            raise SiteError(CLIENT_RENDER)
        by_site: dict[str, list[str]] = {}
        for page_id in ids:
            page = await self.service.get_page(page_id)
            by_site.setdefault(page["siteId"], []).append(page_id)
        for site_id, page_ids in by_site.items():
            version = await self.service.publish(
                site_id, {"publish": page_ids} if self.command == "publish" else {"unpublish": page_ids}, terminal_caller())
            out.success(f"{'Published' if self.command == 'publish' else 'Unpublished'} {len(page_ids)} page(s): version {version['number']} is live.")
        return 0


class _PagesPublishNow(_PagesPublish):
    command = "publish"
    description = "Publishes pages at their current revision (the whole site is built again)"


class _PagesUnpublish(_PagesPublish):
    command = "unpublish"
    description = "Takes pages off the site (they become drafts)"


class _PagesRm(_Sub):
    command = "rm"
    description = "Deletes pages (a published page must be unpublished first)"
    required_permissions = [SitePermissions.EDIT]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        ids = get_positionals(command)
        if not ids:
            raise SiteError("name the pages: site pages rm <page>...")
        for page_id in ids:
            await self.service.delete_page(page_id, terminal_caller())
        out.success(f"Deleted {len(ids)} page(s).")
        return 0


class _PagesGroup(_Group):
    command = "pages"
    description = "Pages: list, publish, unpublish, rm"


class _PartsList(_Sub):
    command = "list"
    description = "Lists the parts of a site: headers, footers, shared sections, snippets and templates"
    required_permissions = [SitePermissions.READ]
    parameters = [CliCommandParameterDescriptor("kind", "header, footer, shared, snippet or template", False, "string"),
                  CliCommandParameterDescriptor("q", "Part of the name", False, "string"), _JSON, *QdPaging.parameters()]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        site_id = self.one(command, "name the site: site parts list <site>")
        page, query = self.paging(command)
        kind, q = _arg(command, "kind"), _arg(command, "q")
        result = await self.service.list_parts(site_id, {**query, **({"kind": kind} if kind else {}), **({"q": q} if q else {})})
        if _flag(command, "json"):
            return _print_json(out, result)
        items = result["items"]
        if not items:
            out.info("No parts.")
            return 0
        out.table(
            [[p["id"], p["kind"], p["name"], p["revision"], p["updatedAt"]] for p in items],
            [col.code("Id"), col.text("Kind"), col.text("Name"), col.number("Revision"), col.datetime("Updated")],
            page=page, total=result["total"], row_command=[f"site parts show {p['id']}" for p in items],
        )
        return 0


class _PartsShow(_Sub):
    command = "show"
    description = "Shows a part with its document and where it is used"
    required_permissions = [SitePermissions.READ]
    parameters = [_JSON]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        part_id = self.one(command, "name the part: site parts show <part>")
        part = await self.service.get_part(part_id)
        usage = await self.service.part_usage(part_id)
        if _flag(command, "json"):
            out.text(json.dumps({**part, "usage": usage}, indent=2, ensure_ascii=False))
            return 0
        out.text(f"{part['name']} ({part['kind']}), revision {part['revision']}, {part['updatedAt']}")
        used = ([f"site {f}" for f in usage["siteFields"]] + [f"page {p['path']} ({', '.join(p['uses'])})" for p in usage["pages"]]
                + [f"part {p['name']}" for p in usage["parts"]])
        out.text(f"Used by: {'; '.join(used) or 'nothing'}")
        out.text(json.dumps(part["document"], indent=2, ensure_ascii=False))
        return 0


class _PartsRm(_Sub):
    command = "rm"
    description = "Deletes parts (a part that is used cannot be deleted)"
    required_permissions = [SitePermissions.EDIT]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        ids = get_positionals(command)
        if not ids:
            raise SiteError("name the parts: site parts rm <part>...")
        for part_id in ids:
            await self.service.delete_part(part_id, terminal_caller())
        out.success(f"Deleted {len(ids)} part(s).")
        return 0


class _PartsGroup(_Group):
    command = "parts"
    description = "Parts (headers, footers, shared sections, snippets, templates): list, show, rm"


class _Publish(_Sub):
    command = "publish"
    description = "Publishes the site again (a new version with the current menus, theme and uploads)"
    required_permissions = [SitePermissions.PUBLISH]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        site_id = self.one(command, "name the site: site publish <site>")
        if self.service.render != "server":
            raise SiteError(CLIENT_RENDER)
        version = await self.service.publish(site_id, {}, terminal_caller())
        out.success(f"Version {version['number']} is live ({version['fileCount']} files).")
        return 0


class _VersionsList(_Sub):
    command = "list"
    description = "Lists the versions of a site, newest first; the live one is marked"
    required_permissions = [SitePermissions.READ]
    parameters = [_JSON, *QdPaging.parameters()]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        site_id = self.one(command, "name the site: site versions list <site>")
        page, query = self.paging(command)
        result = await self.service.list_versions(site_id, query)
        if _flag(command, "json"):
            return _print_json(out, result)
        items = result["items"]
        if not items:
            out.info("No versions.")
            return 0
        out.table(
            [[x["id"], x["number"], "live" if x["active"] else "", x["fileCount"], x["createdAt"], x["note"]] for x in items],
            [col.code("Id"), col.number("Number"), col.text("Live"), col.number("Files"), col.datetime("Created"), col.text("Note")],
            page=page, total=result["total"],
        )
        return 0


class _VersionsActivate(_Sub):
    command = "activate"
    description = "Makes a version the live one (a rollback)"
    required_permissions = [SitePermissions.PUBLISH]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        version = await self.service.activate_version(self.one(command, "name the version: site versions activate <version>"), terminal_caller())
        out.success(f"Version {version['number']} is live.")
        return 0


class _VersionsGroup(_Group):
    command = "versions"
    description = "Site versions: list, activate"


class _RedirectsList(_Sub):
    command = "list"
    description = "Lists the redirects of a site"
    required_permissions = [SitePermissions.READ]
    parameters = [_JSON, *QdPaging.parameters()]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        site_id = self.one(command, "name the site: site redirects list <site>")
        page, query = self.paging(command)
        result = await self.service.list_redirects(site_id, query)
        if _flag(command, "json"):
            return _print_json(out, result)
        items = result["items"]
        if not items:
            out.info("No redirects.")
            return 0
        out.table(
            [[r["id"], r["fromPath"], r["toPath"], "automatic" if r["auto"] else "manual"] for r in items],
            [col.code("Id"), col.code("From"), col.code("To"), col.text("Kind")],
            page=page, total=result["total"],
        )
        return 0


class _RedirectsAdd(_Sub):
    command = "add"
    description = "Adds a redirect: site redirects add <site> <from> <to>"
    required_permissions = [SitePermissions.PUBLISH]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        words = get_positionals(command)
        if len(words) < 3 or not (words[0] and words[1] and words[2]):
            raise SiteError("usage: site redirects add <site> <from> <to>")
        site_id, from_path, to_path = words[:3]
        r = await self.service.create_redirect(site_id, {"fromPath": from_path, "toPath": to_path}, terminal_caller())
        out.success(f"Redirect {r['fromPath']} -> {r['toPath']} added ({r['id']}).")
        return 0


class _RedirectsRm(_Sub):
    command = "rm"
    description = "Deletes a redirect"
    required_permissions = [SitePermissions.PUBLISH]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        await self.service.delete_redirect(self.one(command, "name the redirect: site redirects rm <id>"), terminal_caller())
        out.success("Redirect deleted.")
        return 0


class _RedirectsGroup(_Group):
    command = "redirects"
    description = "Redirects: list, add, rm"


class _FormsList(_Sub):
    command = "list"
    description = "Lists the forms of a site with their submission counts"
    required_permissions = [SitePermissions.READ]
    parameters = [_JSON, *QdPaging.parameters()]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        site_id = self.one(command, "name the site: site forms list <site>")
        page, query = self.paging(command)
        result = await self.service.list_forms(site_id, query)
        if _flag(command, "json"):
            return _print_json(out, result)
        items = result["items"]
        if not items:
            out.info("No forms.")
            return 0
        out.table(
            [[f["id"], f["name"], len(f["fields"]), f["submissionCount"], f["newCount"]] for f in items],
            [col.code("Id"), col.text("Name"), col.number("Fields"), col.number("Submissions"), col.number("New")],
            page=page, total=result["total"], row_command=[f"site forms submissions {f['id']}" for f in items],
        )
        return 0


class _FormsSubmissions(_Sub):
    command = "submissions"
    description = "Lists the submissions of a form, newest first"
    required_permissions = [SitePermissions.FORMS]
    parameters = [CliCommandParameterDescriptor("status", "new, read or spam", False, "string"), _JSON, *QdPaging.parameters()]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        form_id = self.one(command, "name the form: site forms submissions <form>")
        page, query = self.paging(command)
        status = _arg(command, "status")
        result = await self.service.list_submissions(form_id, {**query, **({"status": status} if status else {})}, terminal_caller())
        if _flag(command, "json"):
            return _print_json(out, result)
        items = result["items"]
        if not items:
            out.info("No submissions.")
            return 0
        out.table(
            [[s["id"], s["createdAt"], s["status"], s["pagePath"], "; ".join(f"{k}={_js(x)}" for k, x in s["data"].items())[:120]] for s in items],
            [col.code("Id"), col.datetime("Received"), col.status("Status", STATUS_TONES), col.code("Page"), col.text("Data")],
            page=page, total=result["total"],
        )
        return 0


class _FormsGroup(_Group):
    command = "forms"
    description = "Forms: list, submissions"


class _MediaList(_Sub):
    command = "list"
    description = "Lists the files of Files a site links to"
    required_permissions = [SitePermissions.READ]
    parameters = [CliCommandParameterDescriptor("q", "Text in the file name or the alt text", False, "string"), _JSON, *QdPaging.parameters()]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        site_id = self.one(command, "name the site: site media list <site>")
        page, query = self.paging(command)
        q = _arg(command, "q")
        result = await self.service.list_media(site_id, {**query, **({"q": q} if q else {})})
        if _flag(command, "json"):
            return _print_json(out, result)
        items = result["items"]
        if not items:
            out.info("No linked files.")
            return 0
        out.table(
            [[m["id"], m["path"], m["mime"], m["size"], m["status"], m["alt"]] for m in items],
            [col.code("Id"), col.text("Path"), col.text("Type"), col.number("Bytes"), col.text("Status"), col.text("Alt")],
            page=page, total=result["total"],
        )
        return 0


class _MediaRm(_Sub):
    command = "rm"
    description = "Unlinks files from the site (the files stay; refused while a page or the site uses them)"
    required_permissions = [SitePermissions.EDIT]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        ids = get_positionals(command)
        if not ids:
            raise SiteError("name the links: site media rm <id>...")
        for media_id in ids:
            await self.service.delete_media(media_id, terminal_caller())
        out.success(f"Unlinked {len(ids)} file(s).")
        return 0


class _MediaGroup(_Group):
    command = "media"
    description = "Linked files: list, rm"


class _DataCollections(_Sub):
    command = "collections"
    description = "Lists the collections the server offers a site, and whether the site may use them: site data collections <site>"
    required_permissions = [SitePermissions.READ]
    parameters = [_JSON, *QdPaging.parameters()]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        site_id = self.one(command, "name the site: site data collections <site>")
        page, query = self.paging(command)
        result = await self.service.list_collections(site_id, query, terminal_caller())
        if _flag(command, "json"):
            return _print_json(out, result)
        items = result["items"]
        if not items:
            out.info("No collections.")
            return 0
        out.table(
            [[c["id"], c["label"], c["keyField"] or "", ", ".join(f["name"] for f in c["fields"]), "yes" if c["allowed"] else "no"] for c in items],
            [col.code("Collection"), col.text("Label"), col.text("Key"), col.text("Fields"), col.text("Allowed")],
            page=page, total=result["total"],
        )
        return 0


class _DataSets(_Sub):
    command = "sets"
    description = "Lists the data sets (collections made of a query of the data explorer): site data sets"
    required_permissions = [SitePermissions.ADMIN]
    parameters = [_JSON, *QdPaging.parameters()]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        page, query = self.paging(command)
        result = await self.service.list_datasets(query, terminal_caller())
        if _flag(command, "json"):
            return _print_json(out, result)
        items = result["items"]
        if not items:
            out.info("No data sets.")
            return 0
        out.table(
            [[d["id"], d["name"], d["source"], d["keyField"] or "", str(len(d["fields"]))] for d in items],
            [col.code("Id"), col.text("Name"), col.text("Source"), col.text("Key"), col.text("Fields")],
            page=page, total=result["total"],
        )
        return 0


class _DataGroup(_Group):
    command = "data"
    description = "Dynamic data: collections of a site, data sets"


class _Export(_Sub):
    command = "export"
    description = "Prints the address that downloads the live version of a site as a zip"
    required_permissions = [SitePermissions.ADMIN]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> Optional[int]:
        site = await self.service.get_site(self.one(command, "name the site: site export <site>"))
        if not site["activeVersionId"]:
            raise SiteError("the site has no live version yet")
        out.text(f"{SITE_PREFIX}/versions/{site['activeVersionId']}/export")
        return 0


class CliSiteCommandProcessor(CliCommandProcessor):
    """``site``: ``sites list``, ``pages list|publish|unpublish|rm``, ``parts list|show|rm``, ``publish``, ``versions list|activate``, ``redirects list|add|rm``,
    ``forms list|submissions``, ``media list|rm``, ``data collections|sets``, ``export``."""

    command = "site"
    description = "Site builder: sites, pages, publishing, versions, redirects, forms and uploads"
    module = "site"
    icon = "🌐"
    value_required = False
    required_permissions: list[str] = []

    def __init__(self, service: SiteService) -> None:
        self._sites = _SitesGroup([_SitesList(service)])
        self._processors: list[ICliCommandProcessor] = [
            self._sites,
            _PagesGroup([
                _PagesList(service),
                _PagesPublishNow(service),
                _PagesUnpublish(service),
                _PagesRm(service),
            ]),
            _PartsGroup([_PartsList(service), _PartsShow(service), _PartsRm(service)]),
            _Publish(service),
            _VersionsGroup([_VersionsList(service), _VersionsActivate(service)]),
            _RedirectsGroup([_RedirectsList(service), _RedirectsAdd(service), _RedirectsRm(service)]),
            _FormsGroup([_FormsList(service), _FormsSubmissions(service)]),
            _MediaGroup([_MediaList(service), _MediaRm(service)]),
            _DataGroup([_DataCollections(service), _DataSets(service)]),
            _Export(service),
        ]

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return self._processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        return await self._sites.handle_output(command, out)
