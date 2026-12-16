"""The public API — ``/api/qcli/content/public`` (anonymous reads of published articles; comments need a signed-in user or
the ``allowGuests`` setting), with RSS and Atom feeds and a sitemap.  Responses carry ``ETag`` and ``Cache-Control:
public, max-age`` (304 for ``If-None-Match``)."""

from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse

from .common import CONTENT_PUBLIC_PREFIX, bad
from .feeds import FEED_SIZE, SITEMAP_LIMIT, atom, rss, sitemap
from .http import actor_of, cached, guarded, json_body, json_bytes
from .service import ContentService


def _int(value: Optional[str], default: int, name: str) -> int:
    if value in (None, ""):
        return default
    try:
        return int(value)
    except ValueError:
        raise bad(f"{name} must be a whole number", name) from None


def create_public_router(service: ContentService) -> APIRouter:
    async def ready() -> None:
        await service.ready()

    router = APIRouter(dependencies=[Depends(ready)])

    def get(path: str) -> Any:
        """A public GET route (HEAD works too)."""
        return router.api_route(path, methods=["GET", "HEAD"])

    def reply(request: Request, value: Any, status: int = 200) -> Response:
        return cached(request, json_bytes(value), "application/json", service.cache_max_age, status)

    def origin(request: Request) -> str:
        return service.public_api_base_url or str(request.base_url).rstrip("/")

    def link_of(request: Request) -> Any:
        base = service.public_base_url
        if base:
            return lambda a: f"{base}/{a['slug']}"
        return lambda a: f"{origin(request)}{CONTENT_PUBLIC_PREFIX}/articles/{a['slug']}"

    @get("/articles")
    @guarded
    async def list_articles(request: Request) -> Any:
        params: dict[str, Any] = {k: v for k, v in request.query_params.items() if not k.startswith("taxonomy.")}
        params["terms"] = {k[len("taxonomy."):]: v for k, v in request.query_params.items() if k.startswith("taxonomy.") and v}
        for private in ("status", "source"):
            params.pop(private, None)
        return reply(request, await service.list_public_articles(params))

    @get("/articles/{slug}")
    @guarded
    async def get_article(slug: str, request: Request) -> Any:
        article = await service.public_article(slug)
        if article is None:
            current = await service.public_redirect_target(slug)
            if current is not None:
                return RedirectResponse(f"{CONTENT_PUBLIC_PREFIX}/articles/{current}", status_code=301,
                                        headers={"Cache-Control": f"public, max-age={service.cache_max_age}"})
            return JSONResponse({"error": "article not found", "code": "article_not_found"}, status_code=404, headers={"Cache-Control": "no-store"})
        return reply(request, await service.public_view(article))

    @get("/articles/{slug}/comments")
    @guarded
    async def list_comments(slug: str, request: Request) -> Any:
        page = _int(request.query_params.get("page"), 1, "page")
        size = _int(request.query_params.get("size"), 20, "size")
        actor = actor_of(request)
        result = await service.list_public_comments(slug, page, size, actor)
        # A signed-in reader also sees their own pending comments: not shared by caches
        if actor.user_id:
            return JSONResponse(result, headers={"Cache-Control": "private, no-store"})
        return reply(request, result)

    @router.post("/articles/{slug}/comments")
    @guarded
    async def create_comment(slug: str, request: Request) -> Any:
        comment = await service.create_comment(slug, await json_body(request), actor_of(request))
        return JSONResponse(comment, status_code=201, headers={"Cache-Control": "no-store"})

    @router.patch("/comments/{comment_id}")
    @guarded
    async def edit_comment(comment_id: str, request: Request) -> Any:
        return JSONResponse(await service.edit_comment(comment_id, await json_body(request), actor_of(request)), headers={"Cache-Control": "no-store"})

    @router.delete("/comments/{comment_id}")
    @guarded
    async def delete_comment(comment_id: str, request: Request) -> Any:
        await service.delete_comment(comment_id, actor_of(request))
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    @router.post("/comments/{comment_id}/report")
    @guarded
    async def report_comment(comment_id: str, request: Request) -> Any:
        await service.report_comment(comment_id, await json_body(request), actor_of(request))
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    async def feed_parts(request: Request) -> tuple[list[dict[str, Any]], dict[str, str], Optional[str], Optional[str]]:
        language = request.query_params.get("language") or None
        category = request.query_params.get("category") or None
        articles = await service.feed_articles(language, category, FEED_SIZE)
        names = {c["id"]: c["name"] for c in await service.store.list_categories()}
        return articles, names, language, category

    @get("/feed.xml")
    @guarded
    async def feed(request: Request) -> Any:
        articles, names, language, _ = await feed_parts(request)
        home = service.public_base_url or origin(request)
        body = rss(service.feed_title, home, f"{origin(request)}{CONTENT_PUBLIC_PREFIX}/feed.xml", articles, link_of(request), names,
                   language, service.now(), service.feed_description)
        return cached(request, body, "application/rss+xml", service.cache_max_age)

    @get("/atom.xml")
    @guarded
    async def atom_feed(request: Request) -> Any:
        articles, names, language, _ = await feed_parts(request)
        home = service.public_base_url or origin(request)
        body = atom(service.feed_title, home, f"{origin(request)}{CONTENT_PUBLIC_PREFIX}/atom.xml", articles, link_of(request), names,
                    language, service.now())
        return cached(request, body, "application/atom+xml", service.cache_max_age)

    @get("/sitemap.xml")
    @guarded
    async def sitemap_xml(request: Request) -> Any:
        articles = await service.feed_articles(None, None, SITEMAP_LIMIT)
        return cached(request, sitemap(articles, link_of(request)), "application/xml", service.cache_max_age)

    return router
