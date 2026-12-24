"""``/api/v1/qcli/events`` (the gate requires ``events:read``)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from ..events import CliEventCatalog
from ..paging import parse_page_required, slice_page


def create_events_router(catalog: CliEventCatalog) -> APIRouter:
    """``GET /catalog?q=&page=&size=`` answers ``{ items: [{ type, description, group, source, permission?, schema?, sample? }], total }``,
    sorted by type; ``q`` matches the type and the description."""
    router = APIRouter()

    @router.get("/catalog")
    async def get_catalog(request: Request) -> dict[str, Any]:
        page, size = parse_page_required(request.query_params)
        entries = [e.to_dict() for e in catalog.search(request.query_params.get("q"))]
        return slice_page(entries, page, size)

    return router
