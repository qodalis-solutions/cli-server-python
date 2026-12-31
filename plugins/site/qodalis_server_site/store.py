"""The site plugin's storage contract (the Node plugin's ``store.ts``): records are dicts with the API's camelCase keys,
times are ISO text, every method is async.  :class:`MemorySiteStore` and :class:`SqlSiteStore` implement it."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Optional

from .model import Record


class SiteStore(ABC):
    #: ``memory`` or ``database``.
    kind = "memory"

    async def ready(self) -> None:
        """Prepares the store (creates the schema); called once before use."""

    # -- sites
    @abstractmethod
    async def get_site(self, site_id: str) -> Optional[Record]: ...

    @abstractmethod
    async def list_sites(self) -> list[Record]: ...

    @abstractmethod
    async def save_site(self, site: Record, *, create: bool, expected_revision: Optional[int] = None, built: bool = False) -> None:
        """Inserts (``create``) or updates; an update with ``expected_revision`` only applies when the stored revision
        is that one, else raises RevisionConflictError.  The record's ``sourceRevision`` is never written: the store keeps its own and raises it in the same transaction when
        the update changes a field of ``SITE_FEED_FIELDS``, unless ``built`` says the change is already in the version being published."""

    @abstractmethod
    async def delete_site(self, site_id: str) -> None:
        """Removes the site and every row it owns."""

    @abstractmethod
    async def bump_source(self, site_ids: list[str]) -> None:
        """Raises the ``sourceRevision`` of the sites (a change the store cannot see: a block pack switched on or off)."""

    @abstractmethod
    async def routing_table(self) -> list[Record]:
        """``[{siteId, pathPrefix, hosts, activeVersionId}]`` of the sites that have an active version."""

    @abstractmethod
    async def count_sites(self) -> int: ...

    # -- pages
    @abstractmethod
    async def get_page(self, page_id: str) -> Optional[Record]: ...

    @abstractmethod
    async def list_pages(self, site_id: str) -> list[Record]:
        """Every page of the site, ordered by parent, position, slug.  Not limited by the query: creating a page is refused at
        ``LIMITS.MAX_PAGES_PER_SITE`` (2000), which bounds it."""

    @abstractmethod
    async def count_pages(self, site_id: Optional[str] = None) -> int: ...

    @abstractmethod
    async def save_page(self, page: Record, *, create: bool, keep_revisions: int, revision: Optional[Record] = None,
                        expected_revision: Optional[int] = None) -> None:
        """Writes the page and, with ``revision``, its revision (older ones beyond ``keep_revisions`` are dropped, the
        published one stays).  With ``expected_revision`` the update only applies when the stored revision is that one
        (else RevisionConflictError).  A second page with the same (site, parent, slug) raises StoreConflictError('page slug'); a
        create with an id that exists raises StoreConflictError('page')."""

    @abstractmethod
    async def move_pages(self, moves: list[Record], updated_at: str, updated_by: Optional[str]) -> None:
        """``moves``: ``[{id, parentId, position, touch}]`` set in one transaction (a move renumbers the siblings).  Two pages of one
        parent with the same slug afterwards: StoreConflictError('page slug'), nothing moved."""

    @abstractmethod
    async def delete_page(self, page_id: str) -> None: ...

    # -- revisions
    @abstractmethod
    async def list_revisions(self, page_id: str, skip: int, take: int) -> dict:
        """``{items: [{revision, createdAt, createdBy}], total}``, newest first."""

    @abstractmethod
    async def get_revision(self, page_id: str, revision: int) -> Optional[Record]: ...

    @abstractmethod
    async def get_revisions(self, keys: list[Record]) -> list[Record]:
        """Several revisions at once (``keys``: ``[{pageId, revision}]``; one query per chunk of at most 200 keys on SQL, never one per
        page): the ones that exist, in no set order."""

    # -- menus
    @abstractmethod
    async def list_menus(self, site_id: str) -> list[Record]: ...

    @abstractmethod
    async def get_menu(self, menu_id: str) -> Optional[Record]: ...

    @abstractmethod
    async def save_menu(self, menu: Record, *, create: bool) -> None:
        """Creating, changing or deleting a menu raises the site's ``sourceRevision`` in the same transaction (so do the parts of kind header, footer and shared, a media link
        whose bytes or address change, and the replace of a theme or a change of its trust: every site that uses it)."""

    @abstractmethod
    async def delete_menu(self, menu_id: str) -> None: ...

    # -- parts
    @abstractmethod
    async def list_parts(self, site_id: str) -> list[Record]:
        """The site's parts ordered by kind, name, id."""

    @abstractmethod
    async def get_part(self, part_id: str) -> Optional[Record]: ...

    @abstractmethod
    async def save_part(self, part: Record, *, create: bool, expected_revision: Optional[int] = None) -> None:
        """Inserts (``create``; an id that exists raises StoreConflictError('part')) or updates; an update with ``expected_revision``
        only applies when the stored revision is that one, else raises RevisionConflictError."""

    @abstractmethod
    async def delete_part(self, part_id: str) -> None: ...

    # -- forms and submissions
    @abstractmethod
    async def list_forms(self, site_id: str) -> list[Record]: ...

    @abstractmethod
    async def get_form(self, form_id: str) -> Optional[Record]: ...

    @abstractmethod
    async def save_form(self, form: Record, *, create: bool) -> None: ...

    @abstractmethod
    async def delete_form(self, form_id: str) -> None:
        """Removes the form and its submissions."""

    @abstractmethod
    async def submission_counts(self, form_ids: list[str]) -> dict[str, Record]:
        """``{formId: {total, new}}`` (every id of ``form_ids`` is a key)."""

    @abstractmethod
    async def new_submission_count(self) -> int: ...

    @abstractmethod
    async def get_submission(self, submission_id: str) -> Optional[Record]: ...

    @abstractmethod
    async def save_submission(self, submission: Record) -> None: ...

    @abstractmethod
    async def set_submission_status(self, submission_id: str, status: str) -> None: ...

    @abstractmethod
    async def delete_submission(self, submission_id: str) -> None: ...

    @abstractmethod
    async def set_submission_data(self, submission_id: str, data: Record) -> None:
        """Replaces the values of a submission (the fields a flow sets)."""

    @abstractmethod
    async def list_submissions(self, form_id: str, status: Any, skip: int, take: int) -> dict:
        """``{items, total}``, newest first; ``status`` may be a list: the submissions in any of them."""

    @abstractmethod
    async def all_submissions(self, form_id: str) -> list[Record]:
        """Every submission of the form, oldest first."""

    @abstractmethod
    async def submissions_page(self, form_id: str, after: Optional[tuple[str, str]], take: int) -> list[Record]:
        """At most ``take`` submissions of a form in the order of the export (created-at, id, oldest first), the ones after the keyset ``after`` = ``(createdAt, id)`` of the
        last one already read (``None``: from the start)."""

    @abstractmethod
    async def count_submissions_by_ip(self, form_id: str, ip_hash: str, since: str) -> int: ...

    @abstractmethod
    async def purge_submissions(self, form_id: str, before: str) -> int:
        """Removes the form's submissions created before ``before``, except the approved ones (they are published content);
        returns how many."""

    # -- media (links to files of Files)
    @abstractmethod
    async def get_media(self, media_id: str) -> Optional[Record]: ...

    @abstractmethod
    async def list_media(self, site_id: str, q: Optional[str], skip: int, take: int) -> dict: ...

    @abstractmethod
    async def all_media(self, site_id: str) -> list[Record]: ...

    @abstractmethod
    async def save_media(self, media: Record, *, create: bool) -> None: ...

    @abstractmethod
    async def delete_media(self, media_id: str) -> None: ...

    @abstractmethod
    async def get_media_by_path(self, site_id: str, path: str) -> Optional[Record]: ...

    @abstractmethod
    async def media_at_paths(self, paths: list[str]) -> list[Record]:
        """The links (of every site) to the files at exactly these paths."""

    @abstractmethod
    async def media_under(self, folder: str) -> list[Record]:
        """The links to the folder's files, at any depth (an exact, case-sensitive prefix)."""

    @abstractmethod
    async def patch_media(self, media_id: str, patch: Record) -> None:
        """Changes only the given columns of a link (``path``, ``fileName``, ``contentType``, ``etag``, ``size``, ``width``, ``height``)."""

    # -- data sets (global, not per site)
    @abstractmethod
    async def get_dataset(self, dataset_id: str) -> Optional[Record]: ...

    @abstractmethod
    async def list_datasets(self, skip: int, take: int) -> dict:
        """``{items, total}``, by name then id."""

    @abstractmethod
    async def all_datasets(self) -> list[Record]: ...

    @abstractmethod
    async def save_dataset(self, dataset: Record, *, create: bool) -> None:
        """A new data set with an id that exists raises StoreConflictError('dataset')."""

    @abstractmethod
    async def delete_dataset(self, dataset_id: str) -> None: ...

    # -- themes (installed packages: global, not per site)
    @abstractmethod
    async def get_theme(self, theme_id: str) -> Optional[Record]: ...

    @abstractmethod
    async def list_themes(self, q: Optional[str], skip: int, take: int) -> dict:
        """Installed themes ordered by name then id; ``q`` matches id, name, author or description (case-insensitive)."""

    @abstractmethod
    async def all_themes(self) -> list[Record]:
        """Every installed theme (the bundled-theme sync, the usage of themes); a few dozen at most."""

    @abstractmethod
    async def list_theme_files(self, theme_id: str) -> list[Record]:
        """The files of a theme without their bytes, ordered by path."""

    @abstractmethod
    async def get_theme_file(self, theme_id: str, path: str) -> Optional[Record]: ...

    @abstractmethod
    async def read_theme_files(self, theme_id: str) -> list[Record]:
        """Every file of the theme with its bytes (a build, an export, a check)."""

    @abstractmethod
    async def set_theme_trust(self, theme_id: str, trust: Record) -> bool:
        """Sets the trust of an installed theme without touching its files; False when it is not installed."""

    @abstractmethod
    async def save_theme(self, theme: Record, files: list[Record], *, replace: bool = False) -> None:
        """Installs or replaces (the old files go in the same transaction).  Without ``replace``, an id that exists raises StoreConflictError('theme').
        Replacing an installed theme raises the ``sourceRevision`` of every site that has it, read inside the same transaction."""

    @abstractmethod
    async def delete_theme(self, theme_id: str, *, unless_used: bool = False) -> bool:
        """Removes the theme and its files.  With ``unless_used`` nothing is removed (False) when a site uses it, decided in the same transaction."""

    @abstractmethod
    async def sites_using_theme(self, theme_id: str) -> list[Record]:
        """The sites that have this theme (``{id, name}``), by name."""

    @abstractmethod
    async def theme_usage(self) -> dict[str, int]:
        """How many sites use each theme id."""

    # -- presses of action buttons: accepted ones are rows, refusals only move a counter row of the action
    @abstractmethod
    async def add_press(self, press: Record) -> None:
        """Stores an accepted press (``{id, siteId, actionId, at, ipHash}``) and counts it in the action's counters."""

    @abstractmethod
    async def add_refusals(self, site_id: str, action_id: str, count: int, at: str, reason: str) -> None:
        """Adds ``count`` refused presses to the action's counters (the last refusal is ``at`` and ``reason``)."""

    @abstractmethod
    async def press_stats(self, site_id: str, action_id: str, since_7_days: str) -> Record:
        """``{total, last7Days, lastAt, refused, lastRefused: {at, reason} | None}``."""

    @abstractmethod
    async def delete_presses(self, site_id: str, action_id: Optional[str] = None) -> None:
        """Removes the counters and the presses of an action, or of the whole site."""

    @abstractmethod
    async def purge_presses(self, before: str) -> None:
        """Removes the accepted presses older than ``before`` (the counters stay)."""

    # -- versions
    @abstractmethod
    async def get_version_source(self, version_id: str) -> Optional[str]:
        """The source (JSON) the version was built from, when it was stored (a version made before it was: None)."""

    @abstractmethod
    async def get_version(self, version_id: str) -> Optional[Record]: ...

    @abstractmethod
    async def list_versions(self, site_id: str, skip: int, take: int) -> dict: ...

    @abstractmethod
    async def last_version_number(self, site_id: str) -> int: ...

    @abstractmethod
    async def get_version_file(self, version_id: str, path: str) -> Optional[Record]: ...

    @abstractmethod
    async def list_version_files(self, version_id: str) -> list[Record]: ...

    @abstractmethod
    async def list_version_paths(self, version_id: str) -> list[str]:
        """The paths of the files of a version, sorted, WITHOUT their content."""

    @abstractmethod
    async def delete_version(self, version_id: str) -> None: ...

    @abstractmethod
    async def set_active_version(self, site_id: str, version_id: Optional[str], updated_at: str) -> None: ...

    @abstractmethod
    async def commit_publish(self, commit: Record) -> list[str]:
        """The publish transaction.  ``commit``: ``{siteId, version, files, publish: [{pageId, revision, at}],
        unpublish: [pageId], redirectsToSave, redirectIdsToDelete, keepVersions, source?}`` (``source``: the bundle the version was built from, JSON without the theme's files).  A version number taken meanwhile
        raises StoreConflictError('version number'), a path twice in ``files`` StoreConflictError('version file').  Returns the ids of the versions it pruned."""

    # -- redirects
    @abstractmethod
    async def list_redirects(self, site_id: str, skip: int, take: int) -> dict: ...

    @abstractmethod
    async def all_redirects(self, site_id: str) -> list[Record]: ...

    @abstractmethod
    async def get_redirect(self, redirect_id: str) -> Optional[Record]: ...

    @abstractmethod
    async def find_redirect(self, site_id: str, from_path: str) -> Optional[Record]: ...

    @abstractmethod
    async def save_redirect(self, redirect: Record) -> None:
        """Inserts; a redirect from the same path already there raises StoreConflictError."""

    @abstractmethod
    async def delete_redirect(self, redirect_id: str) -> None: ...
