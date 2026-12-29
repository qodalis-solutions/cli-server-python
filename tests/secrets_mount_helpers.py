"""A backend whose content and failures a test sets, for the mount tests."""

from __future__ import annotations

import copy
from dataclasses import replace
from typing import Any, Optional

from qodalis_cli_server_abstractions import (
    CliSecretBackendCapabilities,
    CliSecretBackendHealth,
    CliSecretBackendItem,
    CliSecretBackendVersion,
    ICliSecretBackend,
)
from qodalis_cli_server_abstractions.config import CliConfigSettingDefinition, CliConfigValidation

TOKEN = "tok-super-secret-0001"


class Log:
    def debug(self, *a: Any) -> None: ...
    info = warning = warn = error = debug


class FakeClient:
    def __init__(self, backend: "FakeBackend", settings: dict[str, Any], with_versions: bool = True) -> None:
        self.b, self.settings = backend, settings
        if not with_versions:
            self.versions = None  # type: ignore[assignment]
            self.get_version = None  # type: ignore[assignment]

    def _guard(self, what: str) -> None:
        self.b.calls.append(what)
        if self.b.fail:
            raise RuntimeError(f"{self.b.fail} (token {self.settings.get('token')})")

    async def health(self) -> CliSecretBackendHealth:
        self._guard("health")
        return CliSecretBackendHealth(ok=True, server_version="1.2.3")

    async def list(self, prefix: str = "") -> list[CliSecretBackendItem]:
        self._guard("list")
        if self.b.hang:
            import asyncio

            await asyncio.sleep(3600)
        return [copy.deepcopy(i) for i in self.b.items.values()]

    async def get(self, name: str) -> Optional[CliSecretBackendItem]:
        self._guard(f"get {name}")
        i = self.b.items.get(name)
        return copy.deepcopy(i) if i else None

    async def put(self, name: str, item: dict[str, Any]) -> None:
        self._guard(f"put {name}")
        before = self.b.items.get(name)
        self.b.items[name] = CliSecretBackendItem(
            name=name, type=item["type"], value=item.get("value"), fields=item.get("fields"), version=((before.version if before else 0) or 0) + 1,
            updated_at="2026-12-29T10:00:00.000Z",
        )

    async def delete(self, name: str) -> bool:
        self._guard(f"delete {name}")
        return self.b.items.pop(name, None) is not None

    async def versions(self, name: str) -> list[CliSecretBackendVersion]:
        self._guard(f"versions {name}")
        v = (self.b.items[name].version if name in self.b.items else 0) or 0
        return [CliSecretBackendVersion(version=v - i, current=i == 0, created_at="2026-12-29T10:00:00.000Z") for i in range(v)]

    async def get_version(self, name: str, version: int) -> Optional[CliSecretBackendItem]:
        self._guard(f"getVersion {name}")
        i = self.b.items.get(name)
        return replace(copy.deepcopy(i), version=version) if i and version <= (i.version or 1) else None


class FakeBackend(ICliSecretBackend):
    id = "fake"
    title = "Fake vault"

    def __init__(self, id: str = "fake", versions: bool = True) -> None:  # noqa: A002
        self.id = id
        self.settings = [
            CliConfigSettingDefinition(key="address", label="Address", type="string", default="", validation=CliConfigValidation(required=True)),
            CliConfigSettingDefinition(key="token", label="Token", type="secret", default=None, validation=CliConfigValidation(required=True)),
        ]
        self.capabilities = CliSecretBackendCapabilities(write=True, versions=versions, list=True)
        self.items: dict[str, CliSecretBackendItem] = {}
        self.fail: Optional[str] = None
        self.hang = False
        self.calls: list[str] = []
        self.connects: list[dict[str, Any]] = []
        self._versions = versions

    def connect(self, settings: dict[str, Any], context: Any) -> FakeClient:
        self.connects.append(dict(settings))
        return FakeClient(self, settings, self._versions)

    def set(self, name: str, **item: Any) -> None:
        item.setdefault("version", 1)
        item.setdefault("updated_at", "2026-12-28T09:00:00.000Z")
        self.items[name] = CliSecretBackendItem(name=name, **item)
