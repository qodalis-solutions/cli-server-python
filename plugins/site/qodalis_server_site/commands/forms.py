"""``site forms ...`` (the Node plugin's ``commands/forms.ts``)."""

from __future__ import annotations

from typing import Any, Optional

from qodalis_server_abstractions import CliCommandParameterDescriptor, ICliCommandProcessor, col

from ..model import SiteError, SitePermissions
from ..service import SiteService
from .helpers import (
    KeySpec, Ctx, Json, MISSING, all_pages, arg, command, confirmed, group, json_out_param, keys_help, need, paging, paging_params, print_json, print_list, read_pairs, resolve_named,
    resolve_site, structured, unchanged, yes_param,
)
from .pages import STATUS_TONES

FORM_KEYS: KeySpec = {
    "name": ("name", "text"), "submit-label": ("submitLabel", "text"), "success-message": ("successMessage", "text"), "error-message": ("errorMessage", "text"),
    "consent-label": ("consentLabel", "text"), "notify": ("notify", "bool"), "moderation": ("moderation", "bool"), "retention-days": ("retentionDays", "int"), "public-fields": ("publicFields", "list"),
}
FORM_BODY_KEYS = ["name", "fields", "submitLabel", "successMessage", "errorMessage", "consentLabel", "notify", "moderation", "retentionDays", "publicFields"]


async def target(c: Ctx, ref: str) -> Json:
    s = c.service
    return await resolve_named(c, ref, "form", lambda i, q: s.list_forms(i, q), lambda i: s.get_form(i))


async def form_input(c: Ctx) -> Json:
    """``--json``/``--file`` of a form: the form object, or a bare list of fields."""
    given = await structured(c)
    if given is MISSING:
        return {}
    if isinstance(given, list):
        return {"fields": given}
    if not isinstance(given, dict):
        raise SiteError("the value must be a JSON object or a list of fields", 400, "json")
    return given


def _text(value: Any) -> str:
    return "true" if value is True else "false" if value is False else "null" if value is None else str(value)


def form_commands(service: SiteService) -> list[ICliCommandProcessor]:
    async def list_run(c: Ctx) -> None:
        site = await resolve_site(c, need(c, 0, "site forms list <site>"))
        print_list(c, await service.list_forms(site["id"], paging(c)[1]), "No forms.", [col.code("Id"), col.text("Name"), col.number("Fields"), col.number("Submissions"), col.number("New")],
                   lambda f: [f["id"], f["name"], len(f["fields"]), f["submissionCount"], f["newCount"]], lambda f: f"site forms submissions {f['id']}")

    async def show_run(c: Ctx) -> None:
        form = await target(c, need(c, 0, "site forms show <form>"))
        if c.wants_json:
            return print_json(c, form)
        c.out.key_value({"Id": form["id"], "Name": form["name"], "Submit label": form["submitLabel"], "Notify": "true" if form["notify"] else "false",
                         "Retention (days)": form["retentionDays"] or "forever", "Public fields": ", ".join(form["publicFields"]) or "-",
                         "Submissions": f"{form['submissionCount']} ({form['newCount']} new)"})
        c.out.table([[f["name"], f["label"], f["type"], "true" if f.get("required") else "false", ", ".join(f.get("options") or [])] for f in form["fields"]],
                    [col.code("Field"), col.text("Label"), col.text("Type"), col.text("Required"), col.text("Options")])

    async def create_run(c: Ctx) -> None:
        site = await resolve_site(c, need(c, 0, "site forms create <site> <name> --json <fields>"))
        body = {**await form_input(c), **await read_pairs(c, FORM_KEYS)}
        if len(c.plain) > 1 and c.plain[1] and body.get("name") is None:
            body["name"] = c.plain[1]
        form = await service.create_form(site["id"], body, c.caller)
        c.out.success(f'Form "{form["name"]}" created ({form["id"]}) with {len(form["fields"])} field(s).')

    async def set_run(c: Ctx) -> None:
        form = await target(c, need(c, 0, "site forms set <form> key=value..."))
        body = {**await form_input(c), **await read_pairs(c, FORM_KEYS)}
        if not body:
            raise SiteError(f"nothing to change: give key=value words ({', '.join(FORM_KEYS)}) or --json", 400, None, "usage")
        if unchanged(body, form, FORM_BODY_KEYS):
            return c.out.info("No change.")
        saved = await service.update_form(form["id"], body, c.caller)
        c.out.success(f'Form "{saved["name"]}" saved.')

    async def rm_run(c: Ctx) -> Optional[int]:
        form = await target(c, need(c, 0, "site forms rm <form> --yes"))
        if not confirmed(c, f'delete the form "{form["name"]}" with its {form["submissionCount"]} submission(s)'):
            return 1
        await service.delete_form(form["id"], c.caller)
        c.out.success(f'Form "{form["name"]}" deleted.')
        return None

    async def submissions_run(c: Ctx) -> None:
        form = await target(c, need(c, 0, "site forms submissions <form>"))
        status = arg(c, "status")
        result = await service.list_submissions(form["id"], {**paging(c)[1], **({"status": status} if status else {})}, c.caller)
        print_list(c, result, "No submissions.", [col.code("Id"), col.datetime("Received"), col.status("Status", STATUS_TONES), col.code("Page"), col.text("Data")],
                   lambda s: [s["id"], s["createdAt"], s["status"], s["pagePath"], "; ".join(f"{k}={_text(x)}" for k, x in s["data"].items())[:120]],
                   lambda s: f"site forms submission show {form['id']} {s['id']}")

    async def sub_show_run(c: Ctx) -> None:
        usage = "site forms submission show <form> <submission>"
        form = await target(c, need(c, 0, usage))
        sid = need(c, 1, usage)
        found = next((s for s in await all_pages(lambda q: service.list_submissions(form["id"], q, c.caller)) if s["id"] == sid), None)
        if not found:
            raise SiteError(f"submission not found: {sid}", 404)
        if c.wants_json:
            return print_json(c, found)
        c.out.key_value({"Id": found["id"], "Received": found["createdAt"], "Status": found["status"], "Page": found["pagePath"], **{k: _text(v) for k, v in found["data"].items()}})

    async def sub_mark_run(c: Ctx) -> None:
        usage = "site forms submission mark <status> <submission>..."
        status = need(c, 0, usage)
        ids = c.plain[1:]
        if not ids:
            raise SiteError(f"usage: {usage}", 400, None, "usage")
        for sid in ids:
            await service.update_submission(sid, {"status": status}, c.caller)
        c.out.success(f"{len(ids)} submission(s) marked {status}.")

    def bulk(name: str, status: str, text: str) -> ICliCommandProcessor:
        async def run(c: Ctx) -> None:
            if not c.plain:
                raise SiteError(f"usage: site forms submission {name} <submission>...", 400, None, "usage")
            for sid in c.plain:
                await service.update_submission(sid, {"status": status}, c.caller)
            c.out.success(f"{len(c.plain)} submission(s) {status}.")

        return command(service, command=name, description=f"{text} (needs site:forms)", usage=f"site forms submission {name} <submission>...",
                       example=f"site forms submission {name} 01H...", permission=SitePermissions.FORMS, run=run)

    async def sub_rm_run(c: Ctx) -> Optional[int]:
        if not c.plain:
            raise SiteError("usage: site forms submission rm <submission>... --yes", 400, None, "usage")
        if not confirmed(c, f"delete {len(c.plain)} submission(s)"):
            return 1
        for sid in c.plain:
            await service.delete_submission(sid, c.caller)
        c.out.success(f"Deleted {len(c.plain)} submission(s).")
        return None

    async def export_run(c: Ctx) -> None:
        form = await target(c, need(c, 0, "site forms export <form>"))
        c.out.text(await service.export_submissions(form["id"], c.caller))

    submission = group("submission", "One submission: show, mark, approve, reject, rm", [
        command(service, command="show", description="Shows one submission of a form (needs site:forms)", usage="site forms submission show <form> <submission> [--json]",
                example="site forms submission show shop:Contact 01H...", permission=SitePermissions.FORMS, parameters=[json_out_param], run=sub_show_run),
        command(service, command="mark", description="Sets the status of submissions: new, read, approved, rejected, spam or done (approved ones are shown by a form with moderation; needs site:forms)",
                usage="site forms submission mark <status> <submission>...", example="site forms submission mark read 01H...", permission=SitePermissions.FORMS, run=sub_mark_run),
        bulk("approve", "approved", "Approves submissions: a form with moderation then shows them in its public lists"),
        bulk("reject", "rejected", "Rejects submissions: they are never shown"),
        command(service, command="rm", description="Deletes submissions (needs site:forms)", usage="site forms submission rm <submission>... --yes", example="site forms submission rm 01H... --yes",
                permission=SitePermissions.FORMS, parameters=[yes_param], run=sub_rm_run),
    ])
    return [
        command(service, command="list", description="Lists the forms of a site with their submission counts", usage="site forms list <site> [--page n --size n] [--json]", example="site forms list shop",
                permission=SitePermissions.READ, parameters=[json_out_param, *paging_params], run=list_run),
        command(service, command="show", description="Shows a form (id or <site>:<name>); with --json what `forms set --json` accepts", usage="site forms show <form> [--json]",
                example="site forms show shop:Contact --json", permission=SitePermissions.READ, parameters=[json_out_param], run=show_run),
        command(service, command="create", description=f"Creates a form (needs site:edit); the fields come from --json/--file (a list of fields, or the form); {keys_help(FORM_KEYS)}",
                usage="site forms create <site> <name> --json <fields> | --file <path> [key=value...]",
                example="site forms create shop Contact --json '[{\"name\":\"email\",\"label\":\"Email\",\"type\":\"email\",\"required\":true}]'", permission=SitePermissions.EDIT, input=True, run=create_run),
        command(service, command="set", description=f"Changes a form (needs site:edit); {keys_help(FORM_KEYS)}; or --json/--file (what show --json prints)",
                usage="site forms set <form> [key=value...] [--json <text> | --file <path>]", example="site forms set shop:Contact submit-label=Send notify=true", permission=SitePermissions.EDIT,
                input=True, run=set_run),
        command(service, command="rm", description="Deletes a form with its submissions (refused while a page or part shows it)", usage="site forms rm <form> --yes", example="site forms rm shop:Contact --yes",
                permission=SitePermissions.EDIT, parameters=[yes_param], run=rm_run),
        command(service, command="submissions", description="Lists the submissions of a form, newest first (needs site:forms)",
                usage="site forms submissions <form> [--status new|read|approved|rejected|spam|done] [--page n --size n] [--json]", example="site forms submissions shop:Contact --status new",
                permission=SitePermissions.FORMS, parameters=[CliCommandParameterDescriptor("status", "new, read, approved, rejected, spam or done", False, "string"), json_out_param, *paging_params], run=submissions_run),
        submission,
        command(service, command="export", description="Prints the submissions of a form as CSV (needs site:forms)", usage="site forms export <form>", example="site forms export shop:Contact",
                permission=SitePermissions.FORMS, run=export_run),
    ]


def forms_group(service: SiteService) -> ICliCommandProcessor:
    subs = form_commands(service)
    return group("forms", "Forms: list, show, create, set, rm, submissions, submission, export", subs, fallback=subs[0], example="site forms list shop")
