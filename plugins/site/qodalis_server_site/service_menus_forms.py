"""The menus, forms, usage and submissions of the site service (the Node plugin's ``service.ts``, sections ``menus``,
``forms``, ``usage`` and ``submissions``).  A mixin of :class:`qodalis_server_site.service.SiteService`: it uses the
plumbing of :class:`SiteServiceBase` and, from the other mixins, ``_paths_of`` (pages) and ``_require_media`` (media)."""

from __future__ import annotations

import re
from typing import Any, Optional

from . import inputs as v
from .data import FORMS_SOURCE, PUBLIC_UNMODERATED, RESERVED_FORM_COLUMNS
from .model import LIMITS, SUBMISSION_STATUSES, SiteError, SitePermissions, Record, new_id
from .service_base import FIELD_NAME, FIELD_TYPES, ID_PATTERN, RESERVED_FIELD_NAMES, SiteCaller

Json = dict[str, Any]

_URL_SCHEME = re.compile(r"(https?://|mailto:|tel:)", re.IGNORECASE | re.ASCII)
#: Rows of one page of the submissions export (the export reads a page at a time).
EXPORT_PAGE_SIZE = 500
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
        async with self._lock_site(site_id):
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
        first = await self._require_menu(menu_id)
        site0 = await self.require_site(first["siteId"])
        # A menu the site's design uses (header or footer menu, a menu block of a header or footer part) is design
        if await self._menu_is_design(site0, menu_id):
            self.require(caller, SitePermissions.DESIGN)
        async with self._lock_site(site0["id"]):
            current = await self._require_menu(menu_id)
            menu = {
                **current,
                "name": v.text(body, "name", 100, required="name" in body) or current["name"],
                "items": current["items"] if "items" not in body
                else await self._read_menu_items(body["items"], current["siteId"]),
                "updatedAt": self.iso(),
            }
            await self.store.save_menu(menu, create=False)
            await self.audit("site.menu.update", caller, f"menu:{menu_id}", f'Menu "{menu["name"]}" changed',
                             {"siteId": site0["id"]})
            return self._menu_json(menu)

    async def delete_menu(self, menu_id: str, caller: SiteCaller) -> None:
        self.require(caller, SitePermissions.EDIT)
        first = await self._require_menu(menu_id)
        site0 = await self.require_site(first["siteId"])
        if await self._menu_is_design(site0, menu_id):
            self.require(caller, SitePermissions.DESIGN)
        async with self._lock_site(site0["id"]):
            menu = await self._require_menu(menu_id)
            site = await self.require_site(menu["siteId"])
            # A ``menu`` block of a page or a part names its menu too
            usage = await self._usage_of(
                site["id"], lambda refs, og: menu_id in refs["menus"],
                [(f, menu_id) for f in ("headerMenuId", "footerMenuId") if site[f] == menu_id])
            if usage["pages"] or usage["parts"] or usage["siteFields"]:
                raise SiteError("the menu is in use", 409, None, "in_use", {"usage": usage})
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
            set_by_flow = v.boolean(raw, "setByFlow") or False
            required = v.boolean(raw, "required")
            # a field only a flow writes is never required of a visitor
            field: Json = {"name": name, "label": v.text(raw, "label", 100, required=True), "type": ftype,
                           "required": False if set_by_flow or required is None else required}
            if set_by_flow:
                field["setByFlow"] = True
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
            "moderation": f.get("moderation") is not False,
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
        moderation = v.boolean(body, "moderation")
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
            "moderation": moderation if moderation is not None else (current.get("moderation") is not False if current else True),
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
        self.on_undo(lambda: self.store.delete_form(form["id"]))  # type: ignore[attr-defined]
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
        first = await self._require_form(form_id)
        async with self._lock_site(first["siteId"]):
            form = await self._require_form(form_id)
            usage = await self._usage_of(form["siteId"], lambda refs, og: form_id in refs["forms"])
            if usage["pages"] or usage["parts"]:
                raise SiteError("the form is used by a page or a part", 409, None, "in_use", {"usage": usage})
            await self.store.delete_form(form_id)
            if form["publicFields"]:
                await self._data_changed(FORMS_SOURCE)
            await self.audit("site.form.delete", caller, f"form:{form_id}", f'Form "{form["name"]}" deleted',
                             {"siteId": form["siteId"]})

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

    @staticmethod
    def _shown_publicly(form: Optional[Record], status: str) -> bool:
        """What a public list of a form shows: approved ones (moderation on) or anything but spam and rejected (off)."""
        return status in PUBLIC_UNMODERATED if form is not None and form.get("moderation") is False else status == "approved"

    async def update_submission(self, submission_id: str, body: Any, caller: SiteCaller) -> Json:
        if not isinstance(body, dict):
            raise SiteError("the body must be a JSON object")
        self.require(caller, SitePermissions.FORMS)
        s = await self._require_submission(submission_id)
        status = v.one_of(body, "status", SUBMISSION_STATUSES)
        if not status:
            raise SiteError("status is required", 400, "status")
        if status == s["status"]:
            return self._submission_json(s)
        form = await self.store.get_form(s["formId"])
        await self.store.set_submission_status(submission_id, status)
        if self._shown_publicly(form, status) != self._shown_publicly(form, s["status"]):
            await self._data_changed(FORMS_SOURCE)
        if (status == "approved") != (s["status"] == "approved"):
            approved = status == "approved"
            await self.audit(f"site.submission.{'approve' if approved else 'unapprove'}", caller, f"submission:{submission_id}",
                             "Submission approved" if approved else "Submission no longer approved",
                             {"siteId": s["siteId"], "formId": s["formId"]})
        await self.audit("site.submission.status", caller, f"submission:{submission_id}", f"Submission {s['status']} -> {status}",
                         {"siteId": s["siteId"], "formId": s["formId"], "from": s["status"], "to": status})
        site = await self.store.get_site(s["siteId"])
        if site:
            await self.emit("site:submission-status-changed", site, {
                "formId": s["formId"], "formName": form["name"] if form else "", "submissionId": submission_id,
                "status": status, "previousStatus": s["status"]})
        return self._submission_json({**s, "status": status})

    async def set_submissions_status(self, site_id: str, form_id: str, body: Any, caller: SiteCaller) -> Json:
        """``POST /sites/{id}/forms/{formId}/submissions/status`` ``{ids (at most 200), status}``: sets the status of many submissions of one
        form; the ones that could not be changed are listed with a code."""
        self.require(caller, SitePermissions.FORMS)
        if not isinstance(body, dict):
            raise SiteError("the body must be a JSON object")
        form = await self._require_form(form_id)
        if form["siteId"] != site_id:
            raise SiteError("form not found", 404)
        status = v.one_of(body, "status", SUBMISSION_STATUSES)
        if not status:
            raise SiteError("status is required", 400, "status")
        ids = body.get("ids")
        if not isinstance(ids, list) or len(ids) < 1 or len(ids) > 200 or any(not isinstance(i, str) for i in ids):
            raise SiteError("ids must be a list of 1 to 200 submission ids", 400, "ids")
        changed = 0
        failed: list[Json] = []
        for sub_id in dict.fromkeys(ids):
            try:
                s = await self.store.get_submission(sub_id) if ID_PATTERN.fullmatch(sub_id) else None
                if not s or s["formId"] != form_id:
                    failed.append({"id": sub_id, "code": "not_found"})
                    continue
                if s["status"] != status:
                    await self.update_submission(sub_id, {"status": status}, caller)
                    changed += 1
            except SiteError as err:
                failed.append({"id": sub_id, "code": err.code})
            except Exception:  # noqa: BLE001
                failed.append({"id": sub_id, "code": "failed"})
        return {"changed": changed, "failed": failed}

    async def get_submission(self, submission_id: str, caller: SiteCaller) -> Json:
        """One submission (``site:forms``); 404 for an id that is not one.  The flow steps read it."""
        self.require(caller, SitePermissions.FORMS)
        return self._submission_json(await self._require_submission(submission_id))

    async def submission_site_id(self, submission_id: str) -> str:
        """The site a submission belongs to (for a step that keeps a flow scoped to its site)."""
        return (await self._require_submission(submission_id))["siteId"]

    async def update_submission_values(self, submission_id: str, body: Any, caller: SiteCaller) -> Json:
        """``PUT /submissions/{id}/values`` ``{values: {<field>: text|number|boolean}}``: sets fields the form declares "set by a flow"
        (``setByFlow``); any other field is 400 ``not_flow_field``.  Values are checked like a visitor's, numbers and booleans written as text."""
        if not isinstance(body, dict):
            raise SiteError("the body must be a JSON object")
        self.require(caller, SitePermissions.FORMS)
        s = await self._require_submission(submission_id)
        form = await self._require_form(s["formId"])
        values = body.get("values")
        if not isinstance(values, dict):
            raise SiteError("values must be an object of field names and values", 400, "values")
        data = dict(s["data"])
        for name, raw in values.items():
            field = next((f for f in form["fields"] if f["name"] == name), None)
            if not field or not field.get("setByFlow"):
                raise SiteError(f'"{name}" is not a field the form lets a flow set', 400, "values", "not_flow_field")
            if isinstance(raw, str):
                text = raw
            elif isinstance(raw, (bool, int, float)):
                text = _js_string(raw)
            else:
                raise SiteError(f'the value of "{name}" must be text, a number or a boolean', 400, "values")
            value = self._read_submitted({**field, "required": False}, text)  # type: ignore[attr-defined]
            if value is None:
                data.pop(name, None)
            else:
                data[name] = value
        await self.store.set_submission_data(submission_id, data)
        if any(n in values for n in form["publicFields"]) and self._shown_publicly(form, s["status"]):
            await self._data_changed(FORMS_SOURCE)
        await self.audit("site.submission.update", caller, f"submission:{submission_id}", "Submission values set by a flow",
                         {"siteId": s["siteId"], "formId": s["formId"], "fields": list(values.keys())})
        return self._submission_json({**s, "data": data})

    async def delete_submission(self, submission_id: str, caller: SiteCaller) -> None:
        self.require(caller, SitePermissions.FORMS)
        s = await self._require_submission(submission_id)
        await self.store.delete_submission(submission_id)
        if s["status"] == "approved" or s["status"] in PUBLIC_UNMODERATED:
            await self._data_changed(FORMS_SOURCE)
        await self.audit("site.submission.delete", caller, f"submission:{submission_id}", "Submission deleted",
                         {"siteId": s["siteId"], "formId": s["formId"]})

    async def export_submissions(self, form_id: str, caller: SiteCaller) -> str:
        """The whole CSV as one text (the commands print it); the route streams :meth:`export_submissions_stream`."""
        return "".join([chunk async for chunk in await self.export_submissions_stream(form_id, caller)])

    async def export_submissions_stream(self, form_id: str, caller: SiteCaller) -> Any:
        """The submissions of a form as CSV, in chunks (an async iterator): id, createdAt, status, pagePath, one column per field, ``_consent`` when the form asks for consent.
        Cells that start like a formula are prefixed with a quote.  The rows are read a page at a time (keyset on created-at and id, ``EXPORT_PAGE_SIZE`` rows), never all at
        once.  The permission and the form are checked here, before the first chunk."""
        self.require(caller, SitePermissions.FORMS)
        form = await self._require_form(form_id)
        names = [f["name"] for f in form["fields"]] + (["_consent"] if form.get("consentLabel") else [])

        def cell(value: Any) -> str:
            text = _js_string(value)
            if _FORMULA_START.match(text):
                text = f"'{text}"
            return '"' + text.replace('"', '""') + '"' if _CSV_SPECIAL.search(text) else text

        async def chunks() -> Any:
            yield ",".join(cell(c) for c in ["id", "createdAt", "status", "pagePath", *names]) + "\r\n"
            after: Optional[tuple[str, str]] = None
            while True:
                rows = await self.store.submissions_page(form_id, after, EXPORT_PAGE_SIZE)
                if not rows:
                    return
                yield "".join(",".join(cell(c) for c in [s["id"], s["createdAt"], s["status"], s["pagePath"], *[(s.get("data") or {}).get(n) for n in names]]) + "\r\n"
                              for s in rows)
                if len(rows) < EXPORT_PAGE_SIZE:
                    return
                after = (rows[-1]["createdAt"], rows[-1]["id"])

        return chunks()
