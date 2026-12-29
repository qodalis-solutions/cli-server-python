"""Abstract base class for Data Explorer providers."""

from __future__ import annotations

import abc
from typing import Any, Awaitable, Callable

from .data_explorer_relations import (
    DataExplorerAccessRequest,
    DataExplorerAccessResult,
    DataExplorerRelationsRequest,
    DataExplorerRelationsResult,
)
from .data_explorer_types import (
    DataExplorerBrowseRequest,
    DataExplorerBrowseResult,
    DataExplorerExecutionContext,
    DataExplorerObject,
    DataExplorerObjectDetails,
    DataExplorerObjectsPage,
    DataExplorerObjectsRequest,
    DataExplorerOperationContext,
    DataExplorerPlan,
    DataExplorerResult,
    DataExplorerResultSet,
    DataExplorerProviderOptions,
    DataExplorerSchemaResult,
)

#: The members a provider may leave unimplemented (``IDataExplorerProvider`` raises ``NotImplementedError``
#: for them); see :func:`provider_implements`.
OPTIONAL_PROVIDER_MEMBERS = (
    "list_objects_async",
    "resolve_object_async",
    "describe_object_async",
    "browse_object_async",
    "count_object_async",
    "explain_async",
    "execute_batch_async",
    "export_rows_async",
    "list_relations_async",
    "describe_access_async",
)


class IDataExplorerProvider(abc.ABC):
    """Interface for data explorer providers that execute queries against a
    data source and return structured results."""

    #: The provider can only read, whatever the query (e.g. a read-only API),
    #: so the server skips its read-only query checks for read-only sources.
    read_only_queries: bool = False

    def quote_name(self, name: str) -> str:
        """A table or column name quoted for this source's SQL, used when the
        server fixes the case of a name a query wrote without quotes
        (``DataExplorerProviderOptions.fix_name_case``).  Default: double
        quotes (ANSI)."""
        return '"' + name.replace('"', '""') + '"'

    async def dispose_async(self) -> None:
        """Closes what the provider holds open (pools, clients, worker threads).  Called when its source is changed or removed and when the server shuts
        down; a later call may open them again.  Default: nothing is held."""
        return None

    @abc.abstractmethod
    async def execute_async(
        self, context: DataExplorerExecutionContext
    ) -> DataExplorerResult:
        """Execute a query against the data source.

        Args:
            context: The execution context containing the query and parameters.

        Returns:
            The query result including rows and metadata.
        """
        ...

    async def get_schema_async(
        self, options: DataExplorerProviderOptions
    ) -> DataExplorerSchemaResult | None:
        """Return schema information. Override to support schema introspection."""
        return None

    #: What the provider can do beyond what the server derives from the members it
    #: implements, as a partial ``DataExplorerCapabilities`` by field name (for
    #: example ``{"cancel": "database"}`` when a running query is stopped on the database).
    capabilities: dict[str, Any] | None = None

    # The members below are optional.  A provider overrides the ones it supports and
    # leaves the rest: the default raises ``NotImplementedError``, which the server
    # never reaches because :func:`provider_implements` tells it the member is not
    # overridden.  The names map one to one from the Node reference
    # (``listObjectsAsync`` is ``list_objects_async``).

    async def list_objects_async(
        self, request: DataExplorerObjectsRequest, context: DataExplorerOperationContext
    ) -> DataExplorerObjectsPage:
        """List the source's objects, one page.  Without it the server lists them
        from ``get_schema_async``.  Return a page whose ``source`` the server fills in."""
        raise NotImplementedError

    async def resolve_object_async(
        self, name: str, context: DataExplorerOperationContext
    ) -> DataExplorerObject | None:
        """Find one object by its exact name without listing the source (for a source
        with too many objects to list, such as Redis keys).  The server prefers it to
        ``list_objects_async`` when it resolves the name a client sent, and checks
        ``allowed_objects`` on the result itself.  Return ``None`` when the source has
        no such object; the returned object's ``name`` must be the name asked for.
        The name is never trusted: do not splice it into a query."""
        raise NotImplementedError

    async def describe_object_async(
        self, obj: DataExplorerObject, context: DataExplorerOperationContext
    ) -> DataExplorerObjectDetails:
        """Describe one object the source lists (fields, indexes, references,
        properties).  The server fills in ``source``, ``object`` and ``sample``."""
        raise NotImplementedError

    async def browse_object_async(
        self,
        obj: DataExplorerObject,
        request: DataExplorerBrowseRequest,
        fields: list[str] | None,
        context: DataExplorerOperationContext,
    ) -> DataExplorerBrowseResult:
        """Read a page of an object's rows.  The provider quotes names itself;
        ``fields`` are the names ``describe`` lists, or ``None`` for all."""
        raise NotImplementedError

    async def count_object_async(
        self, obj: DataExplorerObject, context: DataExplorerOperationContext
    ) -> tuple[int, bool]:
        """Count the rows of an object.  Returns ``(count, estimated)``."""
        raise NotImplementedError

    async def explain_async(self, context: DataExplorerExecutionContext) -> DataExplorerPlan:
        """Explain a query without running it.  The server fills in ``source``."""
        raise NotImplementedError

    async def execute_batch_async(
        self, context: DataExplorerExecutionContext, statements: list[str]
    ) -> list[DataExplorerResultSet]:
        """Run several statements of a script, one result set each, in order, stopping
        at the first failure.  To report a failure, raise an error whose ``results``
        attribute holds the result sets of the statements that completed; the server
        answers them with the error."""
        raise NotImplementedError

    async def export_rows_async(
        self,
        context: DataExplorerExecutionContext,
        on_rows: Callable[[list[str] | None, list[Any]], Awaitable[None]],
    ) -> None:
        """Stream the rows of a query for an export, in chunks, instead of one capped
        result.  ``context.max_rows`` is the export limit; call ``on_rows(columns, rows)``
        with each chunk."""
        raise NotImplementedError


    async def list_relations_async(
        self, request: "DataExplorerRelationsRequest", context: DataExplorerOperationContext
    ) -> "DataExplorerRelationsResult":
        """List the objects of the source with their fields and every relation (foreign key) among them, from the
        catalog with one query per kind of thing (never one per table).  Answer everything unfiltered, objects named
        as ``list_objects_async`` names them: the server applies ``allowed_objects``, ``namespace``, ``q``, the limit,
        the field cap and the masks."""
        raise NotImplementedError

    async def describe_access_async(
        self, request: "DataExplorerAccessRequest", context: DataExplorerOperationContext
    ) -> "DataExplorerAccessResult":
        """Say who the source connects as and what that account may do.  ``request.objects()`` lists the objects the
        source lists for the caller; ``request.allowed(object)`` tells whether ``allowed_objects`` allows one.  A catalog
        call that fails becomes ``unknown`` plus a note (:func:`attempt_access`), not an exception."""
        raise NotImplementedError


def provider_implements(provider: Any, member: str) -> bool:
    """Whether ``provider`` overrides the optional ``member`` (one of
    :data:`OPTIONAL_PROVIDER_MEMBERS`) instead of inheriting the default that raises.
    A provider that is not an ``IDataExplorerProvider`` (a duck-typed one) implements
    a member when it has a callable attribute of that name; so does one that assigns the member on the instance."""
    # A member assigned on the instance (a provider that wraps or patches another) is an implementation too
    if callable(getattr(provider, "__dict__", {}).get(member)):
        return True
    own = getattr(type(provider), member, None)
    if own is None:
        return callable(getattr(provider, member, None))
    return own is not getattr(IDataExplorerProvider, member, None)
