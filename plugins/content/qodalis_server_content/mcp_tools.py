"""MCP tools of the content plugin (``content_*``), registered on the server's MCP tool registry when the plugin is
mounted.  Imported lazily (needs ``qodalis_server``).  The tools that change something are left out in read-only mode."""

from __future__ import annotations

import json
from typing import Any, Awaitable, Callable

from qodalis_server.mcp import McpCallContext, McpTool, McpToolResult, object_schema

from .common import COMMENTS_MODERATE, CONTENT_PUBLISH, CONTENT_READ, CONTENT_SOURCES, CONTENT_WRITE, ContentError
from .http import actor_from_auth
from .service import ContentService, article_json

READ_ONLY = {"readOnlyHint": True}
DESTRUCTIVE = {"destructiveHint": True}

Handler = Callable[[dict[str, Any], McpCallContext], Awaitable[McpToolResult]]


def _guarded(fn: Handler) -> Handler:
    async def call(args: dict[str, Any], context: McpCallContext) -> McpToolResult:
        try:
            return await fn(args, context)
        except ContentError as exc:
            return McpToolResult.error(exc.message)
        except Exception as exc:  # noqa: BLE001 - the tool's error
            return McpToolResult.error(str(exc))

    return call


def _json(value: Any) -> McpToolResult:
    return McpToolResult(text=json.dumps(value, indent=2, ensure_ascii=False), structured=value)


class ContentMcpToolProvider:
    """``content_articles_list``, ``content_article_get``, ``content_comments_queue`` (reads);
    ``content_articles_update_status``, ``content_comments_moderate``, ``content_sources_fetch`` (changes)."""

    name = "content"

    def __init__(self, service: ContentService) -> None:
        self.service = service

    def get_tools(self, context: McpCallContext) -> list[McpTool]:
        s = self.service

        async def articles_list(args: dict[str, Any], _: McpCallContext) -> McpToolResult:
            await s.ready()
            params = {k: args.get(k) for k in ("status", "kind", "language", "category", "tag", "source", "q", "page", "size", "sort")}
            return _json(await s.list_articles(params))

        async def article_get(args: dict[str, Any], _: McpCallContext) -> McpToolResult:
            await s.ready()
            article = await s.find_article(str(args.get("id") or args.get("slug") or ""))
            return _json(article_json(article))

        async def update_status(args: dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            await s.ready()
            status = args.get("status")
            body: dict[str, Any] = {"status": status}
            if args.get("publishAt"):
                body["publishAt"] = args["publishAt"]
            article = await s.update_article(str(args.get("id") or ""), body, actor_from_auth(ctx.auth))
            return _json(article_json(article, summary=True))

        async def comments_queue(args: dict[str, Any], _: McpCallContext) -> McpToolResult:
            await s.ready()
            return _json(await s.list_comments({"status": args.get("status") or "pending", "articleId": args.get("articleId"),
                                                "page": args.get("page"), "size": args.get("size")}))

        async def comments_moderate(args: dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            await s.ready()
            return _json(await s.bulk_comments(args.get("ids"), args.get("action"), actor_from_auth(ctx.auth)))

        async def sources_fetch(args: dict[str, Any], ctx: McpCallContext) -> McpToolResult:
            await s.ready()
            result = await s.fetch_source(str(args.get("id") or ""), actor_from_auth(ctx.auth))
            return McpToolResult(text=json.dumps(result), structured=result, is_error=bool(result.get("error")))

        statuses = {"type": "string", "description": "draft, scheduled, published, hidden or archived"}
        return [
            McpTool(
                "content_articles_list",
                "Articles and news links of every status, newest change first (filters: status, kind, language, category, tag, source, q; paged)",
                object_schema({
                    "status": statuses, "kind": {"type": "string", "description": "article or link"},
                    "language": {"type": "string"}, "category": {"type": "string", "description": "A category id or slug"},
                    "tag": {"type": "string"}, "source": {"type": "string", "description": "An importer source id"},
                    "q": {"type": "string", "description": "Search the title, excerpt and body"},
                    "page": {"type": "integer", "default": 1}, "size": {"type": "integer", "default": 20, "description": "At most 100"},
                    "sort": {"type": "string", "description": "publishedAt, -publishedAt, updatedAt, -updatedAt or title"},
                }),
                _guarded(articles_list), [CONTENT_READ], dict(READ_ONLY),
            ),
            McpTool(
                "content_article_get",
                "One article with its body, SEO fields, categories, tags, taxonomy terms and revision, by id or slug",
                object_schema({"id": {"type": "string", "description": "The article id, or its slug"}}, ["id"]),
                _guarded(article_get), [CONTENT_READ], dict(READ_ONLY),
            ),
            McpTool(
                "content_articles_update_status",
                "Changes an article's status: publish, schedule (with publishAt), hide (never public, never re-imported), archive or draft",
                object_schema({
                    "id": {"type": "string", "description": "The article id"}, "status": statuses,
                    "publishAt": {"type": "string", "description": "ISO 8601 time, for status scheduled"},
                }, ["id", "status"]),
                _guarded(update_status), [CONTENT_WRITE],
            ),
            McpTool(
                "content_comments_queue",
                "The comment moderation queue (pending first); status and articleId narrow it",
                object_schema({
                    "status": {"type": "string", "description": "pending (default), approved, spam or deleted"},
                    "articleId": {"type": "string"}, "page": {"type": "integer", "default": 1},
                    "size": {"type": "integer", "default": 20},
                }),
                _guarded(comments_queue), [COMMENTS_MODERATE], dict(READ_ONLY),
            ),
            McpTool(
                "content_comments_moderate",
                "Approves, marks as spam, deletes or returns to pending the comments with the given ids",
                object_schema({
                    "ids": {"type": "array", "items": {"type": "string"}, "description": "Comment ids"},
                    "action": {"type": "string", "description": "approve, spam, delete or pending"},
                }, ["ids", "action"]),
                _guarded(comments_moderate), [COMMENTS_MODERATE], dict(DESTRUCTIVE),
            ),
            McpTool(
                "content_sources_fetch",
                "Fetches a feed source now: how many items it had, added and skipped",
                object_schema({"id": {"type": "string", "description": "The source id"}}, ["id"]),
                _guarded(sources_fetch), [CONTENT_SOURCES],
            ),
        ]
