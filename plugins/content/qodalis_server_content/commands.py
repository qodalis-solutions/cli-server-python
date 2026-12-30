"""Terminal commands: ``content`` — ``articles list|show|publish|hide|rm``, ``sources list|fetch``,
``comments queue|approve|spam|rm`` and ``stats``.  Each subcommand declares the permission it needs; lists take
``--skip`` / ``--take``."""

from __future__ import annotations

import json
from typing import Any

from qodalis_server_abstractions import (
    CliCommandExample,
    CliCommandParameterDescriptor,
    CliCommandProcessor,
    CliOutput,
    QdPageRequest,
    QdPaging,
    CliProcessCommand,
    ICliCommandProcessor,
    col,
    get_positionals,
)

from .common import COMMENTS_MODERATE, CONTENT_ADMIN, CONTENT_PUBLISH, CONTENT_READ, CONTENT_SOURCES, CONTENT_WRITE, ContentError
from .service import Actor, ContentService, article_json

STATUS_TONES = {"published": "success", "scheduled": "info", "draft": "warning", "hidden": "error", "archived": "muted",
                "pending": "warning", "approved": "success", "spam": "error", "deleted": "muted"}

_JSON = CliCommandParameterDescriptor("json", "Print as JSON", False, "boolean")
_YES = CliCommandParameterDescriptor("yes", "Delete without asking", False, "boolean")


def _flag(command: CliProcessCommand, name: str) -> bool:
    value = (command.args or {}).get(name)
    return value is True or (isinstance(value, str) and value.lower() in ("true", "1", ""))


def _arg(command: CliProcessCommand, name: str) -> str | None:
    value = (command.args or {}).get(name)
    return value if isinstance(value, str) and value else None


def _page(command: CliProcessCommand) -> QdPageRequest:
    """``--skip`` / ``--take``, with at most 100 rows (the store's page size)."""
    page = QdPaging.from_command(command, 20)
    return QdPageRequest(page.skip, min(page.take, 100))


async def _window(fetch: Any, page: QdPageRequest) -> dict[str, Any]:
    """The rows from ``skip`` of a store that pages by whole pages: ``fetch(page number, size)``."""
    first = page.skip // page.take
    result = await fetch(first + 1, page.take)
    offset = page.skip - first * page.take
    if offset:
        more = await fetch(first + 2, page.take)
        result["items"] = (result["items"] + more["items"])[offset:offset + page.take]
    return result


def _actor() -> Actor:
    """The signed-in user running the command (the executor already checked the permission), else the system."""
    try:
        from qodalis_server import get_qd_caller  # the server package, optional here
    except ImportError:
        return Actor(name="terminal")
    caller = get_qd_caller()
    if caller is None:
        return Actor(name="terminal")
    return Actor(name=getattr(caller, "user_name", None) or "terminal", user_id=getattr(caller, "user_id", None))


def _fail(out: CliOutput, error: BaseException) -> int:
    out.error(error.message if isinstance(error, ContentError) else f"Error: {error}")
    return 1


class _Sub(CliCommandProcessor):
    value_required = False

    def __init__(self, service: ContentService) -> None:
        self.service = service

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        try:
            await self.service.ready()
            return await self.run(command, out) or 0
        except Exception as exc:  # noqa: BLE001 - shown to the user
            return _fail(out, exc)

    async def run(self, command: CliProcessCommand, out: CliOutput) -> int | None:  # pragma: no cover - abstract
        raise NotImplementedError


class _ArticlesList(_Sub):
    command = "list"
    description = "Lists articles: id, status, kind, title, slug, published"
    required_permissions = [CONTENT_READ]
    parameters = [
        CliCommandParameterDescriptor("status", "draft, scheduled, published, hidden or archived", False, "string"),
        CliCommandParameterDescriptor("source", "Only articles imported by this source id", False, "string"),
        CliCommandParameterDescriptor("q", "Search the title, excerpt and body", False, "string"),
        _JSON, *QdPaging.parameters(20),
    ]
    examples = [CliCommandExample("content articles list --status draft --source ecb", "Imported drafts waiting for approval")]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> int | None:
        page = _page(command)

        async def fetch(number: int, size: int) -> dict[str, Any]:
            return await self.service.list_articles({
                "status": _arg(command, "status"), "source": _arg(command, "source"), "q": _arg(command, "q"),
                "page": number, "size": size, "sort": "-updatedAt",
            })

        result = await _window(fetch, page)
        if _flag(command, "json"):
            out.text(json.dumps(result, indent=2, ensure_ascii=False))
            return 0
        items = result["items"]
        if not items:
            out.info("No articles")
            return 0
        out.table(
            [[a["id"], a["status"], a["kind"], a["title"], a["slug"], a["publishedAt"] or ""] for a in items],
            [col.code("Id"), col.status("Status", STATUS_TONES), col.text("Kind"), col.text("Title"), col.code("Slug"), col.datetime("Published")],
            page=page, total=result["total"],
        )
        return 0


class _ArticlesShow(_Sub):
    command = "show"
    read_only = True
    description = "Shows one article by id or slug"
    required_permissions = [CONTENT_READ]
    parameters = [_JSON]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> int | None:
        target = (get_positionals(command) or [""])[0]
        if not target:
            out.error("Name the article: content articles show <id|slug>")
            return 1
        article = article_json(await self.service.find_article(target))
        if _flag(command, "json"):
            out.text(json.dumps(article, indent=2, ensure_ascii=False))
            return 0
        out.heading(article["title"])
        out.key_value({k: article.get(k) for k in ("id", "kind", "slug", "status", "language", "publishedAt", "sourceUrl", "commentsMode",
                                                   "commentCount", "revision", "updatedAt")})
        if article.get("excerpt"):
            out.text(article["excerpt"])
        return 0


class _Change(_Sub):
    """``publish`` / ``hide`` / ``rm`` for every id given."""

    verb = ""

    async def apply(self, article_id: str, actor: Actor, command: CliProcessCommand, out: CliOutput) -> None:
        raise NotImplementedError

    async def run(self, command: CliProcessCommand, out: CliOutput) -> int | None:
        ids = get_positionals(command)
        if not ids:
            out.error(f"Name the articles: content articles {self.command} <id>...")
            return 1
        actor, failed = _actor(), 0
        for article_id in ids:
            try:
                await self.apply(article_id, actor, command, out)
                out.success(f"{self.verb} {article_id}")
            except Exception as exc:  # noqa: BLE001 - one failure does not stop the others
                failed += 1
                out.error(f"{article_id}: {exc.message if isinstance(exc, ContentError) else exc}")
        return 1 if failed else 0


class _ArticlesPublish(_Change):
    command, verb = "publish", "Published"
    description = "Publishes articles (drafts, hidden or archived ones)"
    required_permissions = [CONTENT_PUBLISH]

    async def apply(self, article_id: str, actor: Actor, command: CliProcessCommand, out: CliOutput) -> None:
        await self.service.update_article(article_id, {"status": "published"}, actor)


class _ArticlesHide(_Change):
    command, verb = "hide", "Hid"
    description = "Hides articles: never public, never re-imported"
    required_permissions = [CONTENT_WRITE]

    async def apply(self, article_id: str, actor: Actor, command: CliProcessCommand, out: CliOutput) -> None:
        await self.service.update_article(article_id, {"status": "hidden"}, actor)


class _ArticlesRm(_Change):
    destructive = True

    command, verb = "rm", "Deleted"
    description = "Deletes articles for good (prefer hide: an importer may bring them back)"
    required_permissions = [CONTENT_ADMIN]
    parameters = [_YES]

    async def apply(self, article_id: str, actor: Actor, command: CliProcessCommand, out: CliOutput) -> None:
        if not await out.confirm(f"Delete {article_id} for good?", default=False):
            raise ContentError(400, "cancelled")
        await self.service.delete_article(article_id, actor)


class _Group(CliCommandProcessor):
    value_required = None  # only holds sub-commands (it prints them): not a tool of its own
    required_permissions: list[str] = []

    def __init__(self, subs: list[ICliCommandProcessor]) -> None:
        self._subs = subs

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return self._subs

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        out.info(f"{self.command}: " + ", ".join(p.command for p in self._subs))
        return 0


class _ArticlesGroup(_Group):
    command = "articles"
    description = "Articles and news links: list, show, publish, hide, rm"


class _SourcesList(_Sub):
    command = "list"
    read_only = True
    description = "Lists the feed sources: id, name, enabled, interval, last fetch, last error"
    required_permissions = [CONTENT_SOURCES]
    parameters = [_JSON, *QdPaging.parameters(20)]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> int | None:
        page = _page(command)
        result = await self.service.list_sources({"skip": page.skip, "take": page.take})
        items = result["items"]
        if _flag(command, "json"):
            out.text(json.dumps(result, indent=2, ensure_ascii=False))
            return 0
        if not items:
            out.info("No sources")
            return 0
        out.table(
            [[s["id"], s["name"], s["enabled"], s["intervalMinutes"], s["lastFetchedAt"] or "", s["lastError"] or ""] for s in items],
            [col.code("Id"), col.text("Name"), col.bool("Enabled"), col.number("Every (min)"), col.datetime("Last fetch"), col.text("Last error")],
            page=page, total=result["total"],
        )
        return 0


class _SourcesFetch(_Sub):
    command = "fetch"
    description = "Fetches a source now: fetched, added and skipped items"
    required_permissions = [CONTENT_SOURCES]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> int | None:
        ids = get_positionals(command)
        if not ids:
            out.error("Name the source: content sources fetch <id>")
            return 1
        failed = 0
        for source_id in ids:
            result = await self.service.fetch_source(source_id, _actor())
            line = f"{source_id}: fetched {result['fetched']}, added {result['added']}, skipped {result['skipped']}"
            if result.get("error"):
                failed += 1
                out.error(f"{line}: {result['error']}")
            else:
                out.success(line)
        return 1 if failed else 0


class _SourcesGroup(_Group):
    command = "sources"
    description = "Feed sources: list, fetch"


class _CommentsQueue(_Sub):
    command = "queue"
    description = "The moderation queue: pending comments first, with their reports"
    required_permissions = [COMMENTS_MODERATE]
    parameters = [_JSON, *QdPaging.parameters(20)]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> int | None:
        page = _page(command)

        async def fetch(number: int, size: int) -> dict[str, Any]:
            return await self.service.list_comments({"status": "pending", "page": number, "size": size})

        result = await _window(fetch, page)
        if _flag(command, "json"):
            out.text(json.dumps(result, indent=2, ensure_ascii=False))
            return 0
        if not result["items"]:
            out.info("No comments to moderate")
            return 0
        out.table(
            [[c["id"], c["authorName"], c["articleTitle"], c["body"][:80], c["reportCount"], c["createdAt"]] for c in result["items"]],
            [col.code("Id"), col.text("Author"), col.text("Article"), col.text("Comment"), col.number("Reports"), col.datetime("Posted")],
            page=page, total=result["total"],
        )
        return 0


class _CommentsChange(_Sub):
    action = ""
    verb = ""
    required_permissions = [COMMENTS_MODERATE]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> int | None:
        ids = get_positionals(command)
        if not ids:
            out.error(f"Name the comments: content comments {self.command} <id>...")
            return 1
        result = await self.service.bulk_comments(ids, self.action, _actor())
        out.success(f"{self.verb} {result['updated']} comment(s)")
        return 0


class _CommentsApprove(_CommentsChange):
    command, action, verb, description = "approve", "approve", "Approved", "Approves comments"


class _CommentsSpam(_CommentsChange):
    command, action, verb, description = "spam", "spam", "Marked as spam", "Marks comments as spam"


class _CommentsRm(_CommentsChange):
    destructive = True

    command, action, verb, description = "rm", "delete", "Deleted", "Deletes comments (kept for counts and the audit log)"


class _CommentsGroup(_Group):
    command = "comments"
    description = "Comment moderation: queue, approve, spam, rm"


class _Stats(_Sub):
    command = "stats"
    read_only = True
    description = "Articles by status, pending comments, sources and the last import"
    required_permissions = [CONTENT_READ]
    parameters = [_JSON]

    async def run(self, command: CliProcessCommand, out: CliOutput) -> int | None:
        stats = await self.service.stats()
        if _flag(command, "json"):
            out.text(json.dumps(stats, indent=2, ensure_ascii=False))
            return 0
        out.key_value({**{f"articles {k}": v for k, v in stats["articles"].items()}, "pending comments": stats["pendingComments"],
                       "sources": stats["sources"], "last import": stats["lastImport"] or "never"})
        return 0


class CliContentCommandProcessor(CliCommandProcessor):
    """``content``: articles, sources, comments and stats."""

    def __init__(self, service: ContentService) -> None:
        self._processors: list[ICliCommandProcessor] = [
            _ArticlesGroup([_ArticlesList(service), _ArticlesShow(service), _ArticlesPublish(service), _ArticlesHide(service), _ArticlesRm(service)]),
            _SourcesGroup([_SourcesList(service), _SourcesFetch(service)]),
            _CommentsGroup([_CommentsQueue(service), _CommentsApprove(service), _CommentsSpam(service), _CommentsRm(service)]),
            _Stats(service),
        ]

    command = "content"
    description = "Content: articles, feed sources, comment moderation"
    module = "content"
    icon = "📰"
    value_required = None  # only holds sub-commands (it prints them): not a tool of its own
    required_permissions: list[str] = []

    @property
    def processors(self) -> list[ICliCommandProcessor]:
        return self._processors

    async def handle_output(self, command: CliProcessCommand, out: CliOutput) -> int:
        out.info("content: articles, sources, comments, stats")
        return 0
