"""What the flows and tasks plugins know of each other.  Neither plugin imports the other: each finds the other's shared service by name
(``tasks``, ``flows``) and uses only these shapes.

A My work item is a dict ``{kind, id, title, subtitle, url, dueAt, priority, state, source, createdAt}`` (``priority``: ``none``, ``low``,
``medium``, ``high``, ``urgent`` or ``None``).  A provider is any object with ``source``, ``kinds``, ``async list(user, query)``, ``async
count(user)`` and, optionally, ``invalidate_on`` (event types that change its counts: the tasks plugin drops its cached My work counts when one
is published); ``user`` has ``user_id``, ``user_name``, ``permissions`` and ``can(permission)``."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional, Protocol

MyWorkItem = dict[str, Any]


class MyWorkUser(Protocol):
    user_id: Optional[str]
    user_name: Optional[str]
    permissions: Optional[list[str]]

    def can(self, permission: str) -> bool: ...


@dataclass
class MyWorkProvider:
    """What another plugin registers with ``tasks.my_work.register(...)`` (the flows plugin: kind ``approval``).  A provider that fails or takes
    more than 2 seconds is left out of the answer and named in ``unavailable``."""

    source: str
    kinds: list[str]
    list: Callable[[Any, dict[str, Any]], Awaitable[list[MyWorkItem]]]
    count: Callable[[Any], Awaitable[dict[str, int]]]
    invalidate_on: list[str] = field(default_factory=list)


class TasksMyWorkPort(Protocol):
    """The part of the shared service ``tasks`` that other plugins use: ``my_work.register(provider)`` answers the function that removes it."""

    my_work: Any


class FlowsNamesPort(Protocol):
    """The part of the shared service ``flows`` that the tasks plugin uses: names of flows, and the end of a flow's waits."""

    async def flow_names(self, ids: list[str]) -> dict[str, str]: ...

    async def when_ready(self) -> None:
        """Resolves when the flows store is opened and migrated; raises when it could not be opened.  The tasks plugin asks which member flows exist only after it."""

    async def fail_event_waits(self, flow_id: str, step_type: str, error: dict[str, str], filter: Optional[Callable[[dict[str, Any]], bool]] = None) -> int: ...
