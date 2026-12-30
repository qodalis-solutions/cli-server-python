"""The menus, forms, usage and submissions of the site service (the Node plugin's ``service.ts``, sections ``menus``,
``forms``, ``usage`` and ``submissions``).  A mixin of :class:`qodalis_server_site.service.SiteService`: it uses the
plumbing of :class:`SiteServiceBase` and, from the other mixins, ``_paths_of`` (pages) and ``_require_media`` (media)."""

from __future__ import annotations

import re
from typing import Any, Callable, Optional

from . import inputs as v
from .bundle import collect_refs
from .data import FORMS_SOURCE, RESERVED_FORM_COLUMNS
from .model import LIMITS, SUBMISSION_STATUSES, SiteError, SitePermissions, Record, new_id
from .service_base import FIELD_NAME, FIELD_TYPES, ID_PATTERN, RESERVED_FIELD_NAMES, SiteCaller

Json = dict[str, Any]

_URL_SCHEME = re.compile(r"(https?://|mailto:|tel:)", re.IGNORECASE | re.ASCII)
_FORMULA_START = re.compile(r"[=+\-@\t\r]")
_CSV_SPECIAL = re.compile(r'[",\r\n]')


def _js_string(value: Any) -> str:
    """``String(value)`` of a stored submission value."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, list):
        return ",".join(_js_string(x) if x is not None else "" for x in value)
    if isinstance(value, dict):
        return "[object Object]"
    return str(value)


class SiteMenusFormsMixin:
    # ------------------------------------------------------------ menus

    def _read_link(self, value: Any, field: str, page_ids: set[str]) -> Json:
        if not isinstance(value, dict):
            raise SiteError(f"{field} must be a link", 400, field)
        if value.get("type") == "page":
            page_id = value.get("pageId")
            if not isinstance(page_id, str) or page_id not in page_ids:
                raise SiteError(f"{field}: the page does not exist in this site", 400, field, "unknown_page")
            return {"type": "page", "pageId": page_id}
        if value.get("type") == "url":
            raw = value.get("url")
            url = raw.replace("\x00", "").strip() if isinstance(raw, str) else ""
            ok = (bool(_URL_SCHEME.match(url)) or (url.startswith("/") and not url.startswith("//"))
                  or url.startswith("#"))
            if not url or len(url) > 2000 or not ok:
                raise SiteError(f"{field}: the URL must be http(s), mailto, tel, start with / or #", 400, field,
                                "invalid_link")
            return {"type": "url", "url": url}
        raise SiteError(f"{field} must be a page or a url link", 400, field, "invalid_link")

    async def _read_menu_items(self, value: Any, site_id: str) -> list[Json]:
        if not isinstance(value, list):
            raise SiteError("items must be a list", 400, "items")
        page_ids = {p["id"] for p in await self.store.list_pages(site_id)}
        count = 0

        def read(items: list, path: str, depth: int) -> list[Json]:
            nonlocal count
            out: list[Json] = []
            for i, raw in enumerate(items):
                at = f"{path}[{i}]"
                if not isinstance(raw, dict):
                    raise SiteError(f"{at} must be an object", 400, at)
                count += 1
                if count > LIMITS.MAX_MENU_ITEMS:
                    raise SiteError(f"a menu has at most {LIMITS.MAX_MENU_ITEMS} items", 400, "items", "too_many_items")
                item: Json = {"label": v.text(raw, "label", 100, required=True),
                              "link": self._read_link(raw.get("link"), f"{at}.link", page_ids)}
                if v.boolean(raw, "newTab"):
                    item["newTab"] = True
                children = raw.get("children")
                if children is not None:
                    if depth >= 1:
                        raise SiteError(f"{at}: a menu has one level of children", 400, f"{at}.children")
                    if not isinstance(children, list):
                        raise SiteError(f"{at}.children must be a list", 400, f"{at}.children")
                    if children:
                        item["children"] = read(children, f"{at}.children", depth + 1)
                out.append(item)
            return out

        return read(value, "items", 0)

    def _menu_json(self, m: Record) -> Json:
        return {"id": m["id"], "siteId": m["siteId"], "name": m["name"], "items": m["items"],
                "updatedAt": m["updatedAt"]}

    async def list_menus(self, site_id: str, query: Any) -> Json:
        await self.require_site(site_id)
        paged = self.paged(await self.store.list_menus(site_id), query)
        return {"items": [self._menu_json(m) for m in paged["items"]], "total": paged["total"]}

    async def _require_menu(self, menu_id: str) -> Record:
        menu = await self.store.get_menu(menu_id) if ID_PATTERN.fullmatch(menu_id or "") else None
        if not menu:
            raise SiteError("menu not found", 404)
        return menu

    async def get_menu(self, menu_id: str) -> Json:
        return self._menu_json(await self._require_menu(menu_id))

    async def create_menu(self, site_id: str, body: Any, caller: SiteCaller) -> Json:
        if not isinstance(body, dict):
            raise SiteError("the body must be a JSON object")
        self.require(caller, SitePermissions.EDIT)
        await self.require_site(site_id)
        items = body.get("items")
        menu = {"id": new_id(), "siteId": site_id, "name": v.text(body, "name", 100, required=True),
                "items": await self._read_menu_items([] if items is None else items, site_id),
                "updatedAt": self.iso()}
        await self.store.save_menu(menu, create=True)
        await self.audit("site.menu.create", caller, f"menu:{menu['id']}", f'Menu "{menu["name"]}" created',
                         {"siteId": site_id})
        return self._menu_json(menu)

    async def update_menu(self, menu_id: str, body: Any, caller: SiteCaller) -> Json:
        if not isinstance(body, dict):
            raise SiteError("the body must be a JSON object")
        self.require(caller, SitePermissions.EDIT)
        current = await self._require_menu(menu_id)
        site = await self.require_site(current["siteId"])
        # A menu in use is part of the site's design
        if site["headerMenuId"] == menu_id or site["footerMenuId"] == menu_id:
            self.require(caller, SitePermissions.DESIGN)
        menu = {
            **current,
            "name": v.text(body, "name", 100, required="name" in body) or current["name"],
            "items": current["items"] if "items" not in body
            else await self._read_menu_items(body["items"], current["siteId"]),
            "updatedAt": self.iso(),
        }
        await self.store.save_menu(menu, create=False)
        await self.audit("site.menu.update", caller, f"menu:{menu_id}", f'Menu "{menu["name"]}" changed',
                         {"siteId": site["id"]})
        return self._menu_json(menu)

    async def delete_menu(self, menu_id: str, caller: SiteCaller) -> None:
        self.require(caller, SitePermissions.EDIT)
        menu = await self._require_menu(menu_id)
        site = await self.require_site(menu["siteId"])
        fields = [f for f in ("headerMenuId", "footerMenuId") if site[f] == menu_id]
        if fields:
            raise SiteError("the menu is in use by the site", 409, None, "in_use",
                            {"usage": {"pages": [], "siteFields": fields}})
        await self.store.delete_menu(menu_id)
        await self.audit("site.menu.delete", caller, f"menu:{menu_id}", f'Menu "{menu["name"]}" deleted',
                         {"siteId": site["id"]})

    # ------------------------------------------------------------ forms

    def _read_form_fields(self, value: Any) -> list[Json]:
        if not isinstance(value, list) or len(value) < 1 or len(value) > LIMITS.MAX_FORM_FIELDS:
            raise SiteError(f"a form has 1 to {LIMITS.MAX_FORM_FIELDS} fields", 400, "fields")
        names: set[str] = set()
        out: list[Json] = []
        for i, raw in enumerate(value):
            at = f"fields[{i}]"
            if not isinstance(raw, dict):
                raise SiteError(f"{at} must be an object", 400, at)
            name = raw.get("name") if isinstance(raw.get("name"), str) else ""
            if not FIELD_NAME.fullmatch(name) or name in RESERVED_FIELD_NAMES:
                raise SiteError(f"{at}.name must be lowercase letters, digits and _ starting with a letter (at most 40), "
                                "and not website, _page, _block or _consent", 400, f"{at}.name")
            if name in names:
                raise SiteError(f'{at}.name "{name}" appears twice', 400, f"{at}.name")
            names.add(name)
            ftype = raw.get("type")
            if not isinstance(ftype, str) or ftype not in FIELD_TYPES:
                raise SiteError(f"{at}.type must be one of: {', '.join(FIELD_TYPES)}", 400, f"{at}.type")
            required = v.boolean(raw, "required")
            field: Json = {"name": name, "label": v.text(raw, "label", 100, required=True), "type": ftype,
                           "required": False if required is None else required}
            max_length = v.integer(raw, "maxLength", 1, 5000)
            if max_length is not None:
                field["maxLength"] = max_length
            placeholder = v.text(raw, "placeholder", 200)
            if placeholder:
                field["placeholder"] = placeholder
            if ftype == "select":
                options = raw.get("options")
                if (not isinstance(options, list) or len(options) < 1 or len(options) > LIMITS.MAX_SELECT_OPTIONS
                        or any(not isinstance(o, str) or not o.strip() or len(o) > 200 for o in options)):
                    raise SiteError(f"{at}.options must be 1 to {LIMITS.MAX_SELECT_OPTIONS} texts", 400,
                                    f"{at}.options")
                field["options"] = list(dict.fromkeys(o.strip() for o in options))
            out.append(field)
        return out

    async def _form_json(self, f: Record, counts: Optional[dict[str, Record]] = None) -> Json:
        counts = counts if counts is not None else await self.store.submission_counts([f["id"]])
        c = counts.get(f["id"]) or {"total": 0, "new": 0}
        return {
            "id": f["id"], "siteId": f["siteId"], "name": f["name"], "fields": f["fields"],
            "submitLabel": f["submitLabel"], "successMessage": f["successMessage"],
            "errorMessage": f["errorMessage"], "consentLabel": f["consentLabel"], "notify": f["notify"],
            "retentionDays": f["retentionDays"], "publicFields": f["publicFields"], "updatedAt": f["updatedAt"],
            "submissionCount": c["total"], "newCount": c["new"],
        }

    async def list_forms(self, site_id: str, query: Any) -> Json:
        await self.require_site(site_id)
        paged = self.paged(await self.store.list_forms(site_id), query)
        counts = await self.store.submission_counts([f["id"] for f in paged["items"]])
        return {"items": [await self._form_json(f, counts) for f in paged["items"]], "total": paged["total"]}

    async def _require_form(self, form_id: str) -> Record:
        form = await self.store.get_form(form_id) if ID_PATTERN.fullmatch(form_id or "") else None
        if not form:
            raise SiteError("form not found", 404)
        return form

    async def get_form(self, form_id: str) -> Json:
        return await self._form_json(await self._require_form(form_id))

    def _read_form_flat(self, body: Json, current: Optional[Record] = None) -> Json:
        def text(field: str, maximum: int, fallback: str) -> str:
            return v.text(body, field, maximum, required=bool(current) and field in body) or fallback

        if "consentLabel" not in body:
            consent = current["consentLabel"] if current else None
        else:
            consent = v.text(body, "consentLabel", 300) or None
        notify = v.boolean(body, "notify")
        retention = v.integer(body, "retentionDays", 0, 3650)
        return {
            "name": v.text(body, "name", 100, required=not current or "name" in body) or current["name"],
            "submitLabel": text("submitLabel", 60, current["submitLabel"] if current else "Send"),
            "successMessage": text("successMessage", 500,
                                   current["successMessage"] if current else "Thank you, your message was sent."),
            "errorMessage": text("errorMessage", 500,
                                 current["errorMessage"] if current else "Something went wrong. Please try again."),
            "consentLabel": consent,
            "notify": notify if notify is not None else (current["notify"] if current else False),
            "retentionDays": retention if retention is not None else (current["retentionDays"] if current else 0),
        }

    def _read_public_fields(self, body: Json, fields: list[Json], current: Optional[list[str]] = None) -> list[str]:
        """``publicFields``: names of fields of the form (at most 30, no repeats); absent: kept, and names of fields that no longer
        exist are dropped."""
        names = {f["name"] for f in fields}
        if "publicFields" not in body:
            return [n for n in (current or []) if n in names and n not in RESERVED_FORM_COLUMNS]
        value = body["publicFields"]
        if (not isinstance(value, list) or len(value) > LIMITS.MAX_PUBLIC_FIELDS
                or any(not isinstance(n, str) or n not in names or n in RESERVED_FORM_COLUMNS for n in value)):
            raise SiteError(f"publicFields must be a list of at most {LIMITS.MAX_PUBLIC_FIELDS} field names of the form, other than id and createdAt",
                            400, "publicFields")
        return list(dict.fromkeys(value))

    async def create_form(self, site_id: str, body: Any, caller: SiteCaller) -> Json:
        if not isinstance(body, dict):
            raise SiteError("the body must be a JSON object")
        self.require(caller, SitePermissions.EDIT)
        await self.require_site(site_id)
        flat = self._read_form_flat(body)
        form_fields = self._read_form_fields(body.get("fields"))
        form = {"id": new_id(), "siteId": site_id, **flat, "fields": form_fields,
                "publicFields": self._read_public_fields(body, form_fields), "updatedAt": self.iso()}
        await self.store.save_form(form, create=True)
        if form["publicFields"]:
            await self._data_changed(FORMS_SOURCE)
        await self.audit("site.form.create", caller, f"form:{form['id']}", f'Form "{form["name"]}" created',
                         {"siteId": site_id})
        return await self._form_json(form)

    async def update_form(self, form_id: str, body: Any, caller: SiteCaller) -> Json:
        if not isinstance(body, dict):
            raise SiteError("the body must be a JSON object")
        self.require(caller, SitePermissions.EDIT)
        current = await self._require_form(form_id)
        flat = self._read_form_flat(body, current)
        form_fields = current["fields"] if "fields" not in body else self._read_form_fields(body["fields"])
        form = {**current, **flat, "fields": form_fields,
                "publicFields": self._read_public_fields(body, form_fields, current["publicFields"]), "updatedAt": self.iso()}
        await self.store.save_form(form, create=False)
        if form["publicFields"] or current["publicFields"]:
            await self._data_changed(FORMS_SOURCE)
        await self.audit("site.form.update", caller, f"form:{form_id}", f'Form "{form["name"]}" changed',
                         {"siteId": form["siteId"]})
        return await self._form_json(form)

    async def delete_form(self, form_id: str, caller: SiteCaller) -> None:
        self.require(caller, SitePermissions.EDIT)
        form = await self._require_form(form_id)
        usage = await self._usage_of(form["siteId"], lambda refs, og: form_id in refs["forms"])
        if usage["pages"]:
            raise SiteError("the form is used by a page", 409, None, "in_use", {"usage": usage})
        await self.store.delete_form(form_id)
        if form["publicFields"]:
            await self._data_changed(FORMS_SOURCE)
        await self.audit("site.form.delete", caller, f"form:{form_id}", f'Form "{form["name"]}" deleted',
                         {"siteId": form["siteId"]})

    # ------------------------------------------------------------ usage

    async def _usage_of(self, site_id: str, matches: Callable[[dict, Optional[str]], bool],
                        site_fields: Optional[list[tuple[str, Optional[str]]]] = None) -> Json:
        """The pages whose current or published revision matches, and (``siteFields``) where the site itself points."""
        pages = await self.store.list_pages(site_id)
        paths = self._paths_of(pages)
        used: list[Json] = []
        for p in pages:
            docs = [(p["document"], p["seoOgImageMediaId"])]
            if p["publishedRevision"] is not None and p["publishedRevision"] != p["revision"]:
                r = await self.store.get_revision(p["id"], p["publishedRevision"])
                if r:
                    docs.append((r["snapshot"]["document"], r["snapshot"]["seo"]["ogImageMediaId"]))
            if any(matches(collect_refs(document), og) for document, og in docs):
                used.append({"id": p["id"], "title": p["title"], "path": paths.get(p["id"], "/")})
        return {"pages": used, "siteFields": [name for name, value in (site_fields or []) if value is not None]}

    async def media_usage(self, media_id: str) -> Json:
        media = await self._require_media(media_id)
        site = await self.require_site(media["siteId"])
        return await self._usage_of(
            media["siteId"], lambda refs, og: media_id in refs["media"] or og == media_id,
            [("logoMediaId", media_id if site["logoMediaId"] == media_id else None),
             ("faviconMediaId", media_id if site["faviconMediaId"] == media_id else None)])

    # ------------------------------------------------------------ submissions

    def _submission_json(self, s: Record) -> Json:
        return {"id": s["id"], "formId": s["formId"], "createdAt": s["createdAt"], "data": s["data"],
                "pagePath": s["pagePath"], "status": s["status"]}

    async def list_submissions(self, form_id: str, query: Any, caller: SiteCaller) -> Json:
        self.require(caller, SitePermissions.FORMS)
        await self._require_form(form_id)
        status = v.query_string(query, "status")
        if status is not None and status not in SUBMISSION_STATUSES:
            raise SiteError(f"status must be one of: {', '.join(SUBMISSION_STATUSES)}", 400, "status")
        p = v.page_params(query)
        result = await self.store.list_submissions(form_id, status, p["skip"], p["size"])
        return {"items": [self._submission_json(s) for s in result["items"]], "total": result["total"]}

    async def _require_submission(self, submission_id: str) -> Record:
        s = await self.store.get_submission(submission_id) if ID_PATTERN.fullmatch(submission_id or "") else None
        if not s:
            raise SiteError("submission not found", 404)
        return s

    async def update_submission(self, submission_id: str, body: Any, caller: SiteCaller) -> Json:
        if not isinstance(body, dict):
            raise SiteError("the body must be a JSON object")
        self.require(caller, SitePermissions.FORMS)
        s = await self._require_submission(submission_id)
        status = v.one_of(body, "status", SUBMISSION_STATUSES)
        if not status:
            raise SiteError("status is required", 400, "status")
        await self.store.set_submission_status(submission_id, status)
        if (status == "approved") != (s["status"] == "approved"):
            approved = status == "approved"
            await self.audit(f"site.submission.{'approve' if approved else 'unapprove'}", caller, f"submission:{submission_id}",
                             "Submission approved" if approved else "Submission no longer approved",
                             {"siteId": s["siteId"], "formId": s["formId"]})
            await self._data_changed(FORMS_SOURCE)
        return self._submission_json({**s, "status": status})

    async def delete_submission(self, submission_id: str, caller: SiteCaller) -> None:
        self.require(caller, SitePermissions.FORMS)
        s = await self._require_submission(submission_id)
        await self.store.delete_submission(submission_id)
        if s["status"] == "approved":
            await self._data_changed(FORMS_SOURCE)
        await self.audit("site.submission.delete", caller, f"submission:{submission_id}", "Submission deleted",
                         {"siteId": s["siteId"], "formId": s["formId"]})

    async def export_submissions(self, form_id: str, caller: SiteCaller) -> str:
        """The submissions of a form as CSV: id, createdAt, status, pagePath, one column per field, ``_consent`` when the form asks for consent.
        Cells that start like a formula are prefixed with a quote."""
        self.require(caller, SitePermissions.FORMS)
        form = await self._require_form(form_id)
        rows = await self.store.all_submissions(form_id)
        names = [f["name"] for f in form["fields"]] + (["_consent"] if form.get("consentLabel") else [])

        def cell(value: Any) -> str:
            text = _js_string(value)
            if _FORMULA_START.match(text):
                text = f"'{text}"
            return '"' + text.replace('"', '""') + '"' if _CSV_SPECIAL.search(text) else text

        lines = [",".join(cell(c) for c in ["id", "createdAt", "status", "pagePath", *names])]
        for s in rows:
            data = s.get("data") or {}
            lines.append(",".join(cell(c) for c in [s["id"], s["createdAt"], s["status"], s["pagePath"],
                                                    *[data.get(n) for n in names]]))
        return "\r\n".join(lines) + "\r\n"
