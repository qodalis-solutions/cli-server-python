"""Shared definitions of the site plugin: permissions, limits, error types, ids, times and small helpers.

Records are plain dicts with the API's camelCase keys, as in the Node plugin's ``model.ts`` (``SiteRecord``,
``PageRecord``, ...); times are ISO text ``2026-12-14T10:00:00.000Z``; ``parentId`` is ``''`` at the root in a record and
``None`` in the API."""

from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timezone
from typing import Any, Optional

Record = dict[str, Any]

SITE_MIGRATION_SOURCE = "qd-site"


class SitePermissions:
    READ = "site:read"
    EDIT = "site:edit"
    PUBLISH = "site:publish"
    DESIGN = "site:design"
    FORMS = "site:forms"
    ADMIN = "site:admin"
    #: Installing, uploading, removing, downloading and exporting themes (a theme can carry scripts).
    THEMES = "site:themes"
    #: Adding, changing and removing the owner's own scripts (analytics, widgets, code): whoever has it runs code in every visitor's browser.
    SCRIPTS = "site:scripts"


ALL_PERMISSIONS = (
    SitePermissions.READ, SitePermissions.EDIT, SitePermissions.PUBLISH,
    SitePermissions.DESIGN, SitePermissions.FORMS, SitePermissions.ADMIN, SitePermissions.THEMES, SitePermissions.SCRIPTS,
)

#: Where an installed theme came from: shipped with the plugin (``bundled``), the Plugin store (``store``), an upload, or an export of a site.
THEME_SOURCES = ("bundled", "store", "upload", "export")


def is_trusted_theme(theme: Any) -> bool:
    """Whether the scripts of a theme run without the sandbox: bundled with the server, or marked trusted (``trust.trusted``: by the Plugin store's word at install
    or by an administrator; this server does not install from the Plugin store yet, so only a record that carries it)."""
    if not isinstance(theme, dict):
        return False
    trust = theme.get("trust")
    return theme.get("source") == "bundled" or (isinstance(trust, dict) and trust.get("trusted") is True)


class LIMITS:
    """Limits of the spec ("Data model", "Publishing"), shared by the service and the tests."""

    MAX_PAGES_PER_SITE = 2000
    MAX_DEPTH = 4
    MAX_HOSTS = 20
    MAX_MENU_ITEMS = 50
    MAX_FORM_FIELDS = 30
    MAX_SELECT_OPTIONS = 50
    MAX_BUILD_FILES = 2500
    MAX_BUILD_BYTES = 20 * 1024 * 1024
    MAX_REVISIONS = 50
    #: A page path (and a build file path) longer than this is refused: it is the width of the key columns.
    MAX_PATH_LENGTH = 400
    MAX_FORM_BODY_BYTES = 64 * 1024
    #: Dynamic data: collections a site may use, rows of a preview, data sets, fields of a data set, public fields of a form.
    MAX_DATA_COLLECTIONS = 100
    MAX_PREVIEW_ROWS = 50
    MAX_DATASET_FIELDS = 64
    MAX_PUBLIC_FIELDS = 30
    MAX_DATA_MAX_ROWS = 5000
    #: Parts (headers, footers, shared sections, snippets, templates) a site may have.
    MAX_PARTS = 100
    #: Warnings kept on a version (and accepted from a client that built it), each at most 500 code points.
    MAX_WARNINGS = 100


PART_KINDS = ("header", "footer", "shared", "snippet", "template")
#: The kinds the engine renders (in the bundle); ``snippet`` and ``template`` are library items for the editor.
BUNDLE_PART_KINDS = ("header", "footer", "shared")

#: The fields of a site record that reach the live pages (the bundle's site fields and the theme choice): when a save changes one of them the store raises ``sourceRevision``.
#: Not feeds: ``hosts`` (routing), ``mediaFolder``, ``maintenance``, ``activeVersionId``, ``revision`` and the timestamps.
SITE_FEED_FIELDS = ("name", "language", "baseUrl", "pathPrefix", "title", "description", "logoMediaId", "faviconMediaId", "headerMenuId", "footerMenuId", "footerText", "indexable",
                    "theme", "homePageId", "header", "footer", "dataCollections", "themeId", "themeVersion", "themeScheme", "texts", "scripts", "consent", "actions")


def _feed_norm(value: Any) -> str:
    import json
    if value is None or (isinstance(value, (list, dict)) and not value):
        return "null"
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def site_feeds_differ(prev: dict, nxt: dict) -> bool:
    """Whether a save from ``prev`` to ``nxt`` changes anything that feeds the live pages (an absent list or object is the same as an empty one)."""
    return any(_feed_norm(prev.get(f)) != _feed_norm(nxt.get(f)) for f in SITE_FEED_FIELDS)


def media_patch_feeds(was: dict, patch: dict) -> bool:
    """Whether a media change alters what a page shows: other bytes (``etag``, ``size``, ``contentType``) or another address (``path``)."""
    return any(patch.get(k) is not None and patch[k] != was.get(k) for k in ("path", "etag", "size", "contentType"))
#: A part id never starts with this: the engine's own built-in header and footer use ``builtin-header`` and ``builtin-footer``.
BUILTIN_PART_PREFIX = "builtin-"
PAGE_CHROME = ("default", "none")
PAGE_LAYOUTS = ("default", "narrow", "landing")
SUBMISSION_STATUSES = ("new", "read", "approved", "rejected", "spam", "done")
PAGE_KINDS = ("page", "item")
DATASET_FIELD_TYPES = ("text", "longtext", "markdown", "number", "boolean", "date", "url", "image", "list")
RESERVED_ROOT_SLUGS = ("api", "ws", "qd", "assets", "404")
RESERVED_PREFIX_SEGMENTS = ("api", "ws", "qd")
SITE_PUBLIC_PREFIX = "/api/qd/site/public"


def default_error_code(status: int) -> str:
    """The generic ``code`` of an error without a specific one: by status."""
    return {
        400: "invalid", 401: "sign_in_required", 403: "forbidden", 404: "not_found", 409: "conflict",
        413: "too_large", 415: "unsupported_type", 429: "too_many_requests",
    }.get(status, "invalid")


class SiteError(Exception):
    """An error the API answers with ``status`` and ``{error, code, field?, ...extra}`` (``extra``: ``errors`` of a
    document, ``usage`` of a file in use)."""

    def __init__(self, message: str, status: int = 400, field: Optional[str] = None, code: Optional[str] = None,
                 extra: Optional[dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.field = field
        self.code = code or default_error_code(status)
        self.extra = extra


class RevisionConflictError(Exception):
    """An optimistic update found a newer revision (page or site)."""

    def __init__(self) -> None:
        super().__init__("the record was changed by someone else")


def ACTIVE_VERSION_ERROR() -> "SiteError":
    """What a store answers when asked to delete the version a site serves (the check is in the store's own transaction, next to the delete)."""
    return SiteError("the active version cannot be deleted; activate another one first", 409, None, "active_version")


class StoreConflictError(Exception):
    """Two sites cannot share an address, a version number cannot be taken twice: the store reports it, the service
    answers 409.  ``what`` names what failed: ``site``, ``page``, ``page slug``, ``menu``, ``form``, ``media``, ``dataset``,
    ``redirect``, ``part``, ``version number`` or ``version file``."""

    def __init__(self, what: str) -> None:
        super().__init__(f"{what} already exists")
        self.what = what


_ENCODING = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_id_lock = threading.Lock()
_last_time = 0
_last_random: list[int] = []


def new_id(now_ms: Optional[int] = None) -> str:
    """An uppercase ULID: 10 characters of time, 16 of randomness; strictly increasing within a process."""
    global _last_time, _last_random
    with _id_lock:
        t = max(now_ms if now_ms is not None else int(time.time() * 1000), _last_time)
        if t == _last_time and len(_last_random) == 16:
            nxt = list(_last_random)
            for i in range(15, -1, -1):
                if nxt[i] < 31:
                    nxt[i] += 1
                    break
                nxt[i] = 0
            _last_random = nxt
        else:
            raw = os.urandom(16)
            _last_random = [(b % 16 if i == 0 else b % 32) for i, b in enumerate(raw)]
            _last_time = t
        out = ""
        for _ in range(10):
            out = _ENCODING[t % 32] + out
            t //= 32
        return out + "".join(_ENCODING[n] for n in _last_random)


def iso_now() -> str:
    return to_iso(datetime.now(timezone.utc))  # type: ignore[return-value]


def to_iso(value: Any) -> Optional[str]:
    """Normalizes a date value of a database (datetime or text) to ``2026-12-14T10:00:00.000Z``, or None."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip().replace(" ", "T", 1)
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return str(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def join_path(parent_path: str, slug: str) -> str:
    """The path of a page: parent path + ``/`` + slug (home: ``/``)."""
    if slug == "":
        return "/"
    return f"/{slug}" if parent_path == "/" else f"{parent_path}/{slug}"


def snapshot_of(p: Record) -> Record:
    return {
        "title": p["title"], "slug": p["slug"], "layout": p["layout"], "document": p["document"],
        "seo": {"title": p["seoTitle"], "description": p["seoDescription"], "ogImageMediaId": p["seoOgImageMediaId"],
                "canonicalUrl": p["seoCanonicalUrl"], "noindex": p["seoNoindex"]},
        "inSitemap": p["inSitemap"],
        "header": p["header"], "footer": p["footer"],
    }


def state_of(p: Record) -> str:
    """``draft`` (never published), ``published`` or ``changed`` (saved after its last publish)."""
    if p["publishedRevision"] is None:
        return "draft"
    return "published" if p["publishedRevision"] == p["revision"] else "changed"
