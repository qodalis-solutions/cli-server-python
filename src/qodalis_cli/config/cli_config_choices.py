"""The choice providers of a server (``builder.choices``): lists a setting picks its value from (``choices={"provider": id}``).  The core registers
``permissions``, ``mcp-tools``, ``cache-namespaces``, ``time-zones``, ``connections``, ``secrets`` and ``data-sources``; plugins register theirs with
``add_choice_provider`` (or the ``choices`` of their mountable result).  A provider registered with a permission answers an empty list to a caller without it."""

from __future__ import annotations

from typing import Any, Optional

from qodalis_cli_server_abstractions.config import (
    CLI_CONFIG_CHOICE_PROVIDER_ID,
    CliChoiceProviderOptions,
    CliConfigChoice,
    CliConfigChoiceProvider,
    CliConfigChoiceRequest,
    maybe_await,
)

#: The most options one answer carries.
CLI_CONFIG_CHOICES_MAX = 50


class CliConfigChoices:
    """The registered choice providers."""

    def __init__(self) -> None:
        self._providers: dict[str, tuple[CliConfigChoiceProvider, list[str], Any]] = {}

    def add(self, id: str, provider: CliConfigChoiceProvider, options: Any = None) -> None:  # noqa: A002
        """Registers a provider.  Raises ``ValueError`` on an invalid id or one already taken (unless ``options.replace``)."""
        opts = CliChoiceProviderOptions.of(options)
        if not isinstance(id, str) or not CLI_CONFIG_CHOICE_PROVIDER_ID.match(id):
            raise ValueError(f"invalid choice provider id: {id}")
        if not callable(provider):
            raise ValueError(f"invalid choice provider: {id}")
        if id in self._providers and not opts.replace:
            raise ValueError(f"choice provider already registered: {id}")
        self._providers[id] = (provider, opts.permissions, opts.has if callable(opts.has) else None)

    async def offers(self, id: str, value: str, request: CliConfigChoiceRequest) -> bool:  # noqa: A002
        """Whether the provider offers exactly the value (an option that is not disabled): its own ``has`` when it has one, else its whole answer scanned
        without the cap of 50 (asked with the value as ``q``, then without).  A caller without the provider's permission gets False, as from ``list``."""
        entry = self._providers.get(id)
        if entry is None:
            raise ValueError(f"unknown choice provider: {id}")
        provider, permissions, has = entry
        caller = request.caller
        if permissions and caller is not None and not any(caller.has_permission(p) for p in permissions):
            return False
        if has is not None:
            return (await maybe_await(has(value, CliConfigChoiceRequest(q=request.q, params=dict(request.params), caller=request.caller)))) is True

        def found(raw: Any) -> bool:
            for item in raw or []:
                c = CliConfigChoice.of(item)
                if c is not None and c.value == value and c.disabled is not True:
                    return True
            return False

        if found(await maybe_await(provider(CliConfigChoiceRequest(q=value, params=dict(request.params), caller=request.caller)))):
            return True
        return found(await maybe_await(provider(CliConfigChoiceRequest(q=None, params=dict(request.params), caller=request.caller))))

    async def lookup(self, id: str, q: Optional[str] = None) -> list[CliConfigChoice]:  # noqa: A002
        """The options of a provider for no caller in particular, unfiltered by permission and not capped: to name ids (labels), never to show a list."""
        entry = self._providers.get(id)
        if entry is None:
            return []
        raw = await maybe_await(entry[0](CliConfigChoiceRequest(q=q, params={}, caller=None)))
        return [c for c in (CliConfigChoice.of(i) for i in raw or []) if c is not None]

    def permissions_of(self, id: str) -> list[str]:  # noqa: A002
        """The permissions of which the caller needs any one (empty: a signed-in caller is enough)."""
        entry = self._providers.get(id)
        return list(entry[1]) if entry else []

    def has(self, id: str) -> bool:  # noqa: A002
        return id in self._providers

    @property
    def ids(self) -> list[str]:
        """The registered ids, sorted."""
        return sorted(self._providers)

    async def list(self, id: str, request: CliConfigChoiceRequest) -> tuple[list[CliConfigChoice], int]:  # noqa: A002
        """The provider's options for the request, filtered by ``q`` (case-insensitive, in ``value`` and ``label``), at most 50, with how many
        matched.  Raises ``KeyError``-free ``ValueError``: ``unknown choice provider: <id>``."""
        entry = self._providers.get(id)
        if entry is None:
            raise ValueError(f"unknown choice provider: {id}")
        provider, permissions, _has = entry
        caller = request.caller
        if permissions and caller is not None and not any(caller.has_permission(p) for p in permissions):
            return [], 0
        raw = await maybe_await(provider(CliConfigChoiceRequest(q=request.q, params=dict(request.params), caller=request.caller)))
        q: Optional[str] = request.q.strip().lower() if request.q else None
        matching: list[CliConfigChoice] = []
        for item in raw or []:
            choice = CliConfigChoice.of(item)
            if choice is None:
                continue
            if q and q not in choice.value.lower() and q not in (choice.label or "").lower():
                continue
            matching.append(choice)
        return matching[:CLI_CONFIG_CHOICES_MAX], len(matching)
