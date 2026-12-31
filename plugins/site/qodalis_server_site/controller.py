"""The admin API — ``/api/v1/qd/site`` (CLI authentication).  A protected server's route permissions need ``site:read``
for every route (reads and writes alike); the service then checks the finer permission of each action."""

from __future__ import annotations

import re
from typing import Any, Optional

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from qodalis_server.utils.body_limit import RequestBodyTooLarge, read_capped

from .http import VERSIONS_LIMIT, caller_of, guarded, json_body
from .serve import request_hosts
from .model import SiteError, SitePermissions
from .service import SiteService
from .themes import MAX_THEME_UPLOAD_BYTES

SITE_PREFIX = "/api/v1/qd/site"

SITE_PERMISSION_ENTRIES = [
    {"name": SitePermissions.READ, "description": "See sites, pages, menus, forms, media, versions and redirects (not submissions); open the Site page of the Console", "group": "Site"},
    {"name": SitePermissions.EDIT, "description": "Create, edit, move and delete pages, restore revisions; edit menus and form definitions; upload and delete media", "group": "Site"},
    {"name": SitePermissions.PUBLISH, "description": "Publish and unpublish pages, activate versions, manage redirects", "group": "Site"},
    {"name": SitePermissions.DESIGN, "description": "Change a site's name, texts, logo, favicon, header and footer menus and theme", "group": "Site"},
    {"name": SitePermissions.FORMS, "description": "Read, mark, delete and export form submissions", "group": "Site"},
    {"name": SitePermissions.ADMIN, "description": "Create and delete sites, set their address, delete versions, export a version", "group": "Site"},
    {"name": SitePermissions.SCRIPTS, "description": "Add, change and remove the scripts of a site (analytics, widgets, its own code) and the consent banner texts: they run in every visitor's browser", "group": "Site"},
    {"name": SitePermissions.THEMES, "description": "Install, upload, update, download and remove themes (a theme can run its own scripts on the pages of a site)", "group": "Site"},
]


def _revision_number(value: str) -> int:
    if not re.fullmatch(r"\d+", value, re.ASCII):
        raise SiteError("revision must be a whole number", 400, "revision")
    return int(value)


def _flag(request: Request, name: str) -> bool:
    """A query flag: ``1`` or ``true`` (any case); a repeated parameter is its values joined with a comma, so it is not a flag."""
    return ",".join(request.query_params.getlist(name)).lower() in ("1", "true")


def _same_tag(header: str, etag: str) -> bool:
    return any(re.sub(r"^W/", "", t.strip()) == etag for t in header.split(","))


def not_found() -> JSONResponse:
    return JSONResponse({"error": "not found", "code": "not_found"}, status_code=404)


async def _read_upload(request: Request, service: SiteService, max_bytes: Optional[int] = None) -> tuple[Optional[dict], dict]:
    """The multipart upload: ``(file, fields)`` with ``file = {buffer, originalname}`` or None (one file, at most 10 fields).  ``max_bytes``: the
    largest file (default: the site plugin's upload limit)."""
    from starlette.requests import Request as StarletteRequest

    biggest = service.max_upload_bytes if max_bytes is None else max_bytes
    limit = biggest + 1024 * 1024
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > limit:
        raise SiteError("the file is too large", 413, "file", "too_large")
    if "multipart/form-data" not in request.headers.get("content-type", "").lower():
        return None, {}
    try:
        raw = await read_capped(request, limit)
    except RequestBodyTooLarge:
        raise SiteError("the file is too large", 413, "file", "too_large") from None
    sent = False

    async def receive() -> dict:
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": raw, "more_body": False}

    try:
        form = await StarletteRequest(request.scope, receive).form()
    except Exception as err:  # noqa: BLE001
        raise SiteError(f"the upload is not valid: {err}", 400, None, "invalid") from None
    file: Optional[dict] = None
    fields: dict[str, Any] = {}
    for key, value in form.multi_items():
        if hasattr(value, "filename") and hasattr(value, "read"):
            if key != "file" or file is not None:
                raise SiteError("the upload is not valid: unexpected file", 400, key, "invalid")
            data = await value.read()
            if len(data) > biggest:
                raise SiteError("the file is too large", 413, "file", "too_large")
            file = {"buffer": data, "originalname": value.filename or ""}
        else:
            fields[key] = value
    if len(fields) > 10:
        raise SiteError("the upload is not valid: too many fields", 400, None, "invalid")
    return file, fields


def create_site_router(service: SiteService) -> APIRouter:
    router = APIRouter()

    def ok(value: Any, status: int = 200) -> JSONResponse:
        return JSONResponse(value, status_code=status)

    def no_content() -> Response:
        return Response(status_code=204)

    def q(request: Request) -> Any:
        return request.query_params

    # A build upload is larger than any other body
    @router.post("/sites/{site_id}/versions")
    @guarded
    async def create_version(site_id: str, request: Request) -> Any:
        caller = caller_of(request)
        service.require(caller, SitePermissions.PUBLISH)  # before the (up to 26 MB) body is read
        return ok(await service.create_version(site_id, await json_body(request, VERSIONS_LIMIT), caller), 201)

    @router.get("/info")
    @guarded
    async def info() -> Any:
        return ok(service.info())

    @router.get("/catalog")
    @guarded
    async def catalog(request: Request) -> Any:
        site = request.query_params.get("site")
        return ok(await service.catalog_of_site(site) if site else service.catalog())

    @router.get("/stats")
    @guarded
    async def stats() -> Any:
        return ok(await service.stats())

    # Sites
    @router.get("/sites")
    @guarded
    async def list_sites(request: Request) -> Any:
        return ok(await service.list_sites(q(request)))

    @router.post("/sites")
    @guarded
    async def create_site(request: Request) -> Any:
        return ok(await service.create_site(await json_body(request), caller_of(request), request_hosts(request.scope)), 201)

    # Registered before ``/sites/{site_id}``: the check saves nothing and needs no more than the permission to read
    @router.post("/sites/address-check")
    @guarded
    async def check_address(request: Request) -> Any:
        origin = f"{request.url.scheme}://{request.headers.get('host') or 'localhost'}"
        return ok(await service.check_site_address(await json_body(request), origin))

    @router.get("/sites/{site_id}")
    @guarded
    async def get_site(site_id: str) -> Any:
        return ok(await service.get_site(site_id))

    @router.put("/sites/{site_id}")
    @guarded
    async def update_site(site_id: str, request: Request) -> Any:
        return ok(await service.update_site(site_id, await json_body(request), caller_of(request), request_host=request_hosts(request.scope)))

    @router.delete("/sites/{site_id}")
    @guarded
    async def delete_site(site_id: str, request: Request) -> Any:
        # 204, or 200 with how many flows scoped to the site were disabled (only when there were some)
        disabled = await service.delete_site(site_id, caller_of(request))
        return ok({"disabledFlows": disabled}) if disabled > 0 else no_content()

    # The theme of a site: apply (or take back with `restore`), add its pages and sections, suggest menus, export the site as a theme.  The preview is the Console's
    @router.post("/sites/{site_id}/theme")
    @guarded
    async def apply_theme(site_id: str, request: Request) -> Any:
        return ok(await service.apply_theme(site_id, await json_body(request), caller_of(request)))

    @router.post("/sites/{site_id}/theme/add")
    @guarded
    async def add_from_theme(site_id: str, request: Request) -> Any:
        return ok(await service.add_from_theme(site_id, await json_body(request), caller_of(request)), 201)

    @router.post("/sites/{site_id}/theme/export")
    @guarded
    async def export_theme(site_id: str, request: Request) -> Any:
        caller = caller_of(request)
        # 403 before the body is read or checked
        service.require(caller, SitePermissions.DESIGN)
        service.require(caller, SitePermissions.THEMES)
        theme, created = await service.export_theme(site_id, await json_body(request), caller)
        return ok(theme, 201 if created else 200)

    @router.post("/sites/{site_id}/preview")
    @guarded
    async def preview_page(site_id: str, request: Request) -> Any:
        return ok(await service.preview_page(site_id, await json_body(request), caller_of(request)))

    @router.get("/sites/{site_id}/theme/suggest")
    @guarded
    async def theme_suggest(site_id: str, request: Request) -> Any:
        return ok(await service.theme_suggest(site_id, caller_of(request)))

    # Pages and revisions
    @router.get("/sites/{site_id}/pages")
    @guarded
    async def list_pages(site_id: str, request: Request) -> Any:
        return ok(await service.list_pages(site_id, q(request)))

    @router.post("/sites/{site_id}/pages")
    @guarded
    async def create_page(site_id: str, request: Request) -> Any:
        return ok(await service.create_page(site_id, await json_body(request), caller_of(request)), 201)

    @router.get("/pages/{page_id}")
    @guarded
    async def get_page(page_id: str) -> Any:
        return ok(await service.get_page(page_id))

    @router.put("/pages/{page_id}")
    @guarded
    async def update_page(page_id: str, request: Request) -> Any:
        return ok(await service.update_page(page_id, await json_body(request), caller_of(request)))

    @router.delete("/pages/{page_id}")
    @guarded
    async def delete_page(page_id: str, request: Request) -> Any:
        await service.delete_page(page_id, caller_of(request))
        return no_content()

    @router.post("/pages/{page_id}/move")
    @guarded
    async def move_page(page_id: str, request: Request) -> Any:
        return ok(await service.move_page(page_id, await json_body(request), caller_of(request)))

    @router.post("/pages/{page_id}/duplicate")
    @guarded
    async def duplicate_page(page_id: str, request: Request) -> Any:
        return ok(await service.duplicate_page(page_id, caller_of(request)), 201)

    @router.get("/pages/{page_id}/revisions")
    @guarded
    async def list_revisions(page_id: str, request: Request) -> Any:
        return ok(await service.list_revisions(page_id, q(request)))

    @router.get("/pages/{page_id}/revisions/{rev}")
    @guarded
    async def get_revision(page_id: str, rev: str) -> Any:
        return ok(await service.get_revision(page_id, _revision_number(rev)))

    @router.post("/pages/{page_id}/revisions/{rev}/restore")
    @guarded
    async def restore_revision(page_id: str, rev: str, request: Request) -> Any:
        return ok(await service.restore_revision(page_id, _revision_number(rev), caller_of(request)))

    # Publishing and versions
    @router.post("/sites/{site_id}/bundle")
    @guarded
    async def bundle(site_id: str, request: Request) -> Any:
        return ok(await service.bundle(site_id, await json_body(request), caller_of(request)))

    @router.post("/sites/{site_id}/publish")
    @guarded
    async def publish(site_id: str, request: Request) -> Any:
        return ok(await service.publish(site_id, await json_body(request), caller_of(request)), 201)

    @router.get("/sites/{site_id}/versions")
    @guarded
    async def list_versions(site_id: str, request: Request) -> Any:
        return ok(await service.list_versions(site_id, q(request)))

    @router.get("/versions/{version_id}")
    @guarded
    async def get_version(version_id: str) -> Any:
        return ok(await service.get_version(version_id))

    @router.delete("/versions/{version_id}")
    @guarded
    async def delete_version(version_id: str, request: Request) -> Any:
        await service.delete_version(version_id, caller_of(request))
        return no_content()

    @router.post("/versions/{version_id}/activate")
    @guarded
    async def activate_version(version_id: str, request: Request) -> Any:
        return ok(await service.activate_version(version_id, caller_of(request)))

    @router.get("/versions/{version_id}/export")
    @guarded
    async def export_version(version_id: str, request: Request) -> Any:
        found = await service.export_version(version_id, caller_of(request))
        file_name, data = found["fileName"], found["bytes"]
        return Response(content=data, status_code=200, media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="{file_name}"', "Content-Length": str(len(data))})

    # Menus
    @router.get("/sites/{site_id}/menus")
    @guarded
    async def list_menus(site_id: str, request: Request) -> Any:
        return ok(await service.list_menus(site_id, q(request)))

    @router.post("/sites/{site_id}/menus")
    @guarded
    async def create_menu(site_id: str, request: Request) -> Any:
        return ok(await service.create_menu(site_id, await json_body(request), caller_of(request)), 201)

    @router.get("/menus/{menu_id}")
    @guarded
    async def get_menu(menu_id: str) -> Any:
        return ok(await service.get_menu(menu_id))

    @router.put("/menus/{menu_id}")
    @guarded
    async def update_menu(menu_id: str, request: Request) -> Any:
        return ok(await service.update_menu(menu_id, await json_body(request), caller_of(request)))

    @router.delete("/menus/{menu_id}")
    @guarded
    async def delete_menu(menu_id: str, request: Request) -> Any:
        await service.delete_menu(menu_id, caller_of(request))
        return no_content()

    # Parts: headers, footers, shared sections, snippets and templates
    @router.get("/sites/{site_id}/parts")
    @guarded
    async def list_parts(site_id: str, request: Request) -> Any:
        return ok(await service.list_parts(site_id, q(request)))

    @router.post("/sites/{site_id}/parts")
    @guarded
    async def create_part(site_id: str, request: Request) -> Any:
        return ok(await service.create_part(site_id, await json_body(request), caller_of(request)), 201)

    @router.get("/parts/{part_id}")
    @guarded
    async def get_part(part_id: str) -> Any:
        return ok(await service.get_part(part_id))

    @router.put("/parts/{part_id}")
    @guarded
    async def update_part(part_id: str, request: Request) -> Any:
        return ok(await service.update_part(part_id, await json_body(request), caller_of(request)))

    @router.post("/parts/{part_id}/duplicate")
    @guarded
    async def duplicate_part(part_id: str, request: Request) -> Any:
        return ok(await service.duplicate_part(part_id, caller_of(request)), 201)

    @router.get("/parts/{part_id}/usage")
    @guarded
    async def part_usage(part_id: str) -> Any:
        return ok(await service.part_usage(part_id))

    @router.delete("/parts/{part_id}")
    @guarded
    async def delete_part(part_id: str, request: Request) -> Any:
        await service.delete_part(part_id, caller_of(request))
        return no_content()

    # Dynamic data: what a site may show, a preview of its rows, and the data sets (query-backed collections)
    @router.get("/sites/{site_id}/data/collections")
    @guarded
    async def list_collections(site_id: str, request: Request) -> Any:
        return ok(await service.list_collections(site_id, q(request), caller_of(request)))

    @router.post("/sites/{site_id}/data/rows")
    @guarded
    async def sample_rows(site_id: str, request: Request) -> Any:
        return ok(await service.sample_rows(site_id, await json_body(request), caller_of(request)))

    @router.get("/datasets")
    @guarded
    async def list_datasets(request: Request) -> Any:
        return ok(await service.list_datasets(q(request), caller_of(request)))

    @router.post("/datasets")
    @guarded
    async def create_dataset(request: Request) -> Any:
        return ok(await service.create_dataset(await json_body(request), caller_of(request)), 201)

    @router.post("/datasets/test")
    @guarded
    async def test_dataset(request: Request) -> Any:
        return ok(await service.test_dataset(await json_body(request), caller_of(request)))

    @router.get("/datasets/{dataset_id}")
    @guarded
    async def get_dataset(dataset_id: str, request: Request) -> Any:
        return ok(await service.get_dataset(dataset_id, caller_of(request)))

    @router.put("/datasets/{dataset_id}")
    @guarded
    async def update_dataset(dataset_id: str, request: Request) -> Any:
        return ok(await service.update_dataset(dataset_id, await json_body(request), caller_of(request)))

    @router.delete("/datasets/{dataset_id}")
    @guarded
    async def delete_dataset(dataset_id: str, request: Request) -> Any:
        await service.delete_dataset(dataset_id, caller_of(request))
        return no_content()

    # Forms and submissions
    @router.get("/sites/{site_id}/forms")
    @guarded
    async def list_forms(site_id: str, request: Request) -> Any:
        return ok(await service.list_forms(site_id, q(request)))

    @router.post("/sites/{site_id}/forms")
    @guarded
    async def create_form(site_id: str, request: Request) -> Any:
        return ok(await service.create_form(site_id, await json_body(request), caller_of(request)), 201)

    @router.get("/forms/{form_id}")
    @guarded
    async def get_form(form_id: str) -> Any:
        return ok(await service.get_form(form_id))

    @router.put("/forms/{form_id}")
    @guarded
    async def update_form(form_id: str, request: Request) -> Any:
        return ok(await service.update_form(form_id, await json_body(request), caller_of(request)))

    @router.delete("/forms/{form_id}")
    @guarded
    async def delete_form(form_id: str, request: Request) -> Any:
        await service.delete_form(form_id, caller_of(request))
        return no_content()

    @router.get("/forms/{form_id}/submissions/export")
    @guarded
    async def export_submissions(form_id: str, request: Request) -> Any:
        chunks = await service.export_submissions_stream(form_id, caller_of(request))  # the permission and the form are checked before the first byte

        async def encoded() -> Any:
            async for chunk in chunks:
                yield chunk.encode("utf-8")

        return StreamingResponse(encoded(), status_code=200, media_type="text/csv; charset=utf-8",
                                 headers={"Content-Disposition": f'attachment; filename="submissions-{form_id}.csv"'})

    @router.get("/forms/{form_id}/submissions")
    @guarded
    async def list_submissions(form_id: str, request: Request) -> Any:
        return ok(await service.list_submissions(form_id, q(request), caller_of(request)))

    @router.post("/sites/{site_id}/forms/{form_id}/submissions/status")
    @guarded
    async def set_submissions_status(site_id: str, form_id: str, request: Request) -> Any:
        return ok(await service.set_submissions_status(site_id, form_id, await json_body(request), caller_of(request)))

    # Buttons that start a flow: recipes, actions, what the site does
    @router.get("/action-recipes")
    @guarded
    async def action_recipes(request: Request) -> Any:
        return ok(service.actions.recipes(caller_of(request)))

    @router.get("/sites/{site_id}/actions")
    @guarded
    async def list_actions(site_id: str, request: Request) -> Any:
        return ok(await service.actions.list(site_id, q(request), caller_of(request)))

    @router.post("/sites/{site_id}/actions")
    @guarded
    async def create_action(site_id: str, request: Request) -> Any:
        return ok(await service.actions.create(site_id, await json_body(request), caller_of(request)), 201)

    @router.post("/sites/{site_id}/actions/from-recipe")
    @guarded
    async def action_from_recipe(site_id: str, request: Request) -> Any:
        return ok(await service.actions.from_recipe(site_id, await json_body(request), caller_of(request)), 201)

    @router.get("/sites/{site_id}/actions/{action_id}")
    @guarded
    async def get_action(site_id: str, action_id: str, request: Request) -> Any:
        return ok(await service.actions.get(site_id, action_id, caller_of(request)))

    @router.put("/sites/{site_id}/actions/{action_id}")
    @guarded
    async def put_action(site_id: str, action_id: str, request: Request) -> Any:
        return ok(await service.actions.put(site_id, action_id, await json_body(request), caller_of(request)))

    @router.delete("/sites/{site_id}/actions/{action_id}")
    @guarded
    async def delete_action(site_id: str, action_id: str, request: Request) -> Any:
        await service.actions.remove(site_id, action_id, q(request), caller_of(request))
        return no_content()

    @router.put("/sites/{site_id}/actions/{action_id}/enabled")
    @guarded
    async def set_action_enabled(site_id: str, action_id: str, request: Request) -> Any:
        return ok(await service.actions.set_enabled(site_id, action_id, await json_body(request), caller_of(request)))

    @router.put("/sites/{site_id}/actions/{action_id}/recipe")
    @guarded
    async def edit_action_recipe(site_id: str, action_id: str, request: Request) -> Any:
        return ok(await service.actions.edit_recipe(site_id, action_id, await json_body(request), caller_of(request)))

    @router.post("/sites/{site_id}/actions/{action_id}/test")
    @guarded
    async def test_action(site_id: str, action_id: str, request: Request) -> Any:
        return ok(await service.actions.test(site_id, action_id, caller_of(request)))

    @router.get("/sites/{site_id}/actions/{action_id}/usage")
    @guarded
    async def action_usage(site_id: str, action_id: str, request: Request) -> Any:
        return ok(await service.actions.usage(site_id, action_id, caller_of(request)))

    @router.get("/sites/{site_id}/automations")
    @guarded
    async def list_automations(site_id: str, request: Request) -> Any:
        return ok(await service.actions.automations(site_id, q(request), caller_of(request)))

    @router.put("/sites/{site_id}/automations/{automation_id}/recipe")
    @guarded
    async def edit_automation_recipe(site_id: str, automation_id: str, request: Request) -> Any:
        return ok(await service.actions.edit_automation_recipe(site_id, automation_id, await json_body(request), caller_of(request)))

    @router.delete("/sites/{site_id}/automations/{automation_id}")
    @guarded
    async def delete_automation(site_id: str, automation_id: str, request: Request) -> Any:
        await service.actions.remove_automation(site_id, automation_id, caller_of(request))
        return no_content()

    @router.post("/sites/{site_id}/forms/{form_id}/flows/{flow_id}/test")
    @guarded
    async def test_form_flow(site_id: str, form_id: str, flow_id: str, request: Request) -> Any:
        return ok(await service.actions.test_form_flow(site_id, form_id, flow_id, await json_body(request), caller_of(request)))

    @router.put("/submissions/{submission_id}/values")
    @guarded
    async def update_submission_values(submission_id: str, request: Request) -> Any:
        return ok(await service.update_submission_values(submission_id, await json_body(request), caller_of(request)))

    # The owner's own scripts: the catalogue of presets and the scripts of a site (changed with PUT /sites/{id}, which needs site:scripts)
    @router.get("/script-presets")
    @guarded
    async def script_presets(request: Request) -> Any:
        service.require(caller_of(request), SitePermissions.READ)
        return ok(service.script_presets())

    @router.get("/sites/{site_id}/scripts")
    @guarded
    async def list_scripts(site_id: str, request: Request) -> Any:
        return ok(await service.list_scripts(site_id, caller_of(request)))

    @router.get("/sites/{site_id}/texts")
    @guarded
    async def list_texts(site_id: str, request: Request) -> Any:
        return ok(await service.list_texts(site_id, q(request), caller_of(request)))

    @router.put("/sites/{site_id}/texts/{name}")
    @guarded
    async def set_text(site_id: str, name: str, request: Request) -> Any:
        return ok(await service.set_text(site_id, name, await json_body(request), caller_of(request)))

    @router.delete("/sites/{site_id}/texts/{name}")
    @guarded
    async def delete_text(site_id: str, name: str, request: Request) -> Any:
        await service.delete_text(site_id, name, caller_of(request), force=_flag(request, "force"))
        return no_content()

    @router.post("/sites/{site_id}/maintenance")
    @guarded
    async def set_maintenance(site_id: str, request: Request) -> Any:
        return ok(await service.set_maintenance(site_id, await json_body(request), caller_of(request)))

    @router.patch("/submissions/{submission_id}")
    @guarded
    async def update_submission(submission_id: str, request: Request) -> Any:
        return ok(await service.update_submission(submission_id, await json_body(request), caller_of(request)))

    @router.delete("/submissions/{submission_id}")
    @guarded
    async def delete_submission(submission_id: str, request: Request) -> Any:
        await service.delete_submission(submission_id, caller_of(request))
        return no_content()

    # Media
    @router.get("/sites/{site_id}/media")
    @guarded
    async def list_media(site_id: str, request: Request) -> Any:
        return ok(await service.list_media(site_id, q(request)))

    # Link a file of Files (``application/json``: ``{path, alt?, width?, height?}``) or upload one into the site's media folder (``multipart/form-data``)
    @router.post("/sites/{site_id}/media")
    @guarded
    async def upload_media(site_id: str, request: Request) -> Any:
        caller = caller_of(request)
        multipart = "multipart/form-data" in request.headers.get("content-type", "").lower()
        # The permissions first: a caller without them gets 403 and a multipart body is never read
        service.require(caller, SitePermissions.EDIT)
        if not multipart:
            service.require(caller, "files:read")
            item, created = await service.link_media(site_id, await json_body(request), caller)
            return ok(item, 201 if created else 200)
        file, fields = await _read_upload(request, service)
        item, created = await service.upload_media(site_id, file, fields, caller)
        return ok(item, 201 if created else 200)

    @router.get("/media/{media_id}/usage")
    @guarded
    async def media_usage(media_id: str) -> Any:
        return ok(await service.media_usage(media_id))

    @router.get("/media/{media_id}")
    @guarded
    async def get_media(media_id: str) -> Any:
        return ok(await service.get_media(media_id))

    @router.put("/media/{media_id}")
    @guarded
    async def update_media(media_id: str, request: Request) -> Any:
        return ok(await service.update_media(media_id, await json_body(request), caller_of(request)))

    @router.delete("/media/{media_id}")
    @guarded
    async def delete_media(media_id: str, request: Request) -> Any:
        await service.delete_media(media_id, caller_of(request))
        return no_content()

    # Redirects
    @router.get("/sites/{site_id}/redirects")
    @guarded
    async def list_redirects(site_id: str, request: Request) -> Any:
        return ok(await service.list_redirects(site_id, q(request)))

    @router.post("/sites/{site_id}/redirects")
    @guarded
    async def create_redirect(site_id: str, request: Request) -> Any:
        return ok(await service.create_redirect(site_id, await json_body(request), caller_of(request)), 201)

    @router.delete("/redirects/{redirect_id}")
    @guarded
    async def delete_redirect(redirect_id: str, request: Request) -> Any:
        await service.delete_redirect(redirect_id, caller_of(request))
        return no_content()

    # Themes: installed packages.  Reads need site:read (the route gate); install, check, download and remove need site:themes, checked before a body is read
    @router.get("/themes")
    @guarded
    async def list_themes(request: Request) -> Any:
        return ok(await service.list_themes(q(request)))

    @router.post("/themes/check")
    @guarded
    async def check_theme(request: Request) -> Any:
        caller = caller_of(request)
        service.require(caller, SitePermissions.THEMES)
        file, _fields = await _read_upload(request, service, MAX_THEME_UPLOAD_BYTES)
        return ok(await service.check_theme(file, caller))

    @router.post("/themes/upload")
    @guarded
    async def upload_theme(request: Request) -> Any:
        caller = caller_of(request)
        service.require(caller, SitePermissions.THEMES)
        file, _fields = await _read_upload(request, service, MAX_THEME_UPLOAD_BYTES)
        theme, created = await service.upload_theme(file, caller, replace=_flag(request, "replace"), downgrade=_flag(request, "downgrade"))
        return ok(theme, 201 if created else 200)

    # Themes from the Plugin store (site:themes; the pictures need site:read): the static routes come before ``/themes/{theme_id}``
    @router.get("/themes/store")
    @guarded
    async def list_store_themes(request: Request) -> Any:
        return ok(await service.list_store_themes(q(request), caller_of(request)))

    @router.get("/themes/store/pictures")
    @guarded
    async def store_picture(request: Request) -> Any:
        data, kind = await service.store_picture(q(request), caller_of(request))
        # a picture, whatever else it might be taken for: sniffing off, no script, no frame, kept by the browser of this person only
        return Response(content=data, status_code=200, headers={"Content-Type": kind, "Content-Length": str(len(data)), "Cache-Control": "private, max-age=3600",
                                                                "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'"})

    @router.post("/themes/store/install")
    @guarded
    async def install_store_theme(request: Request) -> Any:
        caller = caller_of(request)
        service.require(caller, SitePermissions.THEMES)
        theme, created = await service.install_store_theme(await json_body(request), caller)
        return ok(theme, 201 if created else 200)

    @router.post("/themes/{theme_id}/update")
    @guarded
    async def update_store_theme(theme_id: str, request: Request) -> Any:
        return ok(await service.update_store_theme(theme_id, caller_of(request)))

    @router.post("/themes/{theme_id}/trust")
    @guarded
    async def trust_theme(theme_id: str, request: Request) -> Any:
        caller = caller_of(request)
        service.require(caller, SitePermissions.ADMIN)
        return ok(await service.set_theme_trust(theme_id, await json_body(request), caller))

    @router.post("/themes/{theme_id}/preview")
    @guarded
    async def preview_theme_page(theme_id: str, request: Request) -> Any:
        return ok(await service.preview_theme_page(theme_id, await json_body(request), caller_of(request)))

    @router.get("/themes/{theme_id}/sites")
    @guarded
    async def theme_sites(theme_id: str, request: Request) -> Any:
        return ok(await service.theme_sites(theme_id, q(request)))

    @router.get("/themes/{theme_id}/files/{path:path}")
    @guarded
    async def theme_file(theme_id: str, path: str, request: Request) -> Any:
        found = await service.theme_file(theme_id, path)
        etag = '"' + found["hash"][:32] + '"'
        # Every file of a package is sent sandboxed and never sniffed: an SVG opened in a tab runs nothing, also on the Console's origin
        headers = {"Content-Type": found["contentType"], "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'",
                   "Cache-Control": "private, no-cache", "ETag": etag}
        if _same_tag(request.headers.get("if-none-match", ""), etag):
            return Response(status_code=304, headers=headers)
        return Response(content=found["bytes"], status_code=200, headers=headers)

    @router.get("/themes/{theme_id}/download")
    @guarded
    async def download_theme(theme_id: str, request: Request) -> Any:
        found = await service.download_theme(theme_id, caller_of(request))
        data = found["bytes"]
        return Response(content=data, status_code=200, headers={"Content-Type": "application/zip", "Content-Disposition": f'attachment; filename="{found["fileName"]}"',
                                                                  "Content-Length": str(len(data))})

    @router.get("/themes/{theme_id}")
    @guarded
    async def show_theme(theme_id: str) -> Any:
        return ok(await service.show_theme(theme_id))

    @router.delete("/themes/{theme_id}")
    @guarded
    async def remove_theme(theme_id: str, request: Request) -> Any:
        await service.remove_theme(theme_id, caller_of(request))
        return no_content()

    # Block packs: blocks that other plugins add (``site.blocks``).  Reads need site:read (the route gate); switching one off or on needs site:admin (the service checks)
    @router.get("/block-packs")
    @guarded
    async def list_block_packs(request: Request) -> Any:
        return ok(service.list_block_packs(q(request)))

    @router.put("/block-packs/{pack_id}/disabled")
    @guarded
    async def put_block_pack_disabled(pack_id: str, request: Request) -> Any:
        caller = caller_of(request)
        service.require(caller, SitePermissions.ADMIN)  # before the body is read
        body = await json_body(request)
        if not isinstance(body, dict) or not isinstance(body.get("disabled"), bool):
            raise SiteError("disabled must be true or false", 400, "disabled")
        return ok(await service.set_block_pack_disabled(pack_id, body["disabled"], caller))

    @router.post("/block-packs/{pack_id}/disable")
    @guarded
    async def disable_block_pack(pack_id: str, request: Request) -> Any:
        return ok(await service.set_block_pack_disabled(pack_id, True, caller_of(request)))

    @router.post("/block-packs/{pack_id}/enable")
    @guarded
    async def enable_block_pack(pack_id: str, request: Request) -> Any:
        return ok(await service.set_block_pack_disabled(pack_id, False, caller_of(request)))

    @router.get("/block-packs/{pack_id}/files/{path:path}")
    @guarded
    async def block_pack_file(pack_id: str, path: str, request: Request) -> Any:
        found = service.block_pack_file(pack_id, path)
        etag = '"' + found["hash"][:32] + '"'
        # sandboxed and never sniffed, like every file of a package
        headers = {"Content-Type": found["contentType"], "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'",
                   "Cache-Control": "private, no-cache", "ETag": etag}
        if _same_tag(request.headers.get("if-none-match", ""), etag):
            return Response(status_code=304, headers=headers)
        return Response(content=found["bytes"], status_code=200, headers=headers)

    @router.get("/block-packs/{pack_id}")
    @guarded
    async def show_block_pack(pack_id: str) -> Any:
        return ok(service.get_block_pack(pack_id))

    @router.api_route("/{rest:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"], include_in_schema=False)
    async def unknown(rest: str) -> Any:  # noqa: ARG001
        return not_found()

    return router
