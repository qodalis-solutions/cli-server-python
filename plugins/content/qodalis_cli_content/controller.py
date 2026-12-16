"""The admin API — ``/api/v1/qcli/content`` (CLI authentication; the permissions are in the plugin docs)."""

from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse

from .common import ContentError, bad
from .http import actor_of, guarded, json_body
from .service import ContentService, article_json


def _int(value: str, name: str) -> int:
    try:
        return int(value)
    except ValueError:
        raise bad(f"{name} must be a whole number", name) from None


def _http_params(request: Request) -> dict[str, str]:
    """The query of a list request without ``skip`` / ``take``: over HTTP a list pages with ``page`` and ``size`` only (the terminal
    commands pass ``skip`` / ``take`` themselves)."""
    return {k: v for k, v in request.query_params.items() if k not in ("skip", "take")}


def create_content_router(service: ContentService) -> APIRouter:
    async def ready() -> None:
        await service.ready()

    router = APIRouter(dependencies=[Depends(ready)])

    def ok(value: Any, status: int = 200) -> JSONResponse:
        return JSONResponse(value, status_code=status)

    # -- articles ---------------------------------------------------------------------------------------------------

    @router.get("/articles")
    @guarded
    async def list_articles(request: Request) -> Any:
        params: dict[str, Any] = {k: v for k, v in _http_params(request).items() if not k.startswith("taxonomy.")}
        params["terms"] = {k[len("taxonomy."):]: v for k, v in request.query_params.items() if k.startswith("taxonomy.") and v}
        return ok(await service.list_articles(params))

    @router.post("/articles")
    @guarded
    async def create_article(request: Request) -> Any:
        return ok(await service.article_view(await service.create_article(await json_body(request), actor_of(request))), 201)

    # Declared before ``/articles/{id}``
    @router.post("/articles/bulk")
    @guarded
    async def bulk_articles(request: Request) -> Any:
        body = await json_body(request)
        body = body if isinstance(body, dict) else {}
        return ok(await service.bulk_articles(body.get("ids"), body.get("action"), actor_of(request)))

    @router.get("/articles/{article_id}")
    @guarded
    async def get_article(article_id: str) -> Any:
        article = await service.find_article(article_id)
        body = await service.article_view(article)
        if article.get("redirectedFrom"):
            body["redirectedFrom"] = article["redirectedFrom"]
        return ok(body)

    @router.put("/articles/{article_id}")
    @guarded
    async def update_article(article_id: str, request: Request) -> Any:
        return ok(await service.article_view(await service.update_article(article_id, await json_body(request), actor_of(request))))

    @router.delete("/articles/{article_id}")
    @guarded
    async def delete_article(article_id: str, request: Request) -> Any:
        await service.delete_article(article_id, actor_of(request))
        return Response(status_code=204)

    @router.get("/articles/{article_id}/revisions")
    @guarded
    async def list_revisions(article_id: str, request: Request) -> Any:
        return ok(await service.list_revisions(article_id, _http_params(request)))

    @router.get("/articles/{article_id}/revisions/{revision}")
    @guarded
    async def get_revision(article_id: str, revision: str) -> Any:
        return ok(await service.get_revision(article_id, _int(revision, "revision")))

    @router.post("/articles/{article_id}/revisions/{revision}/restore")
    @guarded
    async def restore_revision(article_id: str, revision: str, request: Request) -> Any:
        return ok(await service.article_view(await service.restore_revision(article_id, _int(revision, "revision"), actor_of(request))))

    # -- categories and taxonomies ----------------------------------------------------------------------------------

    @router.get("/categories")
    @guarded
    async def list_categories(request: Request) -> Any:
        return ok(await service.list_categories(_http_params(request)))

    @router.post("/categories")
    @guarded
    async def create_category(request: Request) -> Any:
        return ok(await service.create_category(await json_body(request), actor_of(request)), 201)

    @router.put("/categories/{category_id}")
    @guarded
    async def update_category(category_id: str, request: Request) -> Any:
        return ok(await service.update_category(category_id, await json_body(request), actor_of(request)))

    @router.delete("/categories/{category_id}")
    @guarded
    async def delete_category(category_id: str, request: Request) -> Any:
        await service.delete_category(category_id, actor_of(request))
        return Response(status_code=204)

    @router.get("/taxonomies")
    @guarded
    async def list_taxonomies(request: Request) -> Any:
        return ok(await service.list_taxonomies(_http_params(request)))

    @router.get("/taxonomies/{key}/values")
    @guarded
    async def list_taxonomy_values(key: str, request: Request) -> Any:
        return ok(await service.list_taxonomy_values(key, _http_params(request)))

    # -- sources ----------------------------------------------------------------------------------------------------

    @router.get("/sources")
    @guarded
    async def list_sources(request: Request) -> Any:
        return ok(await service.list_sources(_http_params(request)))

    @router.post("/sources")
    @guarded
    async def create_source(request: Request) -> Any:
        return ok(await service.create_source(await json_body(request), actor_of(request)), 201)

    @router.get("/sources/{source_id}")
    @guarded
    async def get_source(source_id: str) -> Any:
        from .service import source_json

        return ok(source_json(await service.get_source(source_id)))

    @router.put("/sources/{source_id}")
    @guarded
    async def update_source(source_id: str, request: Request) -> Any:
        return ok(await service.update_source(source_id, await json_body(request), actor_of(request)))

    @router.delete("/sources/{source_id}")
    @guarded
    async def delete_source(source_id: str, request: Request) -> Any:
        await service.delete_source(source_id, actor_of(request))
        return Response(status_code=204)

    @router.post("/sources/{source_id}/fetch")
    @guarded
    async def fetch_source(source_id: str, request: Request) -> Any:
        return ok(await service.fetch_source(source_id, actor_of(request)))

    # -- comments ---------------------------------------------------------------------------------------------------

    @router.get("/comments")
    @guarded
    async def list_comments(request: Request) -> Any:
        return ok(await service.list_comments(_http_params(request)))

    @router.post("/comments/bulk")
    @guarded
    async def bulk_comments(request: Request) -> Any:
        body = await json_body(request)
        body = body if isinstance(body, dict) else {}
        return ok(await service.bulk_comments(body.get("ids"), body.get("action"), actor_of(request)))

    # -- settings and stats -----------------------------------------------------------------------------------------

    @router.get("/settings")
    @guarded
    async def get_settings() -> Any:
        return ok(await service.get_settings())

    @router.put("/settings")
    @guarded
    async def put_settings(request: Request) -> Any:
        return ok(await service.update_settings(await json_body(request), actor_of(request)))

    @router.get("/stats")
    @guarded
    async def stats() -> Any:
        return ok(await service.stats())

    return router
