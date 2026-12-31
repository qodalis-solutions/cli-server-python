"""Dynamic data of the sites (port of the Node plugin's ``data.ts``): what the server offers (built-in data sets and form collections,
sources other plugins share), what a site may use (its ``dataCollections`` and its own forms), and the rows, kept ``dataCacheSeconds``
per process and dropped on ``site:data-changed`` and on this plugin's own writes.

Times are milliseconds (``now()`` returns a number), as on Node.  Records are plain dicts with camelCase keys."""

from __future__ import annotations

import asyncio
import inspect
import json
import math
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Optional

from qodalis_server_abstractions import DATA_EXPLORER_SERVICE, QdDataExplorerRequest

from ._compat import SITE_COLLECTION_ID_PATTERN, SITE_FIELD_NAME_PATTERN, SITE_KEY_PATTERN, SITE_SOURCE_ID_PATTERN, SITE_SOURCES_PREFIX

Record = dict[str, Any]

#: The built-in sources: a collection per data set, and a collection per form of the site that has public fields.  External sources cannot use these ids.
DATASETS_SOURCE = "datasets"
FORMS_SOURCE = "forms"
#: The statuses a public list shows for a form without moderation (everything but spam and rejected).
PUBLIC_UNMODERATED = ["new", "read", "approved", "done"]

#: Columns of a form's collection that are the submission's own.
RESERVED_FORM_COLUMNS = ["id", "createdAt"]

#: How a form field's type shows in a collection.
FORM_FIELD_TYPE = {"text": "text", "email": "text", "tel": "text", "url": "url", "number": "number", "date": "date", "textarea": "longtext", "select": "text", "checkbox": "boolean"}

TEXT_TYPES = ("text", "longtext", "markdown", "url", "image", "date")

_NUMERIC_TEXT = re.compile(r"-?[0-9]+(\.[0-9]+)?", re.ASCII)
_ONLY_DOTS = re.compile(r"\.+", re.ASCII)
#: Lone surrogates cannot be encoded: U+FFFD (portability rules of the engine).
_SURROGATES = re.compile("[\ud800-\udfff]")
_MAX_SAFE = 2**53


class SourceUnavailableError(Exception):
    """A source failed, is gone, or the collection is not one the site may use: what a region shows as "unavailable" and an item page as 503."""


def is_site_key(key: Any) -> bool:
    """A key that may reach a source: ``[A-Za-z0-9._~-]{1,200}``, and not made only of dots (``.`` and ``..`` are path segments)."""
    return isinstance(key, str) and SITE_KEY_PATTERN.fullmatch(key) is not None and _ONLY_DOTS.fullmatch(key) is None


@dataclass
class OfferedCollection:
    """A collection a server offers, with where it comes from."""

    #: ``<source>/<collection>``.
    id: str
    source: str
    collection: str
    label: str
    keyField: Optional[str]
    fields: list[Record]
    #: The form of a form collection.
    formId: Optional[str] = None


@dataclass
class SiteDataOptions:
    store: Any
    #: The sources other plugins share (``site.sources:<id>``), looked up on every use.
    sources: Callable[[], list[Any]] = field(default=lambda: [])
    #: The data explorer service, when the server has one.
    explorer: Callable[[], Any] = field(default=lambda: None)
    max_rows: Callable[[], int] = field(default=lambda: 100)
    cache_seconds: Callable[[], float] = field(default=lambda: 60)
    #: Milliseconds.
    now: Callable[[], float] = field(default=lambda: time.time() * 1000)
    warn: Callable[[str], None] = field(default=lambda message: None)


@dataclass
class _Entry:
    at: float
    value: Any
    signature: str = ""


def _clean_text(value: str) -> str:
    return _SURROGATES.sub("\ufffd", value.replace("\x00", ""))


def _number(value: float) -> Any:
    """A JSON number as JavaScript has it: a double, shown without ``.0`` when it is a whole number a double holds exactly."""
    if isinstance(value, float) and value.is_integer() and abs(value) <= _MAX_SAFE:
        return int(value)
    return value


def _js_string(value: Any) -> str:
    """``String(value)`` of JavaScript for the values a row holds."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() and abs(value) < 1e21 else repr(value)
    if isinstance(value, list):
        return ",".join(_js_string(x) if x is not None else "" for x in value)
    return str(value)


_FORM_NUMBER = re.compile(r"[+-]?[0-9]+(\.[0-9]+)?", re.ASCII)


def coerce_value(value: Any, type_: str, numeric_text: bool = False) -> Any:
    """A value of the type, or None when it does not fit (a source may be wrong: the site never trusts it).  ``numeric_text``: a form's values are text
    (a flow writes them as text), so a number field takes a numeric text (optional sign, digits, optional decimals); other sources must send numbers."""
    if value is None:
        return None
    if type_ in TEXT_TYPES:
        return _clean_text(value) if isinstance(value, str) else None
    if type_ == "number":
        if numeric_text and isinstance(value, str):
            if not _FORM_NUMBER.fullmatch(value):
                return None
            number = float(value)
            return _number(number) if math.isfinite(number) else None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        if isinstance(value, int):
            if abs(value) <= _MAX_SAFE:
                return value
            try:
                value = float(value)
            except OverflowError:
                return None
        return _number(value) if math.isfinite(value) else None
    if type_ == "boolean":
        return value if isinstance(value, bool) else None
    if type_ == "list":
        return [_clean_text(x) for x in value] if isinstance(value, list) and all(isinstance(x, str) for x in value) else None
    return None


def coerce_row(raw: Any, fields: list[Record], numeric_text: bool = False) -> Record:
    """The row with exactly the declared fields, each coerced."""
    source = raw if isinstance(raw, dict) else {}
    return {f["name"]: (coerce_value(source[f["name"]], f["type"], numeric_text) if f["name"] in source else None) for f in fields}


def _iso(value: datetime) -> str:
    value = value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return f"{value.year:04d}-{value.month:02d}-{value.day:02d}T{value.hour:02d}:{value.minute:02d}:{value.second:02d}.{value.microsecond // 1000:03d}Z"


def _from_sql(value: Any, type_: str) -> Any:
    """What SQL drivers hand back (Decimal, datetime, 0/1, numeric text) as the JSON types a data set's fields name: only for data sets, whose columns an
    administrator maps."""
    if value is None:
        return None
    if isinstance(value, Decimal):
        value = float(value) if value.is_finite() else None
        return None if value is None else _number(value)
    if isinstance(value, datetime):
        return _iso(value)
    if isinstance(value, date):
        return value.isoformat()
    if type_ == "number" and isinstance(value, str) and _NUMERIC_TEXT.fullmatch(value.strip()):
        return _number(float(value.strip()))
    if type_ == "boolean" and not isinstance(value, bool) and isinstance(value, (int, float)) and value in (0, 1):
        return value == 1
    if type_ == "boolean" and isinstance(value, str) and value.lower() in ("true", "false"):
        return value.lower() == "true"
    if type_ in TEXT_TYPES and isinstance(value, (int, float)):
        return _js_string(value)
    if type_ == "list" and isinstance(value, str):
        return [x for x in (p.strip() for p in value.split(",")) if x]
    return value


def _json_safe(value: Any) -> Any:
    if isinstance(value, Decimal):
        return _number(float(value)) if value.is_finite() else None
    if isinstance(value, datetime):
        return _iso(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, default=str, ensure_ascii=False)
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _map_result_rows(columns: Optional[list[str]], rows: list) -> list[Record]:
    out: list[Record] = []
    for r in rows:
        if isinstance(r, (list, tuple)):
            out.append({c: r[i] if i < len(r) else None for i, c in enumerate(columns or [])})
        else:
            out.append(r if isinstance(r, dict) else {})
    return out


def _clean_collection(c: Any) -> Record:
    fields = []
    for f in c["fields"]:
        if isinstance(f, dict) and SITE_FIELD_NAME_PATTERN.fullmatch(str(f.get("name"))) and isinstance(f.get("type"), str):
            label = f.get("label")
            fields.append({"name": f["name"], "label": str(f["name"] if label is None else label), "type": f["type"]})
        if len(fields) >= 64:
            break
    key_field = c.get("keyField")
    key_field = key_field if isinstance(key_field, str) and any(f["name"] == key_field for f in fields) else None
    label = c.get("label")
    out: Record = {"id": c["id"], "label": str(c["id"] if label is None else label)}
    if key_field:
        out["keyField"] = key_field
    out["fields"] = fields
    return out


async def _maybe(fn: Any, *args: Any) -> Any:
    """Calls a source method: an ``async`` one on the loop, a synchronous one in a worker thread (it must not block the event loop)."""
    if inspect.iscoroutinefunction(fn):
        return await fn(*args)
    value = await asyncio.to_thread(fn, *args)
    return await value if inspect.isawaitable(value) else value


class SiteData:
    """See the module docstring."""

    MAX_ITEMS = 2000

    def __init__(self, options: SiteDataOptions) -> None:
        self.options = options
        self._row_cache: dict[str, _Entry] = {}
        self._source_cache: dict[str, _Entry] = {}
        #: Fetches under way, one per collection: requests that find the entry expired wait for the same task.
        self._inflight: dict[str, asyncio.Future] = {}
        #: One row by key (a miss too), at most ``MAX_ITEMS`` entries, oldest out first.
        self._item_cache: dict[str, _Entry] = {}
        #: What each site may use: the allow-list and what is offered, kept ``dataCacheSeconds``.
        self._allowed_cache: dict[str, _Entry] = {}
        #: Bumped by every drop of the whole cache: a fetch that started before a drop does not store its result as fresh.
        self._epoch = 0
        self._generations: dict[str, int] = {}
        #: Bumped by every drop of any scope: the allowed map and a source's listing are stored only when it did not change while they were worked out.
        self._drops = 0
        #: Listings of external sources under way, one per source (callers share the call); a drop removes it.
        self._listings: dict[str, asyncio.Future] = {}
        self._warned: dict[str, float] = {}

    # -- cache -------------------------------------------------------------------------------------------------------------------

    def invalidate(self, source: Optional[str] = None, collection: Optional[str] = None) -> None:
        """Drops what is cached: everything, or only the entries of a source (and collection).  A fetch under way is not joined by later requests and does
        not store its rows."""
        self._allowed_cache.clear()
        self._drops += 1
        if not source:
            self._epoch += 1
            self._listings.clear()
            self._row_cache.clear()
            self._source_cache.clear()
            self._inflight.clear()
            self._item_cache.clear()
            return

        def matches(key: str) -> bool:
            return key == f"{source}/{collection}" if collection else key.startswith(f"{source}/")

        for mapping in (self._row_cache, self._inflight, self._item_cache):
            for key in [k for k in mapping if matches(k.split("\x00")[0])]:
                del mapping[key]
        # a fetch under way is told apart by its generation: it does not store what it fetched before the drop
        gen = f"{source}/{collection}" if collection else f"{source}/"
        self._generations[gen] = self._generations.get(gen, 0) + 1
        self._source_cache.pop(source, None)
        self._listings.pop(source, None)

    def _version(self, key: str) -> str:
        source = key[: key.index("/") + 1]
        return f"{self._epoch}:{self._generations.get(key, 0)}:{self._generations.get(source, 0)}"

    def _warn_once(self, key: str, message: str) -> None:
        """A failure of a source is logged, at most once a minute for each collection; the visitor never sees it."""
        now = self.options.now()
        last = self._warned.get(key)
        if last is not None and now - last < 60_000:
            return
        if len(self._warned) > 1000:
            self._warned.clear()
        self._warned[key] = now
        self.options.warn(message)

    def _fresh(self, entry: Optional[_Entry]) -> bool:
        seconds = self.options.cache_seconds()
        return entry is not None and seconds > 0 and self.options.now() - entry.at < seconds * 1000

    # -- what is offered ---------------------------------------------------------------------------------------------------------

    async def _external_collections(self, source: Any) -> list[Record]:
        cached = self._source_cache.get(source.id)
        if self._fresh(cached):
            return cached.value  # type: ignore[union-attr]
        running = self._listings.get(source.id)
        if running is None:
            running = asyncio.ensure_future(self._list_collections(source, self._drops))
            self._listings[source.id] = running
            running.add_done_callback(lambda task, key=source.id: self._listing_done(key, task))
        # shielded: a caller that is cancelled does not cancel the call the others wait for
        return await asyncio.shield(running)

    def _listing_done(self, key: str, task: asyncio.Future) -> None:
        if self._listings.get(key) is task:
            del self._listings[key]
        if not task.cancelled():
            task.exception()

    async def _list_collections(self, source: Any, drops: int) -> list[Record]:
        listed: list[Record] = []
        try:
            raw = await _maybe(source.collections)
            listed = [_clean_collection(c) for c in (raw if isinstance(raw, list) else [])
                      if isinstance(c, dict) and SITE_COLLECTION_ID_PATTERN.fullmatch(str(c.get("id"))) and isinstance(c.get("fields"), list)]
        except Exception as err:  # noqa: BLE001 - a source may fail in any way
            self._warn_once(f"{source.id}/", f"site: the data source {source.id} failed to list its collections: {err}")
        if drops == self._drops:
            self._source_cache[source.id] = _Entry(self.options.now(), listed)
        return listed

    def _external_sources(self) -> list[Any]:
        seen = {DATASETS_SOURCE, FORMS_SOURCE}
        out: list[Any] = []
        for s in self.options.sources():
            sid = getattr(s, "id", None)
            if s is None or not isinstance(sid, str) or not SITE_SOURCE_ID_PATTERN.fullmatch(sid) or sid in seen:
                continue
            if not callable(getattr(s, "collections", None)) or not callable(getattr(s, "rows", None)):
                continue
            seen.add(sid)
            out.append(s)
        return out

    @staticmethod
    def dataset_collection(d: Record) -> OfferedCollection:
        """The collection of a data set."""
        return OfferedCollection(
            id=f"{DATASETS_SOURCE}/{d['id']}", source=DATASETS_SOURCE, collection=d["id"], label=d["name"], keyField=d.get("keyField"),
            fields=[{"name": f["name"], "label": f.get("label") or f["name"], "type": f["type"]} for f in d["fields"]],
        )

    @staticmethod
    def form_collection(form: Record) -> Optional[OfferedCollection]:
        """The collection of a form with public fields: those fields and ``createdAt``; the key is the submission's ``id``."""
        # ``id`` and ``createdAt`` are the submission's own and never public fields of the form (the save refuses them; one stored before the rule is ignored)
        by_name = {f["name"]: f for f in form["fields"]}
        fields = [by_name[n] for n in form["publicFields"] if n not in RESERVED_FORM_COLUMNS and n in by_name]
        if not fields:
            return None
        lower = form["id"].lower()
        return OfferedCollection(
            id=f"{FORMS_SOURCE}/{lower}", source=FORMS_SOURCE, collection=lower, label=form["name"], keyField="id",
            fields=[
                *({"name": f["name"], "label": f.get("label", f["name"]), "type": FORM_FIELD_TYPE.get(f["type"], "text")} for f in fields),
                {"name": "id", "label": "Id", "type": "text"},
                {"name": "createdAt", "label": "Created", "type": "date"},
            ],
            formId=form["id"],
        )

    async def offered(self, site_id: str) -> list[OfferedCollection]:
        """Everything the server offers a site: data sets (when the data explorer is there), external sources, and the forms of the site."""
        out: list[OfferedCollection] = []
        if self.options.explorer():
            for d in await self.options.store.all_datasets():
                out.append(SiteData.dataset_collection(d))
        for source in self._external_sources():
            for c in await self._external_collections(source):
                out.append(OfferedCollection(id=f"{source.id}/{c['id']}", source=source.id, collection=c["id"], label=c.get("label") or c["id"],
                                             keyField=c.get("keyField"), fields=c["fields"]))
        for form in await self.options.store.list_forms(site_id):
            c = SiteData.form_collection(form)
            if c:
                out.append(c)
        return out

    async def allowed(self, site: Record) -> dict[str, OfferedCollection]:
        """What a site may use now: its allow-list intersected with what is offered, plus its own form collections.  Kept ``dataCacheSeconds`` per site (and
        dropped by every drop of the data cache and by a change of the site's list, which is part of the key), so a request works it out once, not once per
        collection."""
        signature = f"{1 if self.options.explorer() else 0}|{','.join(site['dataCollections'])}"
        cached = self._allowed_cache.get(site["id"])
        if cached is not None and cached.signature == signature and self._fresh(cached):
            return cached.value
        drops = self._drops
        listed = set(site["dataCollections"])
        found: dict[str, OfferedCollection] = {}
        for c in await self.offered(site["id"]):
            if c.source == FORMS_SOURCE or c.id in listed:
                found[c.id] = c
        if drops == self._drops and self.options.cache_seconds() > 0:
            self._allowed_cache[site["id"]] = _Entry(self.options.now(), found, signature)
        return found

    @staticmethod
    def info(c: OfferedCollection) -> Record:
        """The collection as the engine's bundle and validation know it."""
        return {"label": c.label, "keyField": c.keyField, "fields": [{"name": f["name"], "label": f["label"], "type": f["type"]} for f in c.fields]}

    async def bundle_collections(self, site: Record) -> dict[str, Record]:
        """``{"<source>/<collection>": info}`` of what the site may use, in a stable order."""
        allowed = await self.allowed(site)
        return {c.id: SiteData.info(c) for c in sorted(allowed.values(), key=lambda c: c.id)}

    # -- rows --------------------------------------------------------------------------------------------------------------------

    async def rows(self, site: Record, collection_id: str, limit: Optional[int] = None,
                   allowed: Optional[dict[str, OfferedCollection]] = None) -> dict[str, Any]:
        """The rows of an allowed collection, coerced, at most ``limit`` (default and cap: ``dataMaxRows``).  ``allowed`` is what the request already worked
        out.  Raises :class:`SourceUnavailableError`.  Returns ``{"rows": [...], "collection": OfferedCollection}``."""
        collection = (allowed if allowed is not None else await self.allowed(site)).get(collection_id)
        if collection is None:
            raise SourceUnavailableError(f"the site may not use {collection_id}")
        cap = max(1, self.options.max_rows())
        rows = await self._fetch_rows(collection, cap)
        return {"rows": rows if limit is None else rows[:limit], "collection": collection}

    async def _fetch_rows(self, c: OfferedCollection, cap: int) -> list[Record]:
        """One fetch per collection at a time: the others wait for it.  Rows are stored only when no drop happened while they were fetched."""
        cached = self._row_cache.get(c.id)
        if self._fresh(cached):
            return cached.value  # type: ignore[union-attr]
        running = self._inflight.get(c.id)
        if running is None:
            version = self._version(c.id)
            running = asyncio.ensure_future(self._run_fetch(c, cap, version))
            self._inflight[c.id] = running
            running.add_done_callback(lambda task, key=c.id: self._fetch_done(key, task))
        # shielded: a waiter that is cancelled does not cancel the fetch the others wait for
        return await asyncio.shield(running)

    def _fetch_done(self, key: str, task: asyncio.Future) -> None:
        if self._inflight.get(key) is task:
            del self._inflight[key]
        if not task.cancelled():
            task.exception()  # retrieved: a fetch nobody waits for any more does not log "never retrieved"

    async def _run_fetch(self, c: OfferedCollection, cap: int, version: str) -> list[Record]:
        try:
            raw = await self._fetch_raw(c, cap)
        except Exception as err:  # noqa: BLE001
            self._warn_once(c.id, f"site: the collection {c.id} is unavailable: {err}")
            if isinstance(err, SourceUnavailableError):
                raise
            raise SourceUnavailableError(f"{c.id}: {err}") from err
        rows = [coerce_row(r, c.fields, c.source == FORMS_SOURCE) for r in raw[:cap]]
        if self._version(c.id) == version:
            self._row_cache[c.id] = _Entry(self.options.now(), rows)
        return rows

    async def _fetch_raw(self, c: OfferedCollection, cap: int) -> list[Any]:
        if c.source == DATASETS_SOURCE:
            return await self._dataset_rows(c, cap)
        if c.source == FORMS_SOURCE:
            # moderation on (the default): approved ones only; off: every one that is not spam or rejected
            form = await self.options.store.get_form(c.formId)
            result = await self.options.store.list_submissions(
                c.formId, PUBLIC_UNMODERATED if form and form.get("moderation") is False else "approved", 0, cap)
            return [{**s["data"], "id": s["id"], "createdAt": s["createdAt"]} for s in result["items"]]
        source = next((s for s in self._external_sources() if s.id == c.source), None)
        if source is None:
            raise SourceUnavailableError(f"the source {c.source} is not there")
        raw = await _maybe(source.rows, c.collection, cap)
        if not isinstance(raw, (list, tuple)):
            raise SourceUnavailableError(f"the source {c.source} did not answer a list")
        return list(raw)

    async def _dataset_rows(self, c: OfferedCollection, cap: int) -> list[Any]:
        explorer = self.options.explorer()
        if not explorer:
            raise SourceUnavailableError("the data explorer is not there")
        dataset = await self.options.store.get_dataset(c.collection)
        if not dataset:
            raise SourceUnavailableError("the data set is gone")
        # Trusted code, no caller; the explorer's own limits, masking and allowed objects apply, and it only ever reads
        result = await explorer.execute(QdDataExplorerRequest(source=dataset["source"], query=dataset["query"], max_rows=cap, origin="site"))
        if not result.success:
            raise SourceUnavailableError(result.error or "the query failed")
        return [{f["name"]: _from_sql(r.get(f["name"]), f["type"]) for f in c.fields} for r in _map_result_rows(result.columns, result.rows)]

    async def row(self, site: Record, collection_id: str, key: str, allowed: Optional[dict[str, OfferedCollection]] = None) -> Optional[Record]:
        """One row by key: the source's ``get``, else the row whose key field matches.  None: no such row.  Kept like rows (a miss too)."""
        collection = (allowed if allowed is not None else await self.allowed(site)).get(collection_id)
        if collection is None:
            raise SourceUnavailableError(f"the site may not use {collection_id}")
        if not collection.keyField or not is_site_key(key):
            return None
        cache_key = f"{collection_id}\x00{key}"
        cached = self._item_cache.get(cache_key)
        if self._fresh(cached):
            return cached.value  # type: ignore[union-attr]
        version = self._version(collection_id)
        try:
            found = await self._lookup(collection, key)
        except Exception as err:  # noqa: BLE001
            self._warn_once(collection_id, f"site: the collection {collection_id} is unavailable: {err}")
            if isinstance(err, SourceUnavailableError):
                raise
            raise SourceUnavailableError(f"{collection_id}: {err}") from err
        if self._version(collection_id) == version and self.options.cache_seconds() > 0:
            if len(self._item_cache) >= SiteData.MAX_ITEMS:
                del self._item_cache[next(iter(self._item_cache))]
            self._item_cache[cache_key] = _Entry(self.options.now(), found)
        return found

    async def _lookup(self, collection: OfferedCollection, key: str) -> Optional[Record]:
        if collection.source not in (DATASETS_SOURCE, FORMS_SOURCE):
            source = next((s for s in self._external_sources() if s.id == collection.source), None)
            getter = getattr(source, "get", None) if source is not None else None
            if callable(getter):
                raw = await _maybe(getter, collection.collection, key)
                return coerce_row(raw, collection.fields) if raw else None
        if collection.source == FORMS_SOURCE:
            s = await self.options.store.get_submission(key)
            form = await self.options.store.get_form(s["formId"]) if s else None
            shown = PUBLIC_UNMODERATED if form and form.get("moderation") is False else ["approved"]
            if not s or s["formId"] != collection.formId or s["status"] not in shown:
                return None
            return coerce_row({**s["data"], "id": s["id"], "createdAt": s["createdAt"]}, collection.fields, True)
        rows = await self._fetch_rows(collection, max(1, self.options.max_rows()))
        return next((r for r in rows if _js_string(r.get(collection.keyField)) == key), None)

    async def test_query(self, source: str, query: str, take: int, caller: Any = None) -> dict[str, Any]:
        """Runs a statement for the data set test: the columns and the first rows.  ``caller``: the person who asks, as the data explorer knows them (its rate limit and
        audit then apply to the test).  Raises :class:`SourceUnavailableError`."""
        explorer = self.options.explorer()
        if not explorer:
            raise SourceUnavailableError("the data explorer is not there")
        result = await explorer.execute(QdDataExplorerRequest(source=source, query=query, max_rows=take, caller=caller, origin="site"))
        if not result.success:
            raise SourceUnavailableError(result.error or "the query failed")
        rows = _map_result_rows(result.columns, result.rows)[:take]
        columns = result.columns if result.columns is not None else (list(rows[0].keys()) if rows else [])
        return {"columns": columns, "rows": [{c: _json_safe(r.get(c)) for c in columns} for r in rows]}


def sources_of(services: Any) -> Callable[[], list[Any]]:
    """A function that finds the sources other plugins share on ``services``."""

    def find() -> list[Any]:
        if services is None or not callable(getattr(services, "names", None)):
            return []
        return [s for s in (services.get(n) for n in services.names(SITE_SOURCES_PREFIX)) if s is not None]

    return find


def explorer_of(services: Any) -> Callable[[], Any]:
    return lambda: services.get(DATA_EXPLORER_SERVICE) if services is not None else None
