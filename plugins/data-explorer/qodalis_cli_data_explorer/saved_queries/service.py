"""The rules of saved queries, apart from HTTP: who sees which query, who may write, validation and versions.  The store
only holds the records."""

from __future__ import annotations

import math
import inspect
import json
import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

from qodalis_cli_server_abstractions.data_explorer_js import js_trim

from ..policy.limits import js_length
from .store import (
    DataExplorerSavedQueryStore,
    SavedQuery,
    SavedQueryFilter,
    SavedQueryInput,
    SavedQueryVisibility,
    visible_to,
)

logger = logging.getLogger(__name__)

#: The permission that shares, changes and deletes shared saved queries.
DATA_MANAGE_PERMISSION = "data:manage"

#: Limits against abuse and oversized records.
SAVED_QUERY_LIMITS = {
    "max_per_owner": 500,
    "name_max": 120,
    "description_max": 500,
    "query_max": 100_000,
    "parameters_max": 20_000,
}

#: The owner id of a caller on an open server (it has none).
ANONYMOUS_OWNER = "anonymous"


@dataclass
class SavedQuerySourceView:
    """What the service learns about the sources: every registered one, and which of them the caller may use."""

    name: str
    language: str
    #: The caller may use the source (its ``required_permissions``).
    usable: bool


@dataclass
class SavedQueryAuditEntry:
    """An entry for the server's audit log (event ``data_saved_query``); it never holds the query text."""

    user_id: str
    user_name: str
    #: ``{"id", "name", "shared", "action"}`` with ``action`` ``create``, ``update`` or ``delete``.
    metadata: dict[str, Any]
    event: str = "data_saved_query"


class SavedQueryError(Exception):
    """A refusal the routes answer with ``status`` (``{ error, errorCode? }``; a conflict also carries the current query)."""

    def __init__(self, status: int, message: str, error_code: Optional[str] = None, current: Optional[SavedQuery] = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        #: Always set: the one the failure names, else the one its status stands for (400 ``invalid_argument``, 403 ``forbidden``, 404 ``not_found``, 409 ``conflict``).
        self.error_code: str = error_code or {400: "invalid_argument", 403: "forbidden", 404: "not_found"}.get(status, "conflict")
        self.current = current


def _not_found() -> SavedQueryError:
    return SavedQueryError(404, "Unknown saved query.")


def _forbidden(what: str) -> SavedQueryError:
    return SavedQueryError(403, f"forbidden: {what} needs permission {DATA_MANAGE_PERMISSION}", "forbidden")


def _bad(message: str) -> SavedQueryError:
    return SavedQueryError(400, message)


def can_manage_saved_queries(caller: Any) -> bool:
    """Whether the caller holds ``data:manage`` (everyone on an open server)."""
    has_permission = getattr(caller, "has_permission", None) if caller is not None else None
    return has_permission is None or bool(has_permission(DATA_MANAGE_PERMISSION))


@dataclass
class SavedQueryListRequest:
    """A client's list request, already read from the query string."""

    scope: str = "all"
    page: int = 1
    size: int = 20
    source: Optional[str] = None
    q: Optional[str] = None


AuditSink = Callable[[SavedQueryAuditEntry], Awaitable[None]]


class SavedQueryService:
    """The rules of saved queries: who sees which query, who may write, validation and versions."""

    def __init__(
        self,
        store: DataExplorerSavedQueryStore,
        sources: Callable[[Any], list[SavedQuerySourceView]],
        audit: Optional[Callable[[], Optional[AuditSink]]] = None,
    ) -> None:
        self.store = store
        self._sources = sources
        self._audit = audit

    @staticmethod
    def _visibility(caller: Any, views: list[SavedQuerySourceView]) -> SavedQueryVisibility:
        usable = [s for s in views if s.usable]
        return SavedQueryVisibility(
            user_id=(getattr(caller, "user_id", None) if caller is not None else None) or ANONYMOUS_OWNER,
            manage=can_manage_saved_queries(caller),
            sources=[s.name for s in usable],
            known_sources=[s.name for s in views],
            languages=list(dict.fromkeys(s.language for s in usable)),
        )

    async def list(self, caller: Any, request: SavedQueryListRequest) -> tuple[list[SavedQuery], int]:
        views = self._sources(caller)
        narrowed = next((s for s in views if s.name == request.source), None) if request.source is not None else None
        visibility = self._visibility(caller, views)
        flt = SavedQueryFilter(
            user_id=visibility.user_id,
            manage=visibility.manage,
            sources=visibility.sources,
            known_sources=visibility.known_sources,
            languages=visibility.languages,
            source=request.source,
            source_language=narrowed.language if narrowed else None,
            q=request.q.strip() if request.q else None,
            scope=request.scope,
            page=request.page,
            size=request.size,
        )
        return await self.store.list(flt)

    async def _visible(self, caller: Any, id: str) -> tuple[SavedQuery, list[SavedQuerySourceView]]:
        """The query when the caller may see it; else 404 (never 403: a hidden query does not exist for the caller)."""
        record = await self.store.get(id)
        views = self._sources(caller)
        if record is None or not visible_to(record, self._visibility(caller, views)):
            raise _not_found()
        return record, views

    async def get(self, caller: Any, id: str) -> SavedQuery:
        return (await self._visible(caller, id))[0]

    async def create(self, caller: Any, body: Any) -> SavedQuery:
        views = self._sources(caller)
        data = self._read_input(body, views, None)
        if data.shared and not can_manage_saved_queries(caller):
            raise _forbidden("sharing a saved query")
        from .store import SavedQueryOwner

        owner = SavedQueryOwner(
            id=(getattr(caller, "user_id", None) if caller is not None else None) or ANONYMOUS_OWNER,
            name=(getattr(caller, "user_name", None) if caller is not None else None) or "",
        )
        limit = SAVED_QUERY_LIMITS["max_per_owner"]
        if await self.store.count_by_owner(owner.id) >= limit:
            raise _bad(f"You can keep at most {limit} saved queries; delete some first.")
        created = await self.store.create(data, owner)
        await self._write_audit(caller, created, "create")
        return created

    async def update(self, caller: Any, id: str, body: Any) -> SavedQuery:
        record, views = await self._visible(caller, id)
        manage = can_manage_saved_queries(caller)
        # A private query is its owner's (it is visible to nobody else); a shared one is changed by managers only
        if record.shared and not manage:
            raise _forbidden("changing a shared saved query")
        if not isinstance(body, dict):
            raise _bad("The request body must be a JSON object.")
        data = self._read_input(body, views, record)
        if data.shared != record.shared and not manage:
            raise _forbidden("sharing or unsharing a saved query")
        version = body.get("version")
        if isinstance(version, bool) or not isinstance(version, (int, float)) or (isinstance(version, float) and not math.isfinite(version)) or version != int(version) or version < 1:
            raise _bad('"version" is required and must be a whole number from 1.')
        result = await self.store.update(id, data, int(version))
        if not result.ok:
            if result.reason == "missing":
                raise _not_found()
            # The current state goes back only if the caller may still see it (it may have been made private since)
            if result.current is None or not visible_to(result.current, self._visibility(caller, views)):
                raise _not_found()
            raise SavedQueryError(409, "The saved query was changed by someone else.", "version_conflict", result.current)
        assert result.query is not None
        await self._write_audit(caller, result.query, "update")
        return result.query

    async def remove(self, caller: Any, id: str) -> None:
        record, _ = await self._visible(caller, id)
        if record.shared and not can_manage_saved_queries(caller):
            raise _forbidden("deleting a shared saved query")
        if not await self.store.delete(id):
            raise _not_found()
        await self._write_audit(caller, record, "delete")

    def _read_input(self, body: Any, views: list[SavedQuerySourceView], current: Optional[SavedQuery]) -> SavedQueryInput:
        """The fields of a create or an update body, checked.  ``current`` is the stored query on an update: a source it
        already has and that no longer exists stays as it is, so a manager can still edit the orphan."""
        if not isinstance(body, dict):
            raise _bad("The request body must be a JSON object.")
        limits = SAVED_QUERY_LIMITS

        if not isinstance(body.get("name"), str):
            raise _bad('"name" is required.')
        name = js_trim(body["name"])
        if js_length(name) < 1 or js_length(name) > limits["name_max"]:
            raise _bad(f'"name" must be 1 to {limits["name_max"]} characters.')

        description = ""
        if body.get("description") is not None:
            if not isinstance(body["description"], str):
                raise _bad('"description" must be a string.')
            if js_length(body["description"]) > limits["description_max"]:
                raise _bad(f'"description" must be at most {limits["description_max"]} characters.')
            description = body["description"]

        if not isinstance(body.get("query"), str) or js_trim(body["query"]) == "":
            raise _bad('"query" is required.')
        if js_length(body["query"]) > limits["query_max"]:
            raise _bad(f'"query" must be at most {limits["query_max"]} characters.')

        parameters: Optional[dict[str, Any]] = None
        if body.get("parameters") is not None:
            if not isinstance(body["parameters"], dict):
                raise _bad('"parameters" must be an object.')
            if js_length(json.dumps(body["parameters"], ensure_ascii=False, separators=(",", ":"), default=str)) > limits["parameters_max"]:
                raise _bad(f'"parameters" must be at most {limits["parameters_max"]} characters of JSON.')
            parameters = body["parameters"]

        shared = current.shared if current is not None else False
        if body.get("shared") is not None:
            if not isinstance(body["shared"], bool):
                raise _bad('"shared" must be true or false.')
            shared = body["shared"]

        if body.get("source") is not None and not isinstance(body["source"], str):
            raise _bad('"source" must be a source name or null.')
        source_name = body["source"] if isinstance(body.get("source"), str) and body["source"] != "" else None
        source: Optional[str] = source_name
        if source_name is not None:
            view = next((s for s in views if s.name == source_name), None)
            if view is not None and view.usable:
                language = view.language
            elif view is None and current is not None and current.source == source_name:
                language = current.language
            else:
                raise _bad(f'"source" is not a source you may use: {source_name}.')
        else:
            source = None
            if not isinstance(body.get("language"), str) or body["language"] == "":
                raise _bad('"language" is required when "source" is null.')
            if not any(s.language == body["language"] for s in views):
                known = ", ".join(dict.fromkeys(s.language for s in views)) or "none"
                raise _bad(f'"language" must be the language of one of the server\'s sources: {known}.')
            language = body["language"]

        return SavedQueryInput(
            name=name, description=description, source=source, language=language, query=body["query"],
            parameters=parameters, shared=shared,
        )

    async def _write_audit(self, caller: Any, query: SavedQuery, action: str) -> None:
        """Writes the audit entry (never raises, never holds the query text)."""
        try:
            sink = self._audit() if self._audit is not None else None
            if sink is None:
                return
            result = sink(SavedQueryAuditEntry(
                user_id=(getattr(caller, "user_id", None) if caller is not None else None) or "",
                user_name=(getattr(caller, "user_name", None) if caller is not None else None) or "anonymous",
                metadata={"id": query.id, "name": query.name, "shared": query.shared, "action": action},
            ))
            if inspect.isawaitable(result):
                await result
        except Exception:  # noqa: BLE001 - an audit sink that fails does not fail the write
            logger.debug("saved query audit sink failed", exc_info=True)
