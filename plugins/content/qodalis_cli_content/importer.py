"""Feed importer: reads RSS 2.0 and Atom 1.0 with the standard library's XML parser (documents with a DTD or entities are
refused: no entity expansion), turns new items into ``link`` articles and keeps one job per source with the jobs plugin
(``content-import:<id>``); without it ``POST .../sources/{id}/fetch`` still runs it inline."""

from __future__ import annotations

import asyncio
import functools
import http.client
import ipaddress
import re
import socket
import ssl
import urllib.parse
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Awaitable, Callable, Optional
from xml.etree import ElementTree as ET

from .common import ContentError, MAX_SOURCE_URL, cut_summary, parse_time, slugify, strip_html
from .service import Actor, ContentService, SYSTEM, snapshot_of
from .store import Record

#: Version in the ``User-Agent`` of a fetch.
USER_AGENT_VERSION = "1.0"
FETCH_TIMEOUT_SECONDS = 20
MAX_FEED_BYTES = 8 * 1024 * 1024

#: ``async def fetcher(url, timeout) -> bytes``: how a feed is read (tests give recorded files).
Fetcher = Callable[[str, float], Awaitable[bytes]]

_ATOM = "{http://www.w3.org/2005/Atom}"
_MEDIA = "{http://search.yahoo.com/mrss/}"
_DC = "{http://purl.org/dc/elements/1.1/}"
_DTD = re.compile(rb"<!\s*(DOCTYPE|ENTITY)", re.IGNORECASE)


def _check_url(url: str) -> None:
    if not re.match(r"^https?://\S+$", url or "", re.IGNORECASE):
        raise ContentError(400, "the feed URL must be http or https", "feedUrl")


class FeedBytes(bytes):
    """A fetched feed with where it came from (for error texts): ``status`` and ``content_type``."""

    status: int = 200
    content_type: str = ""


def _blocked_address(ip: Any) -> bool:
    """Loopback, private, link-local, CGNAT, ULA, multicast, unspecified, reserved (IPv4 and IPv6, IPv4-mapped included)."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv4Address) and ip in ipaddress.ip_network("100.64.0.0/10"):
        return True
    return (ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved
            or (isinstance(ip, ipaddress.IPv6Address) and ip in ipaddress.ip_network("fc00::/7")))


def resolve_public(host: str, port: int, allow_private: bool) -> str:
    """The address to connect to: the host resolved once, refused when any answer is not a public address."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = [ipaddress.ip_address(i[4][0].split("%")[0]) for i in infos]
    if not addresses:
        raise ContentError(400, "the feed host does not resolve", "feedUrl")
    if not allow_private and any(_blocked_address(a) for a in addresses):
        raise ContentError(400, "the feed host is not a public address", "feedUrl")
    return str(addresses[0])


class _PinnedHTTP(http.client.HTTPConnection):
    """Connects to the address that was checked, not to a second DNS answer."""

    def __init__(self, host: str, port: int, ip: str, timeout: float) -> None:
        super().__init__(host, port, timeout=timeout)
        self._ip = ip

    def connect(self) -> None:
        self.sock = socket.create_connection((self._ip, self.port), self.timeout)


class _PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int, ip: str, timeout: float) -> None:
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._ip = ip

    def connect(self) -> None:
        sock = socket.create_connection((self._ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


MAX_REDIRECTS = 5


def _fetch_blocking(url: str, timeout: float, allow_private: bool) -> bytes:
    for _ in range(MAX_REDIRECTS + 1):
        _check_url(url)
        parts = urllib.parse.urlsplit(url)
        host, https = parts.hostname or "", parts.scheme.lower() == "https"
        port = parts.port or (443 if https else 80)
        ip = resolve_public(host, port, allow_private)
        conn = (_PinnedHTTPS if https else _PinnedHTTP)(host, port, ip, timeout)
        try:
            target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
            conn.request("GET", target, headers={
                "User-Agent": f"QodalisCLI-Content/{USER_AGENT_VERSION}",
                "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
            })
            response = conn.getresponse()
            status, ctype = response.status, response.getheader("Content-Type") or ""
            if status in (301, 302, 303, 307, 308) and response.getheader("Location"):
                url = urllib.parse.urljoin(url, response.getheader("Location"))  # checked again at the top
                continue
            if not 200 <= status < 300:
                raise ContentError(400, f"not a valid RSS/Atom feed (HTTP {status}, content-type {ctype.split(';')[0].strip() or 'unknown'})")
            chunks, size = [], 0
            while True:  # streamed: a feed over the limit is cut off, never held
                chunk = response.read(65536)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_FEED_BYTES:
                    raise ContentError(400, "the feed is larger than 8 MB")
                chunks.append(chunk)
            data = FeedBytes(b"".join(chunks))
            data.status, data.content_type = status, ctype
            return data
        finally:
            conn.close()
    raise ContentError(400, "too many redirects")


async def default_fetcher(url: str, timeout: float = FETCH_TIMEOUT_SECONDS, *, allow_private: bool = False) -> bytes:
    """Reads a feed on a thread: http(s) only, 20 seconds, at most 8 MB read as it streams; the host is resolved and refused
    unless every answer is a public address (loopback, private, link-local, CGNAT, ULA, multicast and unspecified ones are
    not), the connection goes to the checked address, and up to 5 redirects are followed, each one checked again."""
    _check_url(url)
    return await asyncio.to_thread(_fetch_blocking, url, timeout, allow_private)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child_text(element: ET.Element, *names: str) -> str:
    for child in element:
        if child.tag in names or _local(child.tag) in names:
            text = "".join(child.itertext()).strip()
            if text:
                return text
    return ""


def _item_date(element: ET.Element) -> Optional[datetime]:
    for name in ("pubDate", "published", "updated", "date"):
        raw = _child_text(element, name, _DC + name)
        if not raw:
            continue
        try:
            value = parsedate_to_datetime(raw)
            return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            parsed = parse_time(raw)
            if parsed is not None:
                return parsed
    return None


def _item_link(element: ET.Element) -> str:
    for child in element:
        if _local(child.tag) != "link":
            continue
        href = child.attrib.get("href")
        if href:  # Atom: the alternate (or untyped) link
            if child.attrib.get("rel", "alternate") == "alternate":
                return href.strip()
        elif (child.text or "").strip():
            return child.text.strip()
    return ""


def _item_image(element: ET.Element) -> Optional[str]:
    for child in element:
        local = _local(child.tag)
        if local == "enclosure" and (child.attrib.get("type", "").startswith("image/")) and child.attrib.get("url"):
            return child.attrib["url"].strip()
        if child.tag in (_MEDIA + "content", _MEDIA + "thumbnail") and child.attrib.get("url"):
            kind = child.attrib.get("medium") or child.attrib.get("type") or "image"
            if kind.startswith("image") or child.tag.endswith("thumbnail"):
                return child.attrib["url"].strip()
        if local == "link" and child.attrib.get("rel") == "enclosure" and child.attrib.get("type", "").startswith("image/"):
            return child.attrib.get("href")
    return None


def parse_feed(data: bytes) -> list[Record]:
    """The items of an RSS 2.0 or Atom 1.0 document: ``title``, ``link``, ``summary`` (raw), ``date``, ``image``."""
    if _DTD.search(data):
        raise ContentError(400, "the feed has a DTD or entities, which are not accepted")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise ContentError(400, "not a valid RSS/Atom feed") from exc
    kind = _local(root.tag).lower()
    if kind == "rss":
        elements = [i for channel in root if _local(channel.tag) == "channel" for i in channel if _local(i.tag) == "item"]
    elif kind == "feed":
        elements = [e for e in root if _local(e.tag) == "entry"]
    elif kind == "rdf":  # RSS 1.0
        elements = [e for e in root if _local(e.tag) == "item"]
    else:
        raise ContentError(400, "not a valid RSS/Atom feed")
    items: list[Record] = []
    for element in elements:
        items.append({
            "title": _child_text(element, "title"),
            "link": _item_link(element),
            "summary": _child_text(element, "description", "summary") or _child_text(element, "content", "encoded"),
            "date": _item_date(element),
            "image": _item_image(element),
        })
    return items


class ContentImporter:
    """Runs sources: :meth:`run` fetches one, :meth:`sync_job` keeps its job with the jobs plugin's scheduler."""

    def __init__(self, service: ContentService, fetcher: Optional[Fetcher] = None, allow_private_hosts: bool = False) -> None:
        self.service = service
        self.fetcher: Fetcher = fetcher or functools.partial(default_fetcher, allow_private=allow_private_hosts)
        self.scheduler: Any = None

    # -- running ----------------------------------------------------------------------------------------------------

    async def run(self, source_id: str, actor: Actor = SYSTEM) -> Record:
        """Fetches a source and adds its new items: ``{fetched, added, skipped}`` (and ``error``, recorded as the source's
        ``LastError``, when the fetch failed)."""
        store = self.service.store
        source = await store.get_source(source_id)
        if source is None:
            raise ContentError(404, "source not found")
        fetched = added = skipped = 0
        error: Optional[str] = None
        try:
            _check_url(source["feedUrl"])
            data = await self.fetcher(source["feedUrl"], FETCH_TIMEOUT_SECONDS)
            try:
                items = parse_feed(data)
            except ContentError as exc:
                if exc.message == "not a valid RSS/Atom feed":  # where it came from, never what it said
                    ctype = (getattr(data, "content_type", "") or "unknown").split(";")[0].strip() or "unknown"
                    raise ContentError(400, f"not a valid RSS/Atom feed (HTTP {getattr(data, 'status', 200)}, content-type {ctype})") from exc
                raise
            fetched = len(items)
            categories = await self._known_categories(source.get("categories") or [])
            for item in items:
                if await self._import_item(source, item, categories):
                    added += 1
                else:
                    skipped += 1
        except ContentError as exc:
            error = exc.message
        except Exception as exc:  # noqa: BLE001 - recorded on the source
            error = str(exc) or type(exc).__name__
        source = await store.get_source(source_id) or source
        source["lastFetchedAt"] = self.service.now()
        source["lastError"] = error
        await store.save_source(source)
        result: Record = {"fetched": fetched, "added": added, "skipped": skipped}
        if error:
            result["error"] = error
        return result

    async def _known_categories(self, ids: list[str]) -> list[str]:
        known = {c["id"] for c in await self.service.store.list_categories()}
        return [c for c in ids if c in known]

    async def _import_item(self, source: Record, item: Record, categories: list[str]) -> bool:
        service = self.service
        link = (item["link"] or "").strip()
        title = strip_html(item["title"])[:500]
        if not link or not title or len(link) > MAX_SOURCE_URL or not re.match(r"^https?://", link, re.IGNORECASE):
            return False
        if await service.store.get_article_by_source_url(link):
            return False
        now = service.now()
        length = int(source.get("summaryLength") or 300)
        article: Record = {
            "id": service.new_id(), "kind": "link", "slug": await service._unique_slug(slugify(title) or "link"), "title": title,
            "excerpt": cut_summary(strip_html(item["summary"]), length) or None, "body": None, "sourceUrl": link,
            "sourceId": source["id"], "coverUrl": item["image"] if source.get("allowImages") else None,
            "language": source.get("language"), "authors": [],
            "status": "draft" if source.get("requireApproval") else "published", "publishAt": None,
            "publishedAt": item["date"] or now, "createdAt": now, "updatedAt": now,
            "createdBy": f"importer:{source['id']}", "updatedBy": f"importer:{source['id']}", "metaTitle": None,
            "metaDescription": None, "canonicalUrl": None, "ogImageUrl": None,
            "commentsMode": (await service.get_settings())["defaultCommentsMode"], "commentCount": 0, "revision": 1,
            "categories": list(categories), "tags": [], "terms": {k: list(v) for k, v in (source.get("terms") or {}).items()},
        }
        try:
            await service.store.save_article(article)
        except ContentError:
            return False
        await service.store.add_revision(article["id"], 1, snapshot_of(article), now, article["createdBy"])
        return True

    # -- jobs -------------------------------------------------------------------------------------------------------

    @staticmethod
    def job_id(source_id: str) -> str:
        return f"content-import:{source_id}"

    def bind(self, scheduler: Any) -> None:
        self.scheduler = scheduler

    async def sync_job(self, source: Record) -> None:
        """Registers the source's job (or updates its interval); a no-op without a scheduler."""
        scheduler = self.scheduler
        if scheduler is None:
            return
        from qodalis_cli_server_abstractions.jobs import CliJobOptions

        job_id = self.job_id(source["id"])
        interval = f"{int(source.get('intervalMinutes') or 60)}m"
        if job_id in scheduler.registrations:
            try:
                await scheduler.update_options(job_id, interval=interval)
            except Exception as exc:  # noqa: BLE001 - the job keeps its old rhythm
                self.service.log.warning("content: cannot update %s: %s", job_id, exc)
        else:
            scheduler.register(_ImportJob(self, source["id"]), CliJobOptions(
                id=job_id, name=job_id, description=f"Imports the feed of {source['name']}", group="content",
                tags=["content", "import"], interval=interval, max_retries=0, run_on_start=False,
            ))
        # A disabled source's job is paused (not scheduled), resumed when it is enabled again
        status = scheduler.registrations[job_id].status
        try:
            if not source.get("enabled", True) and status != "paused":
                await scheduler.pause(job_id)
            elif source.get("enabled", True) and status in ("paused", "stopped"):
                await scheduler.resume(job_id)
        except Exception as exc:  # noqa: BLE001
            self.service.log.warning("content: cannot pause or resume %s: %s", job_id, exc)

    async def remove_job(self, source_id: str) -> None:
        scheduler = self.scheduler
        if scheduler is not None and self.job_id(source_id) in scheduler.registrations:
            try:
                await scheduler.stop_job(self.job_id(source_id))
            except Exception:  # noqa: BLE001
                pass

    async def sync_all(self) -> None:
        for source in await self.service.store.list_sources():
            await self.sync_job(source)


def _job_base() -> Any:
    from qodalis_cli_server_abstractions.jobs import ICliJob

    return ICliJob


class _ImportJob(_job_base()):  # type: ignore[misc]
    """``content-import:<id>``: the run returns ``{fetched, added, skipped}`` as its properties and fails when the fetch did."""

    def __init__(self, importer: ContentImporter, source_id: str) -> None:
        self._importer = importer
        self._source_id = source_id

    async def execute_async(self, context: Any, cancellation_event: asyncio.Event) -> None:
        store = self._importer.service.store
        source = await store.get_source(self._source_id)
        if source is None or not source.get("enabled", True):
            context.logger.info("source is gone or disabled")
            return
        result = await self._importer.run(self._source_id)
        for key in ("fetched", "added", "skipped"):
            context.properties[key] = result[key]
        context.logger.info(f"fetched {result['fetched']}, added {result['added']}, skipped {result['skipped']}")
        if result.get("error"):
            raise RuntimeError(result["error"])


class _PublishScheduledJob(_job_base()):  # type: ignore[misc]
    """``content-publish-scheduled``: every minute, scheduled articles that are due go live."""

    def __init__(self, service: ContentService) -> None:
        self._service = service

    async def execute_async(self, context: Any, cancellation_event: asyncio.Event) -> None:
        count = await self._service.publish_due()
        context.properties["published"] = count
        if count:
            context.logger.info(f"published {count} scheduled article(s)")


PUBLISH_SCHEDULED_JOB_ID = "content-publish-scheduled"


def register_publish_job(scheduler: Any, service: ContentService) -> None:
    if PUBLISH_SCHEDULED_JOB_ID in scheduler.registrations:
        return
    from qodalis_cli_server_abstractions.jobs import CliJobOptions

    scheduler.register(_PublishScheduledJob(service), CliJobOptions(
        id=PUBLISH_SCHEDULED_JOB_ID, name=PUBLISH_SCHEDULED_JOB_ID, description="Publishes the scheduled articles that are due",
        group="content", tags=["content", "system"], interval="1m", max_retries=0,
    ))
