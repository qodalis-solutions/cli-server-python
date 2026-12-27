"""What a source is and can do: its kind, the words it uses for its things, and its capabilities for a caller."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from qodalis_cli_server_abstractions import (
    DataExplorerCapabilities,
    DataExplorerKind,
    DataExplorerTerms,
    provider_implements,
)

from .data_explorer_policy import can_export


def _language(options: Any) -> str:
    language = getattr(options, "language", "sql")
    return str(getattr(language, "value", language))


def kind_of(options: Any) -> DataExplorerKind:
    """What a source is, when its options do not say: derived from the language."""
    kind = getattr(options, "kind", None)
    if kind:
        return kind  # type: ignore[no-any-return]
    language = _language(options)
    if language == "sql":
        return "relational"
    if language in ("json", "shell"):
        return "document"
    if language == "redis":
        return "keyvalue"
    if language == "elasticsearch":
        return "search"
    return "other"


def terms_of(options: Any) -> DataExplorerTerms:
    """The words a source uses for its things, when its options do not say: derived from its kind.  PostgreSQL and
    SQL Server have schemas inside a database, so their ``namespace`` is ``schema``; MySQL and SQLite have none."""
    terms = getattr(options, "terms", None)
    if terms:
        return terms  # type: ignore[no-any-return]
    kind = kind_of(options)
    if kind == "relational":
        if getattr(options, "dialect", None) in ("postgres", "mssql"):
            return DataExplorerTerms(object="table", field="column", namespace="schema")
        return DataExplorerTerms(object="table", field="column")
    if kind == "document":
        return DataExplorerTerms(object="collection", field="field")
    if kind == "keyvalue":
        return DataExplorerTerms(object="key", field="field")
    if kind == "search":
        return DataExplorerTerms(object="index", field="field")
    return DataExplorerTerms(object="object", field="field")


@dataclass
class DataExplorerCapabilityExtras:
    """What the server knows about saved queries, which the executor does not hold."""

    #: The server has the saved query store.
    saved_queries: bool = False
    #: The caller may write shared saved queries.
    manage_saved_queries: bool = False


def capabilities_of(provider: Any, options: Any, caller: Any, extras: DataExplorerCapabilityExtras | None = None) -> DataExplorerCapabilities:
    """What a source can do for a caller.  Each optional provider member that exists switches its capability on; the
    provider's own ``capabilities`` adds what the members cannot say (the browse mode, whether it sorts, how it
    cancels)."""
    extras = extras or DataExplorerCapabilityExtras()
    declared: dict[str, Any] = dict(getattr(provider, "capabilities", None) or {})
    has_browse = provider_implements(provider, "browse_object_async")
    browse: Any = False
    if has_browse:
        browse = "page" if declared.get("browse") is None else declared["browse"]
    return DataExplorerCapabilities(
        objects=provider_implements(provider, "list_objects_async") or provider_implements(provider, "get_schema_async"),
        describe=provider_implements(provider, "describe_object_async") or provider_implements(provider, "get_schema_async"),
        browse=browse,
        browse_sort=has_browse and declared.get("browse_sort") is True,
        count=provider_implements(provider, "count_object_async"),
        explain=provider_implements(provider, "explain_async"),
        cancel=declared.get("cancel") or "request",
        multiple_results=provider_implements(provider, "execute_batch_async"),
        parameters=declared["parameters"] if declared.get("parameters") is not None else _language(options) == "sql",
        export=can_export(options, caller),
        saved_queries=extras.saved_queries,
        manage_saved_queries=extras.manage_saved_queries,
        relations=provider_implements(provider, "list_relations_async") and getattr(options, "relations", None) is not False,
        access=provider_implements(provider, "describe_access_async") and getattr(options, "access", None) is not False,
    )
