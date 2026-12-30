"""``site data ...`` (the Node plugin's ``commands/data.ts``)."""

from __future__ import annotations

from typing import Optional

from qodalis_server_abstractions import CliCommandParameterDescriptor, ICliCommandProcessor, col

from ..model import SiteError, SitePermissions
from ..service import SiteService
from .helpers import (
    KeySpec, Ctx, Json, MISSING, arg, command, confirmed, group, json_out_param, keys_help, need, paging, paging_params, print_json, print_list, read_pairs, resolve_site, structured,
    unchanged, yes_param,
)

SET_KEYS: KeySpec = {"name": ("name", "text"), "source": ("source", "text"), "query": ("query", "text"), "key": ("keyField", "nullable")}


async def set_input(c: Ctx) -> Json:
    """``--json``/``--file`` of a data set: the data set, or a bare list of fields."""
    given = await structured(c)
    if given is MISSING:
        return {}
    if isinstance(given, list):
        return {"fields": given}
    if not isinstance(given, dict):
        raise SiteError("the value must be a JSON object or a list of fields", 400, "json")
    return given


def _cell(value: object) -> str:
    return "" if value is None else str(value)


def data_commands(service: SiteService) -> list[ICliCommandProcessor]:
    async def collections_run(c: Ctx) -> None:
        site = await resolve_site(c, need(c, 0, "site data collections <site>"))
        result = await service.list_collections(site["id"], paging(c)[1], c.caller)
        print_list(c, result, "No collections.", [col.code("Collection"), col.text("Label"), col.text("Key"), col.text("Fields"), col.text("Allowed")],
                   lambda x: [x["id"], x["label"], x.get("keyField") or "", ", ".join(f["name"] for f in x["fields"]), "yes" if x["allowed"] else "no"])

    async def rows_run(c: Ctx) -> None:
        usage = "site data rows <site> <collection>"
        site = await resolve_site(c, need(c, 0, usage))
        collection = need(c, 1, usage)
        limit = arg(c, "limit")
        result = await service.sample_rows(site["id"], {"collection": collection, **({"limit": int(float(limit))} if limit else {})}, c.caller)
        if c.wants_json:
            return print_json(c, result)
        if not result["rows"]:
            return c.out.info("No rows.")
        names = [f["name"] for f in result["fields"]]
        c.out.table([[_cell(r.get(n)) for n in names] for r in result["rows"]], [col.text(n) for n in names])

    async def sets_list_run(c: Ctx) -> None:
        print_list(c, await service.list_datasets(paging(c)[1], c.caller), "No data sets.", [col.code("Id"), col.text("Name"), col.text("Source"), col.text("Key"), col.text("Fields")],
                   lambda d: [d["id"], d["name"], d["source"], d.get("keyField") or "", str(len(d["fields"]))], lambda d: f"site data sets show {d['id']}")

    async def sets_show_run(c: Ctx) -> None:
        d = await service.get_dataset(need(c, 0, "site data sets show <id>"), c.caller)
        if c.wants_json:
            return print_json(c, d)
        c.out.key_value({"Id": d["id"], "Name": d["name"], "Source": d["source"], "Key": d.get("keyField") or "-", "Collection": d["collection"], "Query": d["query"]})
        c.out.table([[f["name"], f["label"], f["type"]] for f in d["fields"]], [col.code("Field"), col.text("Label"), col.text("Type")])

    async def sets_create_run(c: Ctx) -> None:
        body = {**await set_input(c), **await read_pairs(c, SET_KEYS), "id": need(c, 0, "site data sets create <id> name=... source=... query=... --json <fields>")}
        d = await service.create_dataset(body, c.caller)
        c.out.success(f'Data set "{d["name"]}" created: collection {d["collection"]}.')

    async def sets_set_run(c: Ctx) -> None:
        ident = need(c, 0, "site data sets set <id> key=value...")
        current = await service.get_dataset(ident, c.caller)
        body = {**await set_input(c), **await read_pairs(c, SET_KEYS)}
        if not body:
            raise SiteError(f"nothing to change: give key=value words ({', '.join(SET_KEYS)}) or --json", 400, None, "usage")
        if unchanged(body, current, ["name", "source", "query", "keyField", "fields"]):
            return c.out.info("No change.")
        d = await service.update_dataset(ident, body, c.caller)
        c.out.success(f'Data set "{d["name"]}" saved.')

    async def sets_rm_run(c: Ctx) -> Optional[int]:
        ident = need(c, 0, "site data sets rm <id> --yes")
        d = await service.get_dataset(ident, c.caller)
        if not confirmed(c, f'delete the data set "{d["name"]}"; sites that show {d["collection"]} lose it'):
            return 1
        await service.delete_dataset(ident, c.caller)
        c.out.success(f'Data set "{d["name"]}" deleted.')
        return None

    async def sets_test_run(c: Ctx) -> None:
        body = await read_pairs(c, {"source": SET_KEYS["source"], "query": SET_KEYS["query"]})
        result = await service.test_dataset(body, c.caller)
        if c.wants_json:
            return print_json(c, result)
        columns = [x if isinstance(x, str) else x["name"] for x in (result.get("columns") or result.get("fields") or [])]
        c.out.table([[_cell(r.get(n)) for n in columns] for r in result.get("rows") or []], [col.text(n) for n in columns])

    sets_list = command(service, command="list", description="Lists the data sets (collections made of a query of the data explorer; needs site:admin)", usage="site data sets list [--page n --size n] [--json]",
                        example="site data sets list", permission=SitePermissions.ADMIN, parameters=[json_out_param, *paging_params], run=sets_list_run)
    sets = group("sets", "Data sets: list, show, create, set, rm, test", [
        sets_list,
        command(service, command="show", description="Shows a data set; with --json what `sets set --json` accepts", usage="site data sets show <id> [--json]", example="site data sets show orders --json",
                permission=SitePermissions.ADMIN, parameters=[json_out_param], run=sets_show_run),
        command(service, command="create", description=f"Creates a data set (needs site:admin and the right to query the source); {keys_help(SET_KEYS)}; the fields come from --json/--file (a list of {{ name, label, type }})",
                usage="site data sets create <id> name=<name> source=<source> query=<select> --json <fields> | --file <path>",
                example='site data sets create orders name=Orders source=main query="select id, total from orders" --file /data/fields.json', permission=SitePermissions.ADMIN, input=True, run=sets_create_run),
        command(service, command="set", description=f"Changes a data set (needs site:admin); {keys_help(SET_KEYS)}; or --json/--file (what show --json prints)",
                usage="site data sets set <id> [key=value...] [--json <text> | --file <path>]", example='site data sets set orders query="select id from orders"', permission=SitePermissions.ADMIN,
                input=True, run=sets_set_run),
        command(service, command="rm", description="Deletes a data set (needs site:admin)", usage="site data sets rm <id> --yes", example="site data sets rm orders --yes",
                permission=SitePermissions.ADMIN, parameters=[yes_param], run=sets_rm_run),
        command(service, command="test", description="Runs a query on a source and shows the columns and the first rows, to choose the fields of a data set (needs site:admin)",
                usage="site data sets test source=<source> query=<select> [--json]", example='site data sets test source=main query="select id, total from orders"',
                permission=SitePermissions.ADMIN, parameters=[json_out_param], run=sets_test_run),
    ], fallback=sets_list, example="site data sets list")
    return [
        command(service, command="collections", description="Lists the collections the server offers a site, and whether the site may use them", usage="site data collections <site> [--page n --size n] [--json]",
                example="site data collections shop", permission=SitePermissions.READ, parameters=[json_out_param, *paging_params], run=collections_run),
        sets,
        command(service, command="rows", description="Shows sample rows of a collection the site may use", usage="site data rows <site> <collection> [--limit n] [--json]",
                example="site data rows shop content/articles --limit 5", permission=SitePermissions.READ,
                parameters=[CliCommandParameterDescriptor("limit", "How many rows (default 20)", False, "number"), json_out_param], run=rows_run),
    ]


def data_group(service: SiteService) -> ICliCommandProcessor:
    subs = data_commands(service)
    return group("data", "Dynamic data: collections of a site, data sets, sample rows", subs, fallback=subs[0], example="site data collections shop")
