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

Json = dict[str, Any]

_SITE_SCRIPT_FILE = re.compile(r"/assets/site\.[0-9a-f]{20}\.js", re.A)
_CONSENT_KEYS = ("text", "accept", "reject")
_CONTROL = re.compile("[\x00-\x1f]")


class SiteScriptsMixin:
    async def list_scripts(self, site_id: str, caller: Any) -> Json:
        """``GET /sites/{id}/scripts``: the owner's scripts of a site (code included: it is the owner's own), the consent banner texts and whether the theme's own script
        runs (and why not).  Needs ``site:read``."""
        self.require(caller, SitePermissions.READ)  # type: ignore[attr-defined]
        site = await self.require_site(site_id)  # type: ignore[attr-defined]
        return {"scripts": copy.deepcopy(site.get("scripts") or []), "consent": copy.deepcopy(site.get("consent") or {}),
                "themeScripts": await self.theme_script_state(site)}  # type: ignore[attr-defined]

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

    async def _version_meta(self, bundle: Json) -> Json:
        """What the build is made of, recorded on the version: the theme's source (and whether it was trusted) and the hashes of its script files, and the identity of
        each of the owner's scripts that is on (with a label to tell a person which one it is)."""
        from .service_publish import script_hash

        theme = bundle.get("theme")
        record = await self.store.get_theme(theme["id"]) if theme else None  # type: ignore[attr-defined]
        source = record.get("source") if record else None
        theme_scripts = [script_hash(j["content"]) for j in (theme or {}).get("js") or []]
        scripts = (bundle.get("site") or {}).get("scripts") or []
        ids = enabled_script_ids(scripts)
        labels = {script_identity(x): {"id": x["id"], "name": x["name"], "kind": x["kind"]} for x in scripts if x.get("enabled") is True}
        return {**({"themeSource": source, "themeTrusted": is_trusted_theme(record)} if source else {}),
                **({"themeScripts": theme_scripts} if theme_scripts else {}),
                **({"scriptIds": ids, "scriptLabels": labels} if ids else {})}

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
        files = [f["path"] for f in await self.store.list_version_files(version["id"])  # type: ignore[attr-defined]
                 if _SITE_SCRIPT_FILE.fullmatch(f["path"]) and f["path"] not in engine]
        extra = [p for p in files if p not in now_files] + [h for h in (version.get("scriptHosts") or []) if h not in hosts]
        return [{"name": "a script", "kind": "unknown", "change": "added"} for _ in extra]
