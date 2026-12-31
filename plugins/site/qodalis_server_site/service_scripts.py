"""The owner's own scripts on the service: ``scripts`` and ``consent`` of a site (read and checked on ``PUT /sites/{id}``, listed on ``GET /sites/{id}/scripts``), the
catalogue of presets, what a version records of its scripts and the check on activating a version.  The Node plugin's ``service.ts`` (``listScripts``,
``readScripts``, ``readConsent``, ``versionMeta``, ``scriptsOnlyIn``).  This server never renders: the Console builds, and ``service_publish`` verifies the upload."""

from __future__ import annotations

import copy
import re
from typing import Any, Optional

from .model import SiteError, SitePermissions, is_trusted_theme
from .site_scripts import (
    enabled_script_ids, engine_script_addresses, script_hosts_of, script_identity, site_script_bodies, site_script_presets, validate_site_scripts,
)
from .site_texts import has_lone_surrogate, js_keys
from .tree import block_types_of  # noqa: F401 - re-exported

Json = dict[str, Any]

_SITE_SCRIPT_FILE = re.compile(r"/assets/site\.[0-9a-f]{20}\.js", re.A)
_CONSENT_KEYS = ("text", "accept", "reject")
_CONTROL = re.compile("[\x00-\x1f]")



class SiteScriptsMixin:
    async def live_runs_unsandboxed_script(self, site: Json) -> bool:
        """Whether the pages of the LIVE version run a script on the server's own origin (no sandbox), from the same facts as the serve-time page policy
        (``page_policy``): an owner script of the version, the script of a trusted (or bundled) theme that is still installed, trusted and allowed to run, or the
        script of a block pack the version uses that is registered and on.  False without a live version."""
        version = await self.store.get_version(site["activeVersionId"]) if site.get("activeVersionId") else None  # type: ignore[attr-defined]
        if not version:
            return False
        ids = version.get("scriptIds")
        if ids:
            return True
        if ids is None:
            # a version made before identities were recorded, or one with no owner script: the files of its own scripts decide (the engine's own are not the owner's)
            engine = engine_script_addresses()
            if any(_SITE_SCRIPT_FILE.fullmatch(p) and p not in engine for p in await self.store.list_version_paths(version["id"])):  # type: ignore[attr-defined]
                return True
        if version.get("themeScripts") and version.get("themeId"):
            record = await self.store.get_theme(version["themeId"])  # type: ignore[attr-defined]
            if record and self.themes.scripts_active(record):  # type: ignore[attr-defined]
                # a trusted theme's script runs on the server's origin; an uploaded theme's runs sandboxed and takes the whole page into its sandbox (no owner script here),
                # so a block pack's script on that page is sandboxed too: nothing runs on the server's own origin
                return version.get("themeTrusted") is True and is_trusted_theme(record)
        for used in version.get("packs") or []:
            pack = self.blocks.pack(used.get("id"))  # type: ignore[attr-defined]
            if pack and pack.get("js"):
                return True
        return False

    async def list_scripts(self, site_id: str, caller: Any) -> Json:
        """``GET /sites/{id}/scripts``: the owner's scripts of a site (code included: it is the owner's own), the consent banner texts and whether the theme's own script
        runs (and why not).  Needs ``site:read``."""
        self.require(caller, SitePermissions.READ)  # type: ignore[attr-defined]
        site = await self.require_site(site_id)  # type: ignore[attr-defined]
        return {"scripts": copy.deepcopy(site.get("scripts") or []), "consent": copy.deepcopy(site.get("consent") or {}),
                "themeScripts": await self.theme_script_state(site),  # type: ignore[attr-defined]
                "packWarnings": await self.pack_origin_warnings(site)}

    def script_presets(self) -> Json:
        """``GET /script-presets``: the catalogue of script presets (analytics and the like) the engine knows, for the Console and the commands."""
        return {"items": copy.deepcopy(site_script_presets())}

    async def _read_scripts(self, body: Json, site_id: str) -> Optional[list[Json]]:
        """``scripts``: the owner's own scripts (at most 20), checked as the engine checks them; absent: unchanged.  400 ``invalid_scripts`` with the list of problems."""
        if "scripts" not in body:
            return None
        pages = await self.store.list_pages(site_id)  # type: ignore[attr-defined]
        errors = validate_site_scripts(body["scripts"], [p["id"] for p in pages])
        if errors:
            raise SiteError(f"the scripts are not valid: {errors[0]['message']}", 400, "scripts", "invalid_scripts", {"errors": errors})
        return copy.deepcopy(body["scripts"])

    def _read_consent(self, body: Json) -> Optional[Json]:
        """``consent``: the banner texts ``{text?, accept?, reject?}`` (each at most 300 characters, no control character or lone surrogate); absent: unchanged."""
        if "consent" not in body:
            return None
        consent = body["consent"]
        if not isinstance(consent, dict):
            raise SiteError("consent must be an object: text, accept, reject", 400, "consent")
        out: Json = {}
        for key in _CONSENT_KEYS:
            value = consent.get(key)
            if value is None or (isinstance(value, str) and value == ""):
                continue
            if not isinstance(value, str) or len(value) > 300 or _CONTROL.search(value) or has_lone_surrogate(value):
                raise SiteError(f"consent.{key} must be text of at most 300 characters", 400, f"consent.{key}")
            out[key] = value
        extra = next((k for k in js_keys(consent) if k not in _CONSENT_KEYS), None)
        if extra is not None:
            raise SiteError(f"consent has an unknown key: {extra}", 400, "consent")
        return out

    @staticmethod
    def _used_pack_blocks(bundle: Json) -> dict[str, list[str]]:
        """The block types of each pack that the pages and parts of a bundle use: ``{pack id: [type, ...]}``.  Read from the block tree (``block_types_of``), never from
        a substring of the text: a text that contains ``"type":"<pack>:<name>"`` is not a block."""
        packs = bundle.get("packs") or []
        if not packs:
            return {}
        types = block_types_of([bundle.get("pages"), bundle.get("parts") or []])
        return {p["id"]: [b["type"] for b in p.get("blocks") or [] if b["type"] in types] for p in packs if any(t.startswith(p["id"] + ":") for t in types)}

    async def _version_meta(self, bundle: Json) -> Json:
        """What the build is made of, recorded on the version: the theme's source (and whether it was trusted) and the hashes of its script files, the identity of
        each of the owner's scripts that is on (with a label to tell a person which one it is), and the block packs its pages use (``packs``: ``{id, hash}``, and
        ``packBlocks``: the block types of each, for the warnings about a sandboxed page)."""
        from .block_packs import pack_hash

        from .service_publish import script_hash

        theme = bundle.get("theme")
        record = await self.store.get_theme(theme["id"]) if theme else None  # type: ignore[attr-defined]
        source = record.get("source") if record else None
        theme_scripts = [script_hash(j["content"]) for j in (theme or {}).get("js") or []]
        scripts = (bundle.get("site") or {}).get("scripts") or []
        ids = enabled_script_ids(scripts)
        labels = {script_identity(x): {"id": x["id"], "name": x["name"], "kind": x["kind"]} for x in scripts if x.get("enabled") is True}
        used = self._used_pack_blocks(bundle)
        packs = [{"id": p["id"], "hash": pack_hash(p)} for p in bundle.get("packs") or [] if p["id"] in used]
        return {**({"themeSource": source, "themeTrusted": is_trusted_theme(record)} if source else {}),
                **({"themeScripts": theme_scripts} if theme_scripts else {}),
                # always recorded (an empty list too): a version without it is one from before identities, and reading it means looking at its files
                "scriptIds": ids, **({"scriptLabels": labels} if ids else {}),
                **({"packs": packs, "packBlocks": {k: v for k, v in used.items() if v}} if packs else {})}

    async def _origin_warnings(self, theme_id: Optional[str], scripts: Optional[list], used: dict[str, list[str]]) -> list[Json]:
        """The blocks of packs that name ``publicRoutes`` on a page whose theme script runs sandboxed (an uploaded theme's script, none of the owner's): the page has no
        origin, so the block cannot reach its data.  ``used``: ``{pack id: [block type]}`` of the pages."""
        record = await self.store.get_theme(theme_id) if theme_id else None  # type: ignore[attr-defined]
        if not record or not record.get("hasScripts") or not self.themes.scripts_active(record) or is_trusted_theme(record):  # type: ignore[attr-defined]
            return []
        if any(isinstance(x, dict) and x.get("enabled") is True for x in scripts or []):
            return []
        out: list[Json] = []
        for pack in self.blocks.bundle_packs():  # type: ignore[attr-defined]
            if not pack.get("publicRoutes"):
                continue
            for block in pack["blocks"]:
                if block["type"] in used.get(pack["id"], []):
                    out.append({"code": "pack_needs_origin", "params": {"block": block["type"], "pack": pack["id"], "theme": record["id"]}})
        return out

    async def _pack_origin_texts(self, bundle: Json) -> list[str]:
        """The same as publish warnings (text), for a bundle about to be published."""
        found = await self._origin_warnings((bundle.get("theme") or {}).get("id"), (bundle.get("site") or {}).get("scripts"), self._used_pack_blocks(bundle))
        return [f'pack_needs_origin: The block {w["params"]["block"]} ({w["params"]["pack"]}) cannot load its data on this page while the script of the theme "{w["params"]["theme"]}" '
                "is sandboxed; trust the theme or switch its script off" for w in found]

    async def pack_origin_warnings(self, site: Json) -> list[Json]:
        """``packWarnings`` of a site: what its live version has that the sandbox of its theme's script stops (``GET /sites/{id}``, next to ``themeScripts``)."""
        version = await self.store.get_version(site["activeVersionId"]) if site.get("activeVersionId") else None  # type: ignore[attr-defined]
        if not version:
            return []
        return await self._origin_warnings(version.get("themeId"), site.get("scripts"), version.get("packBlocks") or {})

    async def _scripts_only_in(self, version: Json, site: Json) -> list[Json]:
        """The owner's scripts a version has that the site's own scripts do not have now, by identity (kind, address, integrity, crossorigin and attributes, code or
        preset, placement, pages, consent: ``script_identity``): a script that was removed or changed on purpose (maybe because it was compromised) comes back only
        with ``site:scripts``.  A version made before identities were recorded is compared by its script files and outside hosts instead."""
        scripts = site.get("scripts") or []
        if version.get("scriptIds") is not None:
            live = [x for x in scripts if x.get("enabled") is True]
            now = {script_identity(x) for x in live}
            out = []
            for digest in version["scriptIds"]:
                if digest in now:
                    continue
                label = (version.get("scriptLabels") or {}).get(digest)
                # the site has a script of that id with other contents now: the version has the older one ("changed"); else the script was removed and comes back ("added")
                change = "changed" if label and any(x.get("id") == label["id"] for x in live) else "added"
                out.append({**({"id": label["id"]} if label else {}), "name": label["name"] if label else "a script", "kind": label["kind"] if label else "unknown",
                            "change": change})
            return out
        engine = engine_script_addresses()
        now_files = {a for a in site_script_bodies(scripts) if a not in engine}
        hosts = script_hosts_of(scripts)
        files = [p for p in await self.store.list_version_paths(version["id"])  # type: ignore[attr-defined]
                 if _SITE_SCRIPT_FILE.fullmatch(p) and p not in engine]
        extra = [p for p in files if p not in now_files] + [h for h in (version.get("scriptHosts") or []) if h not in hosts]
        return [{"name": "a script", "kind": "unknown", "change": "added"} for _ in extra]
