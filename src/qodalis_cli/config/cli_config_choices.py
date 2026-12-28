"""The choice providers of a server (``builder.choices``): lists a setting picks its value from (``choices={"provider": id}``).  The core registers
``permissions``, ``mcp-tools``, ``cache-namespaces``, ``time-zones``, ``secrets`` and ``connections``; plugins register theirs with ``add_choice_provider``."""

from __future__ import annotations

from typing import Optional

from qodalis_cli_server_abstractions.config import (
    CLI_CONFIG_CHOICE_PROVIDER_ID,
    CliConfigChoice,
    CliConfigChoiceProvider,
    CliConfigChoiceRequest,
    maybe_await,
)

#: The most options one answer carries.
CLI_CONFIG_CHOICES_MAX = 200


class CliConfigChoices:
    """The registered choice providers."""

    def __init__(self) -> None:
        self._providers: dict[str, CliConfigChoiceProvider] = {}

    def add(self, id: str, provider: CliConfigChoiceProvider) -> None:  # noqa: A002
        """Registers a provider.  Raises ``ValueError`` on an invalid id or one already taken."""
        if not isinstance(id, str) or not CLI_CONFIG_CHOICE_PROVIDER_ID.match(id):
            raise ValueError(f"invalid choice provider id: {id}")
        if not callable(provider):
            raise ValueError(f"invalid choice provider: {id}")
        if id in self._providers:
            raise ValueError(f"choice provider already registered: {id}")
        self._providers[id] = provider

    def has(self, id: str) -> bool:  # noqa: A002
        return id in self._providers

    @property
    def ids(self) -> list[str]:
        """The registered ids, sorted."""
        return sorted(self._providers)

    async def list(self, id: str, request: CliConfigChoiceRequest) -> tuple[list[CliConfigChoice], int]:  # noqa: A002
        """The provider's options for the request, filtered by ``q`` (case-insensitive, in ``value`` and ``label``), at most 200, with how many
        matched.  Raises ``KeyError``-free ``ValueError``: ``unknown choice provider: <id>``."""
        provider = self._providers.get(id)
        if provider is None:
            raise ValueError(f"unknown choice provider: {id}")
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
