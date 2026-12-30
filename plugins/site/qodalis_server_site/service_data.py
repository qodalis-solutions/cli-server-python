"""Dynamic data of the site service (the Node plugin's ``service.ts``, section "dynamic data"): the collections a site may use, the
sample rows of the Console's preview and the data sets (a query on a data explorer source offered as the collection ``datasets/<id>``).
A mixin of :class:`qodalis_server_site.service.SiteService`: it uses ``self.data`` (:class:`qodalis_server_site.data.SiteData`) and the
plumbing of :class:`SiteServiceBase`."""

from __future__ import annotations

from typing import Any, Optional

from qodalis_server_abstractions import SITE_FIELD_NAME_PATTERN

from . import inputs as v
from .data import DATASETS_SOURCE, SourceUnavailableError
from .model import DATASET_FIELD_TYPES, LIMITS, Record, SiteError, SitePermissions, StoreConflictError
from .service_base import _JS_WS, DATASET_ID, SiteCaller, single_statement
from .service_menus_forms import _js_string

Json = dict[str, Any]


class SiteDataMixin:
    # -- collections of a site

    async def list_collections(self, site_id: str, query: Any, caller: SiteCaller) -> Json:
        """``GET /sites/{id}/data/collections``: what the server offers this site, with whether the site may use it (``allowed``)."""
        self.require(caller, SitePermissions.READ)  # type: ignore[attr-defined]
        site = await self.require_site(site_id)  # type: ignore[attr-defined]
        paging = v.page_params(query)
        offered = await self.data.offered(site["id"])  # type: ignore[attr-defined]
        allowed = await self.data.allowed(site)  # type: ignore[attr-defined]
        items = [{"id": c.id, "source": c.source, "collection": c.collection, "label": c.label, "keyField": c.keyField,
                  "fields": c.fields, "allowed": c.id in allowed} for c in sorted(offered, key=lambda c: c.id)]
        skip, size = paging["skip"], paging["size"]
        return {"items": items[skip: skip + size], "total": len(items)}

    async def sample_rows(self, site_id: str, body: Any, caller: SiteCaller) -> Json:
        """``POST /sites/{id}/data/rows`` ``{collection, limit}``: sample rows of a collection the site may use (the Console's preview)."""
        if not isinstance(body, dict):
            raise SiteError("the body must be a JSON object")
        self.require(caller, SitePermissions.READ)  # type: ignore[attr-defined]
        site = await self.require_site(site_id)  # type: ignore[attr-defined]
        collection_id = v.text(body, "collection", 100, required=True)
        limit = v.integer(body, "limit", 1, LIMITS.MAX_PREVIEW_ROWS)
        limit = 20 if limit is None else limit
        try:
            result = await self.data.rows(site, collection_id, limit)  # type: ignore[attr-defined]
        except SourceUnavailableError:
            allowed = await self.data.allowed(site)  # type: ignore[attr-defined]
            if collection_id not in allowed:
                raise SiteError(f"the site may not use the collection {collection_id}", 400, "collection",
                                "collection_not_allowed") from None
            raise SiteError(f"the collection {collection_id} is not available now", 503, "collection",
                            "source_unavailable") from None
        collection = result["collection"]
        return {"collection": collection_id, "keyField": collection.keyField, "fields": collection.fields,
                "rows": result["rows"]}

    # -- data sets

    def _require_explorer(self) -> Any:
        explorer = self.data.options.explorer()  # type: ignore[attr-defined]
        if not explorer:
            raise SiteError("the data explorer is not loaded: data sets need it", 409, None, "no_data_explorer")
        return explorer

    def _dataset_json(self, d: Record) -> Json:
        return {"id": d["id"], "name": d["name"], "source": d["source"], "query": d["query"], "keyField": d["keyField"],
                "fields": d["fields"], "collection": f"{DATASETS_SOURCE}/{d['id']}", "createdAt": d["createdAt"],
                "updatedAt": d["updatedAt"]}

    async def _require_dataset(self, dataset_id: str) -> Record:
        d = await self.store.get_dataset(dataset_id) if DATASET_ID.fullmatch(dataset_id or "") else None  # type: ignore[attr-defined]
        if not d:
            raise SiteError("data set not found", 404)
        return d

    async def list_datasets(self, query: Any, caller: SiteCaller) -> Json:
        self.require(caller, SitePermissions.ADMIN)  # type: ignore[attr-defined]
        self._require_explorer()
        paging = v.page_params(query)
        result = await self.store.list_datasets(paging["skip"], paging["size"])  # type: ignore[attr-defined]
        return {"items": [self._dataset_json(d) for d in result["items"]], "total": result["total"]}

    async def get_dataset(self, dataset_id: str, caller: SiteCaller) -> Json:
        self.require(caller, SitePermissions.ADMIN)  # type: ignore[attr-defined]
        self._require_explorer()
        return self._dataset_json(await self._require_dataset(dataset_id))

    def _require_source_right(self, explorer: Any, source: str, caller: SiteCaller) -> None:
        """The source exists (400 ``unknown_source``) and this caller may query it, as the data explorer says (403
        ``source_forbidden``, the code of the reports plugin)."""
        if not any(s.name == source for s in explorer.sources()):
            raise SiteError(f"the data explorer has no source {source}", 400, "source", "unknown_source")
        if not explorer.can_query(caller.explorer, source):
            raise SiteError(f'you may not use the source "{source}"', 403, "source", "source_forbidden")

    def _read_dataset(self, body: Json, dataset_id: str, caller: SiteCaller, current: Optional[Record] = None) -> Record:
        explorer = self._require_explorer()
        source = v.text(body, "source", 100, required=current is None or "source" in body) or current["source"]  # type: ignore[index]
        self._require_source_right(explorer, source, caller)
        fields_raw = current["fields"] if current is not None and "fields" not in body else body.get("fields")
        if (not isinstance(fields_raw, list) or len(fields_raw) < 1 or len(fields_raw) > LIMITS.MAX_DATASET_FIELDS):
            raise SiteError(f"fields must be a list of 1 to {LIMITS.MAX_DATASET_FIELDS} fields", 400, "fields")
        names: set[str] = set()
        fields: list[Json] = []
        for i, f in enumerate(fields_raw):
            at = f"fields[{i}]"
            if not isinstance(f, dict):
                raise SiteError(f"{at} must be an object", 400, at)
            name = f["name"] if isinstance(f.get("name"), str) else ""
            if not SITE_FIELD_NAME_PATTERN.fullmatch(name) or name in names:
                raise SiteError(f"{at}.name must be a column name of letters, digits and _ starting with a letter (at most 64), not repeated",
                                400, f"{at}.name")
            names.add(name)
            ftype = f.get("type")
            if not isinstance(ftype, str) or ftype not in DATASET_FIELD_TYPES:
                raise SiteError(f"{at}.type must be one of: {', '.join(DATASET_FIELD_TYPES)}", 400, f"{at}.type")
            label = f.get("label")
            fields.append({"name": name, "label": name if label is None or label == "" else _js_string(label)[:100],
                           "type": ftype})
        key_field = current["keyField"] if current is not None else None
        if "keyField" in body:
            raw = body["keyField"]
            if raw is not None and not isinstance(raw, str):
                raise SiteError("keyField must be a field name or null", 400, "keyField")
            key_field = raw or None
        if key_field is not None and key_field not in names:
            raise SiteError("keyField must be one of the fields", 400, "keyField")
        now = self.iso()  # type: ignore[attr-defined]
        name = v.text(body, "name", 100, required=current is None or "name" in body) or current["name"]  # type: ignore[index]
        raw_query = v.text(body, "query", 20000, required=current is None or "query" in body, keep_whitespace=True)
        query = single_statement((raw_query or "").strip(_JS_WS) or current["query"])  # type: ignore[index]
        return {"id": dataset_id, "name": name, "source": source, "query": query, "keyField": key_field, "fields": fields,
                "createdAt": current["createdAt"] if current is not None else now, "updatedAt": now}

    async def create_dataset(self, body: Any, caller: SiteCaller) -> Json:
        if not isinstance(body, dict):
            raise SiteError("the body must be a JSON object")
        self.require(caller, SitePermissions.ADMIN)  # type: ignore[attr-defined]
        self._require_explorer()
        dataset_id = v.text(body, "id", 64, required=True)
        if not DATASET_ID.fullmatch(dataset_id):
            raise SiteError("id must be 1 to 32 characters from a-z, 0-9 and hyphens, starting with a letter or digit", 400, "id")
        dataset = self._read_dataset(body, dataset_id, caller)
        try:
            await self.store.save_dataset(dataset, create=True)  # type: ignore[attr-defined]
        except StoreConflictError:
            raise SiteError("a data set with this id exists already", 409, "id", "conflict") from None
        await self._data_changed(DATASETS_SOURCE, dataset_id)  # type: ignore[attr-defined]
        await self.audit("site.dataset.create", caller, f"dataset:{dataset_id}",  # type: ignore[attr-defined]
                         f'Data set "{dataset["name"]}" created', {})
        return self._dataset_json(dataset)

    async def update_dataset(self, dataset_id: str, body: Any, caller: SiteCaller) -> Json:
        if not isinstance(body, dict):
            raise SiteError("the body must be a JSON object")
        self.require(caller, SitePermissions.ADMIN)  # type: ignore[attr-defined]
        self._require_explorer()
        current = await self._require_dataset(dataset_id)
        dataset = self._read_dataset(body, dataset_id, caller, current)
        await self.store.save_dataset(dataset, create=False)  # type: ignore[attr-defined]
        await self._data_changed(DATASETS_SOURCE, dataset_id)  # type: ignore[attr-defined]
        await self.audit("site.dataset.update", caller, f"dataset:{dataset_id}",  # type: ignore[attr-defined]
                         f'Data set "{dataset["name"]}" changed', {})
        return self._dataset_json(dataset)

    async def delete_dataset(self, dataset_id: str, caller: SiteCaller) -> None:
        self.require(caller, SitePermissions.ADMIN)  # type: ignore[attr-defined]
        self._require_explorer()
        current = await self._require_dataset(dataset_id)
        await self.store.delete_dataset(dataset_id)  # type: ignore[attr-defined]
        await self._data_changed(DATASETS_SOURCE, dataset_id)  # type: ignore[attr-defined]
        await self.audit("site.dataset.delete", caller, f"dataset:{dataset_id}",  # type: ignore[attr-defined]
                         f'Data set "{current["name"]}" deleted', {})

    async def test_dataset(self, body: Any, caller: SiteCaller) -> Json:
        """``POST /datasets/test`` ``{source, query}``: the columns and the first 20 rows, to pick the fields of a data set."""
        if not isinstance(body, dict):
            raise SiteError("the body must be a JSON object")
        self.require(caller, SitePermissions.ADMIN)  # type: ignore[attr-defined]
        explorer = self._require_explorer()
        source = v.text(body, "source", 100, required=True)
        query = (v.text(body, "query", 20000, required=True, keep_whitespace=True) or "").strip(_JS_WS)
        if not query:
            raise SiteError("query is required", 400, "query")
        self._require_source_right(explorer, source, caller)
        try:
            return await self.data.test_query(source, single_statement(query), 20)  # type: ignore[attr-defined]
        except SourceUnavailableError as err:
            raise SiteError(str(err), 400, "query", "query_failed") from None
