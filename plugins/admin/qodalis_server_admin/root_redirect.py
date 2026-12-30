"""The server's root address opens the Console: for an app that serves only the Console.

``GET`` and ``HEAD`` of exactly ``/`` (with or without a query string) answer ``302`` to the Console's path while the setting is on; every other request,
and ``/`` itself while it is off, goes on to the host (404 when the host serves nothing there).  The setting is read on every request, so a change
applies without a restart."""

from __future__ import annotations

from typing import Any, Callable


class RootRedirect:
    """ASGI middleware: ``/`` -> ``<root_path><console_prefix>/`` (302) while ``enabled()`` is true."""

    def __init__(self, app: Any, enabled: Callable[[], bool], prefix: str = "/qd/admin",
                 owners: Callable[[], list] | None = None) -> None:
        self.owners = owners
        self.app = app
        self.enabled = enabled
        self.prefix = "/" + prefix.strip("/")

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http" and scope.get("path") == "/" and scope.get("method") in ("GET", "HEAD") and self._on() and not await self._owned(scope):
            # Behind a proxy that serves the app under a path (``root_path``) the Console is under it too
            target = (scope.get("root_path") or "").rstrip("/") + self.prefix + "/"
            await send({"type": "http.response.start", "status": 302, "headers": [
                (b"location", target.encode("latin-1")), (b"content-length", b"0"), (b"cache-control", b"no-store"),
            ]})
            await send({"type": "http.response.body", "body": b""})
            return
        await self.app(scope, receive, send)

    def _on(self) -> bool:
        try:
            return self.enabled() is True
        except Exception:  # noqa: BLE001 - a setting that cannot be read leaves the root to the host
            return False

    async def _owned(self, scope: Any) -> bool:
        """A plugin that serves a site at the root (service ``server.root``, ``owners``) wins over the redirect."""
        for owns in (self.owners() if self.owners else []):
            try:
                if await owns(scope):
                    return True
            except Exception:  # noqa: BLE001 - an owner that fails does not own
                continue
        return False
