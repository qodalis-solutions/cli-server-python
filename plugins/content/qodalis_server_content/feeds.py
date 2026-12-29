"""RSS 2.0, Atom 1.0 and sitemap documents of the published articles."""

from __future__ import annotations

import re
from datetime import datetime
from email.utils import format_datetime
from typing import Callable, Optional
from xml.etree import ElementTree as ET

from .common import iso
from .store import Record

ATOM_NS = "http://www.w3.org/2005/Atom"
SITEMAP_NS = "http://www.sitemaps.org/schemas/sitemap/0.9"

#: How many articles a feed holds.
FEED_SIZE = 50
SITEMAP_LIMIT = 50000


def _xml(root: ET.Element) -> bytes:
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


_INVALID_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")


def _sub(parent: ET.Element, tag: str, text: Optional[str] = None, **attrs: str) -> ET.Element:
    element = ET.SubElement(parent, tag, attrs)
    if text is not None:
        element.text = _INVALID_XML.sub("", text)
    return element


def rss(title: str, home: str, self_url: str, articles: list[Record], link_of: Callable[[Record], str],
        category_names: dict[str, str], language: Optional[str], now: datetime, description: Optional[str] = None) -> bytes:
    root = ET.Element("rss", {"version": "2.0", "xmlns:atom": ATOM_NS})
    channel = _sub(root, "channel")
    _sub(channel, "title", title)
    _sub(channel, "link", home)
    _sub(channel, "description", description or title)
    if language:
        _sub(channel, "language", language)
    _sub(channel, "lastBuildDate", format_datetime(articles[0]["publishedAt"] if articles else now, usegmt=True))
    _sub(channel, "atom:link", None, href=self_url, rel="self", type="application/rss+xml")
    for a in articles:
        item = _sub(channel, "item")
        _sub(item, "title", a["title"])
        link = link_of(a)
        _sub(item, "link", link)
        _sub(item, "guid", link, isPermaLink="true")
        _sub(item, "pubDate", format_datetime(a["publishedAt"], usegmt=True))
        if a.get("excerpt"):
            _sub(item, "description", a["excerpt"])
        for cid in a.get("categories", []):
            if cid in category_names:
                _sub(item, "category", category_names[cid])
        for tag in a.get("tags", []):
            _sub(item, "category", tag)
        for author in a.get("authors", []):
            _sub(item, "author", author)
    return _xml(root)


def atom(title: str, home: str, self_url: str, articles: list[Record], link_of: Callable[[Record], str],
         category_names: dict[str, str], language: Optional[str], now: datetime) -> bytes:
    root = ET.Element("feed", {"xmlns": ATOM_NS})
    if language:
        root.set("xml:lang", language)
    _sub(root, "title", title)
    _sub(root, "id", home)
    _sub(root, "link", None, href=home)
    _sub(root, "link", None, href=self_url, rel="self", type="application/atom+xml")
    _sub(root, "updated", iso(max((a["updatedAt"] for a in articles), default=now)))
    for a in articles:
        entry = _sub(root, "entry")
        _sub(entry, "title", a["title"])
        link = link_of(a)
        _sub(entry, "id", link)
        _sub(entry, "link", None, href=link)
        _sub(entry, "published", iso(a["publishedAt"]))
        _sub(entry, "updated", iso(a["updatedAt"]))
        if a.get("excerpt"):
            _sub(entry, "summary", a["excerpt"])
        for cid in a.get("categories", []):
            if cid in category_names:
                _sub(entry, "category", None, term=category_names[cid])
        for tag in a.get("tags", []):
            _sub(entry, "category", None, term=tag)
        for author in a.get("authors", []):
            _sub(_sub(entry, "author"), "name", author)
    return _xml(root)


def sitemap(articles: list[Record], link_of: Callable[[Record], str]) -> bytes:
    root = ET.Element("urlset", {"xmlns": SITEMAP_NS})
    for a in articles:
        url = _sub(root, "url")
        _sub(url, "loc", link_of(a))
        _sub(url, "lastmod", iso(a["updatedAt"]))
    return _xml(root)
