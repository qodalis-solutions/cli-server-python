"""A config store whose reads can be held back, to put a save in the middle of a reload (contract 36 tests)."""

from __future__ import annotations

import asyncio
from typing import Any, Callable, Optional

from qodalis_cli_server_abstractions.config import CliConfigStoredSection, ICliConfigStore


class HeldStore(ICliConfigStore):
    """A store whose reads can be held back, to put a save in the middle of a reload."""

    source = "runtime"

    def __init__(self) -> None:
        self.values: dict[str, Any] = {}
        self.version = 1
        self.gates: list[asyncio.Event] = []
        self.hold = False

    async def read(self, provider: str, section: str) -> CliConfigStoredSection:
        snapshot = CliConfigStoredSection(values=dict(self.values), version=self.version)
        if self.hold:
            gate = asyncio.Event()
            self.gates.append(gate)
            await gate.wait()
        return snapshot

    async def write(self, provider: str, section: str, changes: dict, expected_version: Optional[int] = None) -> CliConfigStoredSection:
        for key, value in changes.items():
            if value is None:
                self.values.pop(key, None)
            else:
                self.values[key] = value
        self.version += 1
        return CliConfigStoredSection(values=dict(self.values), version=self.version)


async def until(condition: Callable[[], bool]) -> None:
    async def poll() -> None:
        while not condition():
            await asyncio.sleep(0)

    await asyncio.wait_for(poll(), 5)
