"""SPA-aware static file serving.

Starlette's ``StaticFiles(html=True)`` only maps ``/`` to ``index.html``.
For a single-page application we need *all* non-file routes to fall back to
``index.html`` so that the client-side router can handle them.
"""

from __future__ import annotations

import os

from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response
from qodalis_server_abstractions.http_cache import QdCacheControl
from qodalis_server_abstractions.static_compression import QdCompressedStaticFiles, QdStaticCompression
from starlette.types import Scope

THEME_PATH = "theme.json"


class SPAStaticFiles(QdCompressedStaticFiles):
    """StaticFiles subclass that falls back to ``index.html`` for missing paths.

    This enables client-side routing: any request that doesn't match a real
    file (e.g. ``/login``, ``/settings``) is served the SPA shell
    so the JS router can take over.

    ``theme.json`` (the Console's color scheme) is answered from
    *theme_json* instead of the directory.
    """

    def __init__(
        self,
        *,
        directory: str | os.PathLike[str] | None = None,
        html: bool = False,
        theme_json: bytes | None = None,
        compression: QdStaticCompression | None = None,
    ) -> None:
        super().__init__(directory=directory, html=html, compression=compression)
        self.theme_json = theme_json

    async def get_response(self, path: str, scope: Scope) -> Response:
        """Return the static file or fall back to ``index.html`` for SPA routes."""
        if self.theme_json is not None and path == THEME_PATH:
            return Response(
                self.theme_json,
                media_type="application/json",
                headers={"Cache-Control": "no-cache"},
            )
        try:
            response = await super().get_response(path, scope)
            # Hashed assets never change under their name; the page that names them is looked at every time
            if path.startswith("assets/"):
                response.headers["Cache-Control"] = QdCacheControl.IMMUTABLE
            elif path in ("", ".", "index.html") or path.endswith("index.html"):
                response.headers["Cache-Control"] = "no-cache"
            return response
        except StarletteHTTPException as exc:
            if exc.status_code != 404:
                raise
            index = os.path.join(self.directory, "index.html")  # type: ignore[arg-type]
            if os.path.isfile(index):
                response = self.file_response(index, os.stat(index), scope)
                response.headers["Cache-Control"] = "no-cache"
                return response
            raise
