"""The site plugin's in-memory store (the default without a database; lost on a restart): the Node plugin's
``memory-store.ts``."""

from __future__ import annotations

from copy import deepcopy
from typing import Any, Optional

from .model import BUNDLE_PART_KINDS, Record, RevisionConflictError, SiteError, StoreConflictError, ACTIVE_VERSION_ERROR, media_patch_feeds, site_feeds_differ
from .store import SiteStore


def _copy(v: Any) -> Any:
    return deepcopy(v)


class MemorySiteStore(SiteStore):
    kind = "memory"

    def __init__(self) -> None:
        self._sites: dict[str, Record] = {}
        self._pages: dict[str, Record] = {}
        self._revisions: dict[tuple[str, int], Record] = {}
        self._menus: dict[str, Record] = {}
        self._parts: dict[str, Record] = {}
        self._forms: dict[str, Record] = {}
        self._submissions: dict[str, Record] = {}
        self._media: dict[str, Record] = {}
        self._versions: dict[str, Record] = {}
        self._version_files: dict[str, dict[str, Record]] = {}
        self._redirects: dict[str, Record] = {}
        self._datasets: dict[str, Record] = {}
        self._themes: dict[str, Record] = {}
        self._theme_files: dict[str, dict[str, Record]] = {}
        self._version_sources: dict[str, str] = {}
        self._presses: list[Record] = []
        self._counters: dict[tuple[str, str], Record] = {}

    # -- sites
    async def get_site(self, site_id: str) -> Optional[Record]:
        s = self._sites.get(site_id)
        return _copy(s) if s else None

    async def list_sites(self) -> list[Record]:
        return [_copy(s) for s in sorted(self._sites.values(), key=lambda s: (s["createdAt"], s["id"]))]

    def _raise(self, site_id: str) -> None:
        """Raises the ``sourceRevision`` of a site (a change that feeds its live pages)."""
        site = self._sites.get(site_id)
        if site is not None:
            site["sourceRevision"] = (site.get("sourceRevision") or 0) + 1

    def _raise_theme_users(self, theme_id: str) -> None:
        for s in self._sites.values():
            if s.get("themeId") == theme_id:
                self._raise(s["id"])

    async def bump_source(self, site_ids: list[str]) -> None:
        for i in site_ids:
            self._raise(i)

    async def save_site(self, site: Record, *, create: bool, expected_revision: Optional[int] = None, built: bool = False) -> None:
        current = self._sites.get(site["id"])
        if create and current:
            raise StoreConflictError("site")
        if not create and expected_revision is not None and (current is None or current["revision"] != expected_revision):
            raise RevisionConflictError()
        # an ordinary save never writes the publish state (publish and activate own it) nor the source revision (the store raises it)
        if not current or create:
            self._sites[site["id"]] = _copy({**site, "sourceRevision": 0})
            return
        feeds = not built and site_feeds_differ(current, site)
        self._sites[site["id"]] = _copy({**site, "activeVersionId": current["activeVersionId"], "sourceRevision": (current.get("sourceRevision") or 0) + (1 if feeds else 0)})

    async def delete_site(self, site_id: str) -> None:
        for p in [p for p in self._pages.values() if p["siteId"] == site_id]:
            await self.delete_page(p["id"])
        for m in [m for m in self._menus.values() if m["siteId"] == site_id]:
            del self._menus[m["id"]]
        for m in [m for m in self._parts.values() if m["siteId"] == site_id]:
            del self._parts[m["id"]]
        for f in [f for f in self._forms.values() if f["siteId"] == site_id]:
            await self.delete_form(f["id"])
        for m in [m for m in self._media.values() if m["siteId"] == site_id]:
            del self._media[m["id"]]
        for v in [v for v in self._versions.values() if v["siteId"] == site_id]:
            self._drop_version(v["id"])
        for r in [r for r in self._redirects.values() if r["siteId"] == site_id]:
            del self._redirects[r["id"]]
        await self.delete_presses(site_id)
        self._sites.pop(site_id, None)

    async def routing_table(self) -> list[Record]:
        return [{"siteId": s["id"], "pathPrefix": s["pathPrefix"], "hosts": list(s["hosts"]), "activeVersionId": s["activeVersionId"],
                 **({"maintenance": s["maintenance"]["message"], **({"retryAfter": s["maintenance"]["retryAfter"]} if s["maintenance"].get("retryAfter") else {})}
                    if s.get("maintenance") else {})}
                for s in self._sites.values() if s.get("activeVersionId")]

    async def count_sites(self) -> int:
        return len(self._sites)

    # -- pages
    async def get_page(self, page_id: str) -> Optional[Record]:
        p = self._pages.get(page_id)
        return _copy(p) if p else None

    async def list_pages(self, site_id: str) -> list[Record]:
        pages = [p for p in self._pages.values() if p["siteId"] == site_id]
        return [_copy(p) for p in sorted(pages, key=lambda p: (p["parentId"], p["position"], p["slug"]))]

    async def count_pages(self, site_id: Optional[str] = None) -> int:
        if site_id:
            return sum(1 for p in self._pages.values() if p["siteId"] == site_id)
        return len(self._pages)

    async def save_page(self, page: Record, *, create: bool, keep_revisions: int, revision: Optional[Record] = None,
                        expected_revision: Optional[int] = None) -> None:
        current = self._pages.get(page["id"])
        if create and current:
            raise StoreConflictError("page")
        if not create and expected_revision is not None and (current is None or current["revision"] != expected_revision):
            raise RevisionConflictError()
        for other in self._pages.values():
            if other["id"] != page["id"] and other["siteId"] == page["siteId"] and other["parentId"] == page["parentId"] and other["slug"] == page["slug"]:
                raise StoreConflictError("page slug")
        # an ordinary save never writes the publish state (status, published revision and time): publish and unpublish own it
        merged = ({**page, "status": current["status"], "publishedRevision": current["publishedRevision"], "publishedAt": current["publishedAt"]}
                  if current and not create else page)
        self._pages[page["id"]] = _copy(merged)
        if revision:
            self._revisions[(revision["pageId"], revision["revision"])] = _copy(revision)
            self._prune_revisions(merged, keep_revisions)

    def _prune_revisions(self, page: Record, keep: int) -> None:
        mine = sorted((r for r in self._revisions.values() if r["pageId"] == page["id"]), key=lambda r: -r["revision"])
        for r in mine[keep:]:
            if r["revision"] != page["publishedRevision"]:
                del self._revisions[(r["pageId"], r["revision"])]

    async def move_pages(self, moves: list[Record], updated_at: str, updated_by: Optional[str]) -> None:
        # as the SQL store's unique index (site, parent, slug): the whole move or nothing, StoreConflictError('page slug')
        after = {p["id"]: [p["siteId"], p["parentId"], p["slug"]] for p in self._pages.values()}
        for m in moves:
            if m["id"] in after:
                after[m["id"]][1] = m["parentId"]
        seen: set[tuple[str, str, str]] = set()
        for key in map(tuple, after.values()):
            if key in seen:
                raise StoreConflictError("page slug")
            seen.add(key)  # type: ignore[arg-type]
        for m in moves:
            p = self._pages.get(m["id"])
            if not p:
                continue
            p["parentId"] = m["parentId"]
            p["position"] = m["position"]
            if m.get("touch"):
                p["updatedAt"] = updated_at
                p["updatedBy"] = updated_by

    async def delete_page(self, page_id: str) -> None:
        self._pages.pop(page_id, None)
        for key in [k for k in self._revisions if k[0] == page_id]:
            del self._revisions[key]

    # -- revisions
    async def list_revisions(self, page_id: str, skip: int, take: int) -> dict:
        all_ = sorted((r for r in self._revisions.values() if r["pageId"] == page_id), key=lambda r: -r["revision"])
        return {"items": [{"revision": r["revision"], "createdAt": r["createdAt"], "createdBy": r["createdBy"]} for r in all_[skip:skip + take]],
                "total": len(all_)}

    async def get_revision(self, page_id: str, revision: int) -> Optional[Record]:
        r = self._revisions.get((page_id, revision))
        return _copy(r) if r else None

    async def get_revisions(self, keys: list[Record]) -> list[Record]:
        return [_copy(r) for r in (self._revisions.get((k["pageId"], k["revision"])) for k in keys) if r]

    # -- menus
    async def list_menus(self, site_id: str) -> list[Record]:
        return [_copy(m) for m in sorted((m for m in self._menus.values() if m["siteId"] == site_id), key=lambda m: (m["name"], m["id"]))]

    async def get_menu(self, menu_id: str) -> Optional[Record]:
        m = self._menus.get(menu_id)
        return _copy(m) if m else None

    async def save_menu(self, menu: Record, *, create: bool) -> None:
        if create and menu["id"] in self._menus:
            raise StoreConflictError("menu")
        self._menus[menu["id"]] = _copy(menu)
        self._raise(menu["siteId"])

    async def delete_menu(self, menu_id: str) -> None:
        menu = self._menus.pop(menu_id, None)
        if menu:
            self._raise(menu["siteId"])

    # -- parts
    async def list_parts(self, site_id: str) -> list[Record]:
        mine = (p for p in self._parts.values() if p["siteId"] == site_id)
        return [_copy(p) for p in sorted(mine, key=lambda p: (p["kind"], p["name"], p["id"]))]

    async def get_part(self, part_id: str) -> Optional[Record]:
        p = self._parts.get(part_id)
        return _copy(p) if p else None

    async def save_part(self, part: Record, *, create: bool, expected_revision: Optional[int] = None) -> None:
        current = self._parts.get(part["id"])
        if create and current:
            raise StoreConflictError("part")
        if not create and expected_revision is not None and (current is None or current["revision"] != expected_revision):
            raise RevisionConflictError()
        self._parts[part["id"]] = _copy(part)
        # only the kinds the engine renders feed pages; snippet and template are library items for the editor
        if part["kind"] in BUNDLE_PART_KINDS:
            self._raise(part["siteId"])

    async def delete_part(self, part_id: str) -> None:
        part = self._parts.pop(part_id, None)
        if part and part["kind"] in BUNDLE_PART_KINDS:
            self._raise(part["siteId"])

    # -- forms and submissions
    async def list_forms(self, site_id: str) -> list[Record]:
        return [_copy(f) for f in sorted((f for f in self._forms.values() if f["siteId"] == site_id), key=lambda f: (f["name"], f["id"]))]

    async def get_form(self, form_id: str) -> Optional[Record]:
        f = self._forms.get(form_id)
        return _copy(f) if f else None

    async def save_form(self, form: Record, *, create: bool) -> None:
        if create and form["id"] in self._forms:
            raise StoreConflictError("form")
        self._forms[form["id"]] = _copy(form)

    async def delete_form(self, form_id: str) -> None:
        self._forms.pop(form_id, None)
        for s in [s for s in self._submissions.values() if s["formId"] == form_id]:
            del self._submissions[s["id"]]

    async def submission_counts(self, form_ids: list[str]) -> dict[str, Record]:
        out: dict[str, Record] = {i: {"total": 0, "new": 0} for i in form_ids}
        for s in self._submissions.values():
            c = out.get(s["formId"])
            if c is None:
                continue
            c["total"] += 1
            if s["status"] == "new":
                c["new"] += 1
        return out

    async def new_submission_count(self) -> int:
        return sum(1 for s in self._submissions.values() if s["status"] == "new")

    async def get_submission(self, submission_id: str) -> Optional[Record]:
        s = self._submissions.get(submission_id)
        return _copy(s) if s else None

    async def save_submission(self, submission: Record) -> None:
        self._submissions[submission["id"]] = _copy(submission)

    async def set_submission_status(self, submission_id: str, status: str) -> None:
        s = self._submissions.get(submission_id)
        if s:
            s["status"] = status

    async def delete_submission(self, submission_id: str) -> None:
        self._submissions.pop(submission_id, None)

    async def set_submission_data(self, submission_id: str, data: Record) -> None:
        s = self._submissions.get(submission_id)
        if s:
            s["data"] = _copy(data)

    async def list_submissions(self, form_id: str, status: Any, skip: int, take: int) -> dict:
        wanted = None if not status else ([status] if isinstance(status, str) else list(status))
        all_ = [s for s in self._submissions.values() if s["formId"] == form_id and (wanted is None or s["status"] in wanted)]
        all_.sort(key=lambda s: (s["createdAt"], s["id"]), reverse=True)
        return {"items": [_copy(s) for s in all_[skip:skip + take]], "total": len(all_)}

    async def all_submissions(self, form_id: str) -> list[Record]:
        return [_copy(s) for s in sorted((s for s in self._submissions.values() if s["formId"] == form_id), key=lambda s: (s["createdAt"], s["id"]))]

    async def submissions_page(self, form_id: str, after: Optional[tuple[str, str]], take: int) -> list[Record]:
        mine = sorted((s for s in self._submissions.values() if s["formId"] == form_id), key=lambda s: (s["createdAt"], s["id"]))
        return [_copy(s) for s in mine if after is None or (s["createdAt"], s["id"]) > tuple(after)][:take]

    async def count_submissions_by_ip(self, form_id: str, ip_hash: str, since: str) -> int:
        return sum(1 for s in self._submissions.values() if s["formId"] == form_id and s["ipHash"] == ip_hash and s["createdAt"] >= since)

    async def purge_submissions(self, form_id: str, before: str) -> int:
        doomed = [s["id"] for s in self._submissions.values() if s["formId"] == form_id and s["createdAt"] < before and s["status"] != "approved"]
        for i in doomed:
            del self._submissions[i]
        return len(doomed)

    # -- media
    async def get_media(self, media_id: str) -> Optional[Record]:
        m = self._media.get(media_id)
        return _copy(m) if m else None

    async def list_media(self, site_id: str, q: Optional[str], skip: int, take: int) -> dict:
        needle = q.lower() if q else None
        all_ = [m for m in self._media.values()
                if m["siteId"] == site_id and (not needle or needle in m["fileName"].lower() or needle in m["alt"].lower())]
        all_.sort(key=lambda m: (m["createdAt"], m["id"]), reverse=True)
        return {"items": [_copy(m) for m in all_[skip:skip + take]], "total": len(all_)}

    async def all_media(self, site_id: str) -> list[Record]:
        return [_copy(m) for m in self._media.values() if m["siteId"] == site_id]

    async def save_media(self, media: Record, *, create: bool) -> None:
        if create and media["id"] in self._media:
            raise StoreConflictError("media")
        if any(m["id"] != media["id"] and m["siteId"] == media["siteId"] and m["path"] == media["path"] for m in self._media.values()):
            raise StoreConflictError("media path")
        was = self._media.get(media["id"])
        self._media[media["id"]] = _copy(media)
        if was and media_patch_feeds(was, media):
            self._raise(media["siteId"])

    async def get_media_by_path(self, site_id: str, path: str) -> Optional[Record]:
        m = next((m for m in self._media.values() if m["siteId"] == site_id and m["path"] == path), None)
        return _copy(m) if m else None

    async def media_at_paths(self, paths: list[str]) -> list[Record]:
        wanted = set(paths)
        return [_copy(m) for m in self._media.values() if m["path"] in wanted]

    async def media_under(self, folder: str) -> list[Record]:
        prefix = folder if folder.endswith("/") else folder + "/"
        return [_copy(m) for m in self._media.values() if m["path"] == folder or m["path"].startswith(prefix)]

    async def patch_media(self, media_id: str, patch: Record) -> None:
        m = self._media.get(media_id)
        if m:
            clean = {k: v for k, v in patch.items() if k in ("path", "fileName", "contentType", "etag", "size", "width", "height")}
            self._media[media_id] = {**m, **clean}
            # a replaced file (other bytes) or a moved one (other address) changes the pages that show it; a new alt text or a rename of the display name does not
            if media_patch_feeds(m, clean):
                self._raise(m["siteId"])

    async def delete_media(self, media_id: str) -> None:
        self._media.pop(media_id, None)

    # -- data sets
    async def get_dataset(self, dataset_id: str) -> Optional[Record]:
        d = self._datasets.get(dataset_id)
        return _copy(d) if d else None

    async def all_datasets(self) -> list[Record]:
        return [_copy(d) for d in sorted(self._datasets.values(), key=lambda d: (d["name"], d["id"]))]

    async def list_datasets(self, skip: int, take: int) -> dict:
        all_ = await self.all_datasets()
        return {"items": all_[skip:skip + take], "total": len(all_)}

    async def save_dataset(self, dataset: Record, *, create: bool) -> None:
        if create and dataset["id"] in self._datasets:
            raise StoreConflictError("dataset")
        self._datasets[dataset["id"]] = _copy(dataset)

    async def delete_dataset(self, dataset_id: str) -> None:
        self._datasets.pop(dataset_id, None)

    # -- themes
    async def get_theme(self, theme_id: str) -> Optional[Record]:
        t = self._themes.get(theme_id)
        return _copy(t) if t else None

    async def list_themes(self, q: Optional[str], skip: int, take: int) -> dict:
        needle = (q or "").strip().lower()
        all_ = [t for t in self._themes.values()
                if not needle or any(needle in str(t[k]).lower() for k in ("id", "name", "author", "description"))]
        all_.sort(key=lambda t: (t["name"], t["id"]))
        return {"items": [_copy(t) for t in all_[skip:skip + take]], "total": len(all_)}

    async def all_themes(self) -> list[Record]:
        return [_copy(t) for t in sorted(self._themes.values(), key=lambda t: (t["name"], t["id"]))]

    async def list_theme_files(self, theme_id: str) -> list[Record]:
        files = sorted(self._theme_files.get(theme_id, {}).values(), key=lambda f: f["path"])
        return [{k: v for k, v in f.items() if k != "content"} for f in files]

    async def get_theme_file(self, theme_id: str, path: str) -> Optional[Record]:
        f = self._theme_files.get(theme_id, {}).get(path)
        return _copy(f) if f else None

    async def read_theme_files(self, theme_id: str) -> list[Record]:
        return [_copy(f) for f in sorted(self._theme_files.get(theme_id, {}).values(), key=lambda f: f["path"])]

    async def save_theme(self, theme: Record, files: list[Record], *, replace: bool = False) -> None:
        if not replace and theme["id"] in self._themes:
            raise StoreConflictError("theme")
        if len({f["path"] for f in files}) != len(files):
            raise StoreConflictError("theme file")
        replaced = theme["id"] in self._themes
        self._themes[theme["id"]] = _copy(theme)
        self._theme_files[theme["id"]] = {f["path"]: _copy(f) for f in files}
        # a theme is global: the sites that use it get other files
        if replaced:
            self._raise_theme_users(theme["id"])

    async def set_theme_trust(self, theme_id: str, trust: Record) -> bool:
        found = self._themes.get(theme_id)
        if not found:
            return False
        changed = ((found.get("trust") or {}).get("trusted") is True) != (trust.get("trusted") is True)
        found["trust"] = _copy(trust)
        # whether the theme's scripts run changes the pages
        if changed and found.get("hasScripts"):
            self._raise_theme_users(theme_id)
        return True

    async def delete_theme(self, theme_id: str, *, unless_used: bool = False) -> bool:
        if unless_used and any(s.get("themeId") == theme_id for s in self._sites.values()):
            return False
        self._themes.pop(theme_id, None)
        self._theme_files.pop(theme_id, None)
        return True

    async def sites_using_theme(self, theme_id: str) -> list[Record]:
        return [{"id": s["id"], "name": s["name"]} for s in sorted((s for s in self._sites.values() if s.get("themeId") == theme_id), key=lambda s: (s["name"], s["id"]))]

    async def theme_usage(self) -> dict[str, int]:
        usage: dict[str, int] = {}
        for s in self._sites.values():
            if s.get("themeId"):
                usage[s["themeId"]] = usage.get(s["themeId"], 0) + 1
        return usage

    # -- presses of action buttons
    def _counter_of(self, site_id: str, action_id: str) -> Record:
        return self._counters.setdefault((site_id, action_id), {"pressed": 0, "refused": 0, "lastPressedAt": None, "lastRefusedAt": None, "reason": None})

    async def add_press(self, press: Record) -> None:
        self._presses.append(_copy(press))
        c = self._counter_of(press["siteId"], press["actionId"])
        c["pressed"] += 1
        c["lastPressedAt"] = press["at"]

    async def add_refusals(self, site_id: str, action_id: str, count: int, at: str, reason: str) -> None:
        c = self._counter_of(site_id, action_id)
        c["refused"] += count
        c["lastRefusedAt"] = at
        c["reason"] = reason

    async def press_stats(self, site_id: str, action_id: str, since_7_days: str) -> Record:
        c = self._counters.get((site_id, action_id))
        return {
            "total": c["pressed"] if c else 0,
            "last7Days": sum(1 for p in self._presses if p["siteId"] == site_id and p["actionId"] == action_id and p["at"] >= since_7_days),
            "lastAt": c["lastPressedAt"] if c else None, "refused": c["refused"] if c else 0,
            "lastRefused": {"at": c["lastRefusedAt"], "reason": c["reason"] or "refused"} if c and c["lastRefusedAt"] else None,
        }

    async def delete_presses(self, site_id: str, action_id: Optional[str] = None) -> None:
        self._presses = [p for p in self._presses if not (p["siteId"] == site_id and (action_id is None or p["actionId"] == action_id))]
        for key in [k for k in self._counters if k[0] == site_id and (action_id is None or k[1] == action_id)]:
            del self._counters[key]

    async def purge_presses(self, before: str) -> None:
        self._presses = [p for p in self._presses if p["at"] >= before]

    # -- versions
    async def get_version_source(self, version_id: str) -> Optional[str]:
        return self._version_sources.get(version_id)

    async def get_version(self, version_id: str) -> Optional[Record]:
        v = self._versions.get(version_id)
        return _copy(v) if v else None

    async def list_versions(self, site_id: str, skip: int, take: int) -> dict:
        all_ = sorted((v for v in self._versions.values() if v["siteId"] == site_id), key=lambda v: -v["number"])
        return {"items": [_copy(v) for v in all_[skip:skip + take]], "total": len(all_)}

    async def last_version_number(self, site_id: str) -> int:
        return max([0] + [v["number"] for v in self._versions.values() if v["siteId"] == site_id])

    async def get_version_file(self, version_id: str, path: str) -> Optional[Record]:
        f = self._version_files.get(version_id, {}).get(path)
        return _copy(f) if f else None

    async def list_version_files(self, version_id: str) -> list[Record]:
        return [_copy(f) for f in sorted(self._version_files.get(version_id, {}).values(), key=lambda f: f["path"])]

    async def list_version_paths(self, version_id: str) -> list[str]:
        return sorted(self._version_files.get(version_id, {}))

    async def delete_version(self, version_id: str) -> None:
        found = self._versions.get(version_id)
        site = self._sites.get(found["siteId"]) if found else None
        if site is not None and site["activeVersionId"] == version_id:
            raise ACTIVE_VERSION_ERROR()
        self._drop_version(version_id)

    def _drop_version(self, version_id: str) -> None:
        self._versions.pop(version_id, None)
        self._version_files.pop(version_id, None)
        self._version_sources.pop(version_id, None)

    async def set_active_version(self, site_id: str, version_id: Optional[str], updated_at: str) -> None:
        s = self._sites.get(site_id)
        if s:
            if version_id is not None and version_id not in self._versions:
                raise SiteError("the version is gone", 409, None, "version_gone")
            s["activeVersionId"] = version_id
            s["updatedAt"] = updated_at

    async def commit_publish(self, commit: Record) -> list[str]:
        site = self._sites.get(commit["siteId"])
        if not site:
            raise StoreConflictError("site")
        version = commit["version"]
        if any(v["siteId"] == commit["siteId"] and v["number"] == version["number"] for v in self._versions.values()):
            raise StoreConflictError("version number")
        if version["id"] in self._versions:
            raise StoreConflictError("version file")
        if len({f["path"] for f in commit["files"]}) != len(commit["files"]):
            raise StoreConflictError("version file")
        for p in commit["publish"]:
            page = self._pages.get(p["pageId"])
            if page:
                page.update({"status": "published", "publishedRevision": p["revision"], "publishedAt": p["at"]})
        for page_id in commit["unpublish"]:
            page = self._pages.get(page_id)
            if page:
                page.update({"status": "draft", "publishedRevision": None, "publishedAt": None})
        self._versions[version["id"]] = _copy(version)
        self._version_files[version["id"]] = {f["path"]: _copy(f) for f in commit["files"]}
        if commit.get("source") is not None:
            self._version_sources[version["id"]] = commit["source"]
        site["activeVersionId"] = version["id"]
        site["updatedAt"] = version["createdAt"]
        for rid in commit["redirectIdsToDelete"]:
            self._redirects.pop(rid, None)
        for r in commit["redirectsToSave"]:
            for other in list(self._redirects.values()):
                if other["siteId"] == r["siteId"] and other["fromPath"] == r["fromPath"] and other["id"] != r["id"]:
                    del self._redirects[other["id"]]
            self._redirects[r["id"]] = _copy(r)
        mine = sorted((v for v in self._versions.values() if v["siteId"] == commit["siteId"]), key=lambda v: -v["number"])
        pruned: list[str] = []
        for v in mine[commit["keepVersions"]:]:
            if v["id"] == site["activeVersionId"]:
                continue
            del self._versions[v["id"]]
            self._version_files.pop(v["id"], None)
            self._version_sources.pop(v["id"], None)
            pruned.append(v["id"])
        return pruned

    # -- redirects
    async def list_redirects(self, site_id: str, skip: int, take: int) -> dict:
        all_ = sorted((r for r in self._redirects.values() if r["siteId"] == site_id), key=lambda r: r["fromPath"])
        return {"items": [_copy(r) for r in all_[skip:skip + take]], "total": len(all_)}

    async def all_redirects(self, site_id: str) -> list[Record]:
        return [_copy(r) for r in self._redirects.values() if r["siteId"] == site_id]

    async def get_redirect(self, redirect_id: str) -> Optional[Record]:
        r = self._redirects.get(redirect_id)
        return _copy(r) if r else None

    async def find_redirect(self, site_id: str, from_path: str) -> Optional[Record]:
        for r in self._redirects.values():
            if r["siteId"] == site_id and r["fromPath"] == from_path:
                return _copy(r)
        return None

    async def save_redirect(self, redirect: Record) -> None:
        if any(r["siteId"] == redirect["siteId"] and r["fromPath"] == redirect["fromPath"] and r["id"] != redirect["id"] for r in self._redirects.values()):
            raise StoreConflictError("redirect")
        self._redirects[redirect["id"]] = _copy(redirect)

    async def delete_redirect(self, redirect_id: str) -> None:
        self._redirects.pop(redirect_id, None)
