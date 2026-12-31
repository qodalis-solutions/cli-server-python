"""Block packs: blocks that other server plugins add to the site builder (``site.blocks``; the Node plugin's ``block-packs.ts``, spec "Blocks from other plugins" of
``2026-12-30-site-themes-design.md``).  A pack is a theme's own blocks without the look (``{id, name, blocks, css?, js?, files, publicRoutes?}``); it lives in
memory and dies with its plugin.  A pack's script runs in the visitors' browsers, so every check here is a security boundary (the rules the ports copy are in
"Block packs rules" and "Review 3 rules" of the Node plugin's CHOICES.md)."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from typing import Any, Awaitable, Callable, Optional

from .bundle import canonical_json, sha256_hex
from .model import SiteError
from .theme_package import check_block_pack
from .themes import is_served_theme_path, theme_content_type

Json = dict[str, Any]

#: The most packs a server holds (a plugin registers one).
MAX_BLOCK_PACKS = 100
#: The most public routes a pack names (the engine's own limit).
MAX_PACK_ROUTES = 8

_OWNER = re.compile(r"[a-z][a-z0-9-]{1,39}", re.A)
#: The block properties a pack keeps (everything else a plugin put on a block is dropped).
_KNOWN_BLOCK_KEYS = ("type", "name", "category", "icon", "description", "template", "container", "needsStorage")


def _public_route(owner: str) -> "re.Pattern[str]":
    """A pack route is under the anonymous prefix of its own plugin, ``/api/qd/<plugin>/public/``: letters, digits and ``._~-``, no query, no ``..``, no ``*``."""
    return re.compile("/api/qd/" + re.escape(owner) + r"/public(?:/[A-Za-z0-9._~-]{1,64}){0,6}/?", re.A)


def _bytes(content: Any) -> bytes:
    return content.encode("utf-8", "surrogatepass") if isinstance(content, str) else bytes(content)


def _text(file: Json) -> str:
    content = file["content"]
    return content if isinstance(content, str) else bytes(content).decode("utf-8", "replace")


def pack_hash(pack: Json) -> str:
    """A hash of everything a pack builds into a page (its blocks, templates, stylesheets, scripts, files and routes): two packs with one hash build the same pages."""
    files = [[f["path"], hashlib.sha256(_bytes(f["content"])).hexdigest()] for f in sorted(pack["files"], key=lambda f: f["path"])]
    body = canonical_json({"blocks": pack["blocks"], "css": pack.get("css") or [], "js": pack.get("js") or [], "files": files, "publicRoutes": pack.get("publicRoutes") or []})
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:20]


def script_hash(body: str) -> str:
    """The first 20 hex characters of the SHA-256 of a script's text: its name in a built page."""
    return sha256_hex(body)[:20]


class _Held:
    __slots__ = ("pack", "owner", "registered_at", "warnings")

    def __init__(self, pack: Json, owner: str, registered_at: str, warnings: list) -> None:
        self.pack = pack
        self.owner = owner
        self.registered_at = registered_at
        self.warnings = warnings


class SiteBlockPacks:
    """``site.blocks``: ``register(pack, plugin)`` and ``unregister(id)`` for the plugins; the service reads the rest."""

    def __init__(self, *, now: Callable[[], str], warn: Callable[[str], None], on_change: Optional[Callable[[], None]] = None,
                 has_theme: Optional[Callable[[str], bool]] = None, capabilities_of: Optional[Callable[[str], Optional[list]]] = None,
                 disabled: Optional[Callable[[], list]] = None, save_disabled: Optional[Callable[[list], Awaitable[None]]] = None) -> None:
        #: ``() -> ISO time``.
        self._now = now
        self._warn = warn
        self._on_change = on_change
        #: Whether an installed theme has this id (a pack and a theme never share one: their block types share the prefix).
        self._has_theme = has_theme
        #: The seam of the capabilities a plugin declared (``visitor-scripts`` for a pack with scripts, ``site-blocks`` for any): ``plugin id -> list`` of what it
        #: declared, or ``None`` for a plugin the server did not load (the host's own code).  Absent: every plugin is allowed (the capabilities are a later step).
        self._capabilities_of = capabilities_of
        #: The ids the administrator switched off (read on every use, so a change is effective at once), and how to save a change.
        self._disabled = disabled
        self._save_disabled = save_disabled
        self._off: set[str] = set()
        self._packs: dict[str, _Held] = {}
        #: Whether a page of the origin is served by a site on its own host name (set by the service): plugins use it to send CORS headers to exactly those pages.
        self.origin_allowed: Optional[Callable[[str], Awaitable[bool]]] = None
        #: Bumped on every change: the caches that depend on the packs.
        self.revision = 0

    # -- switching off

    def is_disabled(self, pack_id: str) -> bool:
        return pack_id in (self._disabled() if self._disabled else self._off)

    async def set_disabled(self, pack_id: str, disabled: bool) -> None:
        """Switches a pack off or on (the setting ``disabledBlockPacks``); the pack need not be registered at the moment."""
        now = set(self._disabled() if self._disabled else self._off)
        if disabled:
            now.add(pack_id)
        else:
            now.discard(pack_id)
        if self._save_disabled:
            await self._save_disabled(sorted(now))
        else:
            self._off = now
        self.revision += 1
        self._changed()

    def _changed(self) -> None:
        if self._on_change:
            self._on_change()

    # -- registering

    def register(self, pack: Any, plugin: Optional[str] = None) -> Json:
        """``site.blocks.register(pack, plugin?)``: checks the pack with the engine's rules and holds it (the same plugin registering the same id again replaces it).
        A plugin the loader initialised gets ``site.blocks`` bound to its own identity (:meth:`bound_to`): the owner is then the loader's word and an argument of the
        plugin is ignored.  A host that registers in code names the owner itself (``plugin``; default: the first part of the pack id, up to the first ``-``).  The pack id
        must be that id or start with ``<plugin>-``, its ``publicRoutes`` must be under ``/api/qd/<plugin>/public/``, and a pack held for another plugin is never replaced.  A bad pack is refused,
        its errors are logged and returned; this never raises, so a plugin that registers a bad pack still loads.  The pack is copied (known properties only): a
        later change of the object the plugin kept changes nothing here.  ``{ok, errors, warnings}``."""

        def issue(message: str, code: str = "invalid_pack") -> Json:
            return {"path": "pack", "code": code, "message": message}

        def fail(errors: list) -> Json:
            shown = pack.get("id") if isinstance(pack, dict) else None
            try:
                self._warn(f"site: the block pack {str(shown)[:60]} was refused: " + "; ".join(f"{e['path']}: {e['message']}" for e in errors)[:1000])
            except Exception:  # noqa: BLE001
                pass
            return {"ok": False, "errors": errors, "warnings": []}

        try:
            if not isinstance(pack, dict) or not isinstance(pack.get("id"), str):
                return fail([issue("the pack must be an object with an id")])
            pack_id: str = pack["id"]
            owner = plugin if plugin is not None else pack_id.split("-")[0]
            if not isinstance(owner, str) or not _OWNER.fullmatch(owner):
                return fail([issue("the plugin id is [a-z][a-z0-9-]{1,39}", "invalid_plugin")])
            if pack_id != owner and not pack_id.startswith(owner + "-"):
                return fail([issue(f'the pack id must be the plugin id "{owner}" or start with "{owner}-"', "invalid_pack_id")])
            # a pack with scripts runs code in the visitors' browsers: the plugin must have declared `visitor-scripts` (a pack without scripts: `site-blocks`)
            declared = self._capabilities_of(owner) if self._capabilities_of else None
            if declared is not None:
                missing = [c for c in [*(["visitor-scripts"] if pack.get("js") else []), "site-blocks"] if c not in declared]
                if missing:
                    return fail([issue(f'the plugin "{owner}" did not declare the capabilit{"y" if len(missing) == 1 else "ies"} {", ".join(missing)} '
                                       "(capabilities in its plugin entry): its block pack is refused", "capability_missing")])
            held = self._packs.get(pack_id)
            if held is not None and held.owner != owner:
                return fail([issue(f'the pack id "{pack_id}" is held by the plugin "{held.owner}"', "pack_id_taken")])
            if self._has_theme and self._has_theme(pack_id):
                return fail([issue(f'a theme with the id "{pack_id}" is installed: a pack and a theme cannot share an id', "pack_id_is_theme")])
            if held is None and len(self._packs) >= MAX_BLOCK_PACKS:
                return fail([issue(f"at most {MAX_BLOCK_PACKS} block packs", "too_many_packs")])
            routes = pack.get("publicRoutes")
            routes = [] if routes is None else routes
            pattern = _public_route(owner)
            if (not isinstance(routes, list) or len(routes) > MAX_PACK_ROUTES
                    or any(not isinstance(r, str) or not pattern.fullmatch(r) or any(seg in (".", "..") for seg in r.split("/")) for r in routes)):
                return fail([issue(f"publicRoutes is at most {MAX_PACK_ROUTES} addresses under /api/qd/{owner}/public/ (no query, no wildcard)", "invalid_public_routes")])
            result = check_block_pack(pack)
            if result["errors"]:
                return fail(result["errors"])
            copied = self._copy(pack, routes)
            if held is not None and pack_hash(held.pack) != pack_hash(copied):
                self._warn(f'site: the block pack "{pack_id}" of the plugin "{owner}" was replaced by a new version of itself (pages built with the old one need a publish)')
            self._packs[pack_id] = _Held(copied, owner, self._now(), result["warnings"])
            self.revision += 1
            self._changed()
            return {"ok": True, "errors": [], "warnings": result["warnings"]}
        except Exception as err:  # noqa: BLE001 - a hostile or broken object (a getter that raises, a cycle) is a refused pack, never an exception
            return fail([issue(f"the pack could not be read: {err}")])

    @staticmethod
    def _copy(pack: Json, routes: list) -> Json:
        """The pack as held: known properties only, deep copies, and JSON-safe (a value that is not JSON would break the bundle and its stamp)."""
        blocks = []
        for b in pack["blocks"]:
            kept = {k: b[k] for k in _KNOWN_BLOCK_KEYS if b.get(k) is not None}
            kept["fields"] = copy.deepcopy(b.get("fields"))
            blocks.append(kept)
        out: Json = {"id": pack["id"], "name": pack["name"], "blocks": blocks}
        if pack.get("css"):
            out["css"] = list(pack["css"])
        if pack.get("js"):
            out["js"] = list(pack["js"])
        out["files"] = [{"path": f["path"], "content": f["content"] if isinstance(f["content"], str) else bytes(f["content"])} for f in pack["files"]]
        if routes:
            out["publicRoutes"] = list(routes)
        json.dumps({k: v for k, v in out.items() if k != "files"})  # raises on a value the bundle could not carry
        return out

    def unregister(self, pack_id: str, plugin: Optional[str] = None) -> bool:
        """``site.blocks.unregister(id)``: True when the pack was there.  Sites that use its blocks show placeholders and publish with a warning.  A plugin the loader
        bound (``plugin``) removes only its own packs."""
        if plugin is not None:
            held = self._packs.get(pack_id)
            if held is None or held.owner != plugin:
                return False
        had = self._packs.pop(pack_id, None) is not None
        if had:
            self.revision += 1
            self._changed()
        return had

    def bound_to(self, owner: str) -> "BoundBlockPacks":
        """``site.blocks`` as one plugin sees it: bound to the plugin the loader is initialising (the owner is the loader's word, never the pack's id and never an
        argument the plugin passes).  What the plugin hands the service is the same service otherwise."""
        return BoundBlockPacks(self, owner)

    # -- reading

    def pack(self, pack_id: str) -> Optional[Json]:
        """The registered pack (as held: a copy of what the plugin gave), or None."""
        return None if self.is_disabled(pack_id) else (self._packs[pack_id].pack if pack_id in self._packs else None)

    def has(self, pack_id: str) -> bool:
        """Whether the pack is registered and not switched off (its script may run, its blocks are offered)."""
        return pack_id in self._packs and not self.is_disabled(pack_id)

    def registered(self, pack_id: str) -> bool:
        """Whether a plugin has registered the pack (switched off or not)."""
        return pack_id in self._packs

    def bundle_packs(self) -> list[Json]:
        """The packs as the bundle carries them, sorted by id (the ones that are on)."""
        return [h.pack for h in sorted(self._packs.values(), key=lambda h: h.pack["id"]) if not self.is_disabled(h.pack["id"])]

    def routes_of(self, pack_id: str) -> list[str]:
        """The public routes a pack's scripts may call (what the page policy puts in ``connect-src``); empty for a pack that is not registered or is off."""
        return list(self._packs[pack_id].pack.get("publicRoutes") or []) if self.has(pack_id) else []

    def list(self, page: int, size: int) -> Json:
        """``GET /block-packs``: the packs by id, paged."""
        every = sorted(self._packs.values(), key=lambda h: h.pack["id"])
        return {"items": [self._info(h) for h in every[(page - 1) * size:page * size]], "total": len(every)}

    def get(self, pack_id: str) -> Json:
        held = self._packs.get(pack_id)
        if held is None:
            raise SiteError("block pack not found", 404, None, "not_found")
        return self._info(held)

    def _info(self, h: _Held) -> Json:
        pack = h.pack
        return {
            "id": pack["id"], "name": pack["name"],
            "blocks": [{"type": b["type"], "name": b["name"], **({"description": b["description"]} if b.get("description") else {}), "needsStorage": bool(b.get("needsStorage"))}
                       for b in pack["blocks"]],
            "scripts": bool(pack.get("js")), "publicRoutes": list(pack.get("publicRoutes") or []), "plugin": h.owner, "disabled": self.is_disabled(pack["id"]),
            "registeredAt": h.registered_at, "warnings": h.warnings,
        }

    def file(self, pack_id: str, path: str) -> Json:
        """``GET /block-packs/{id}/files/{path}``: a stylesheet, script, picture or font of a pack (the templates are never sent).  ``{contentType, bytes, hash}``."""
        held = self._packs.get(pack_id)
        found = next((f for f in held.pack["files"] if f["path"] == path), None) if held is not None and is_served_theme_path(path) else None
        if found is None:
            raise SiteError("file not found", 404, None, "not_found")
        data = _bytes(found["content"])
        return {"contentType": theme_content_type(path), "bytes": data, "hash": hashlib.sha256(data).hexdigest()}

    def script_hashes(self, pack_id: str) -> set[str]:
        """The hashes (first 20 hex characters of SHA-256) of the scripts of a registered pack that is on: a page may link only these."""
        held = self._packs.get(pack_id) if self.has(pack_id) else None
        out: set[str] = set()
        for path in (held.pack.get("js") or []) if held else []:
            found = next((f for f in held.pack["files"] if f["path"] == path), None)
            if found is not None:
                out.add(script_hash(_text(found)))
        return out

    def script_text(self, pack_id: str, path: str) -> Optional[str]:
        """The text of a pack's script (for the known scripts)."""
        held = self._packs.get(pack_id)
        found = next((f for f in held.pack["files"] if f["path"] == path), None) if held else None
        return _text(found) if found is not None else None


class BoundBlockPacks:
    """``site.blocks`` as a loaded plugin sees it (Node: ``bindBlocks``): a closed, frozen facade.  ``register(pack)`` and ``unregister(id)`` act as the plugin the loader
    bound (an owner argument is ignored); ``has``, ``registered``, ``pack`` and ``get`` read.  There is nothing else on it (no ``originAllowed``, ``set_enabled``,
    files, listing) and it cannot be changed.  Every member is a closure, so none of them has the registry as its ``__self__``.  This is not a security boundary: plugins
    are trusted code running in the server's process; the binding stops mistakes (a plugin registering as another), it does not sandbox."""

    __slots__ = ("register", "unregister", "has", "registered", "pack", "get")

    def __init__(self, packs: SiteBlockPacks, owner: str) -> None:
        def register(pack: Any, plugin: Optional[str] = None) -> Json:  # noqa: ARG001 - the argument is ignored on purpose
            return packs.register(pack, owner)

        def unregister(pack_id: str, plugin: Optional[str] = None) -> bool:  # noqa: ARG001
            return packs.unregister(pack_id, owner)

        def has(pack_id: str) -> bool:
            return packs.has(pack_id)

        def registered(pack_id: str) -> bool:
            return packs.registered(pack_id)

        def pack(pack_id: str) -> Any:
            return copy.deepcopy(packs.pack(pack_id))  # a copy: the registry's own object is never handed to another plugin

        def get(pack_id: str) -> Any:
            return copy.deepcopy(packs.get(pack_id))

        for name, fn in (("register", register), ("unregister", unregister), ("has", has), ("registered", registered), ("pack", pack), ("get", get)):
            object.__setattr__(self, name, fn)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("the block registry a plugin gets cannot be changed")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("the block registry a plugin gets cannot be changed")
