"""Site scripts: ``site.scripts``, the owner's own scripts (analytics presets, external scripts, own code) and the consent banner texts.

A port of ``src/site-scripts.ts`` and ``src/site-script-presets.ts`` of ``@qodalis/site-engine`` (validation, the presets, the files and the
hosts of the scripts) and of ``site-scripts.ts`` of the Node plugin (the hosts, the audit summary, the identity of a script), proven by the
engine's vectors (``site-scripts/validation.json``, ``presets.json`` and ``build.json``).  The server decides with these functions what it
accepts, so they are as strict as the engine's.  The catalogue of presets and the bodies of the engine's two files (consent banner, forms)
are read from ``catalog.json`` (``siteScriptPresets``, ``engineScripts``): no copy of them is kept in code.
"""

from __future__ import annotations

import hashlib
import json
import re
from functools import lru_cache
from typing import Any, Iterable, Optional
from urllib.parse import urlsplit

from .bundle import canonical_json
from .documents import load_catalog
from .site_texts import UNSET, has_lone_surrogate, js_keys, js_trim, utf16_length, utf16_slice

MAX_SITE_SCRIPTS = 20
MAX_SITE_SCRIPT_CODE = 64 * 1024
SITE_SCRIPT_CATEGORIES = ("analytics", "marketing", "preferences")

# JavaScript ``\s`` and the characters Python's ``\s`` adds, for classes that refuse them.
_ANY_WS_CLASS = "\t\n\x0b\x0c\r \xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff\x1c-\x1f\x85"

_ID = re.compile(r"[A-Za-z0-9_-]{1,32}", re.ASCII)
_PAGE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}", re.ASCII)
#: An absolute https address: a host with a dot, an optional port (1 to 65535 in plain digits), no credentials, no white space, quote or angle bracket.
HTTPS_SRC = re.compile(
    r"https://[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+(:(?:[1-9][0-9]{0,3}|[1-5][0-9]{4}|6[0-4][0-9]{3}|65[0-4][0-9]{2}|655[0-2][0-9]|6553[0-5]))?"
    "([/?#][^" + _ANY_WS_CLASS + "\"'<>\\\\`\x00-\x1f\x7f]*)?",
    re.ASCII,
)
_SHA = r"sha(?:256-[A-Za-z0-9+/]{43}=|384-[A-Za-z0-9+/]{64}|512-[A-Za-z0-9+/]{86}==)"
_INTEGRITY = re.compile("(?:" + _SHA + ")(?: " + _SHA + ")*", re.ASCII)
_DATA_NAME = re.compile(r"data-(?!qs-)[a-z][a-z0-9-]{0,63}", re.ASCII)
_CONTROL = re.compile("[\x00-\x1f\x7f]")
_AUTHORITY_AT = re.compile(r"https://[^/?#]*@")
_TEMPLATE_NAME = re.compile(r"\{\{([A-Za-z]+)\}\}")


# ---------------------------------------------------------------- the catalogue (engine files and presets)


def site_script_presets() -> list[dict]:
    """The catalogue of presets (analytics and the like) with their templates: ``siteScriptPresets`` of the engine's catalogue."""
    return load_catalog()["siteScriptPresets"]


def engine_scripts() -> dict[str, dict]:
    """The two files the engine itself may write (``consent``, ``forms``): ``{address, sha256, body}`` each, from the catalogue."""
    return load_catalog()["engineScripts"]


def consent_script_address() -> str:
    return engine_scripts()["consent"]["address"]


def forms_script_address() -> str:
    return engine_scripts()["forms"]["address"]


def engine_script_addresses() -> set[str]:
    return {e["address"] for e in engine_scripts().values()}


@lru_cache(maxsize=1)
def _checked_engine_scripts() -> bool:
    """The address of each engine file is the first 20 hex characters of the SHA-256 of its body (the catalogue is not hand edited)."""
    for e in engine_scripts().values():
        digest = hashlib.sha256(e["body"].encode("utf-8")).hexdigest()
        if digest != e["sha256"] or e["address"] != f"/assets/site.{digest[:20]}.js":
            raise ValueError("the engine scripts of catalog.json do not match their addresses")
    return True


def _preset(preset_id: Any) -> Optional[dict]:
    if not isinstance(preset_id, str):
        return None
    return next((p for p in site_script_presets() if p["id"] == preset_id), None)


def fill_preset_template(template: str, values: dict) -> str:
    """The rule that turns a template into text, the same in every language: every ``{{name}}`` is replaced, in one left-to-right pass, by the value
    of ``name`` (a value that passed its pattern, or its default); the replaced text is not read again."""
    return _TEMPLATE_NAME.sub(lambda m: values.get(m.group(1)) if isinstance(values.get(m.group(1)), str) else "", template)


def _pattern(field: dict) -> "re.Pattern[str]":
    """A pattern of the catalogue as JavaScript reads it (``^...$``: the whole value, and ``$`` never before a final line break)."""
    pattern = field["pattern"]
    body = pattern[1:] if pattern.startswith("^") else pattern
    body = body[:-1] if body.endswith("$") and not body.endswith("\\$") else body
    return _compiled_pattern(body)


@lru_cache(maxsize=256)
def _compiled_pattern(body: str) -> "re.Pattern[str]":
    return re.compile(body, re.ASCII)


def preset_value_ok(field: dict, value: str) -> bool:
    """Whether ``value`` is a good value of the preset's field (the whole value matches its pattern)."""
    return _pattern(field).fullmatch(value) is not None


def preset_values(preset: dict, given: Any) -> dict[str, str]:
    """The values with the defaults filled in.  Assumes they are valid (see :func:`validate_site_scripts`)."""
    out: dict[str, str] = {}
    for f in preset["values"]:
        v = given.get(f["name"]) if isinstance(given, dict) else None
        if isinstance(v, str) and v != "":
            out[f["name"]] = v
        elif f.get("default") is not None:
            out[f["name"]] = f["default"]
    return out


def render_preset(preset_id: str, given: Any) -> list[dict]:
    """What the preset writes: the external part, then the inline part (the body of the entry's one file)."""
    p = _preset(preset_id)
    if p is None:
        return []
    values = preset_values(p, given)
    out: list[dict] = []
    external = p.get("external")
    if external:
        attributes = {k: (True if v is True else fill_preset_template(v, values)) for k, v in external["attributes"].items()}
        out.append({"kind": "external", "src": fill_preset_template(external["src"], values), "attributes": attributes})
    if p.get("inline"):
        out.append({"kind": "code", "code": fill_preset_template(p["inline"], values)})
    return out


def https_host(address: Any) -> Optional[str]:
    """``new URL(address).host`` of an ``https`` address (the port unless it is the default 443); None for anything else or an address that does not parse."""
    if not isinstance(address, str):
        return None
    try:
        parts = urlsplit(address)
        if parts.scheme != "https" or not parts.hostname:
            return None
        port = parts.port
    except ValueError:
        return None
    return parts.hostname if port in (None, 443) else f"{parts.hostname}:{port}"


def preset_hosts(preset_id: str, values: Any) -> list[str]:
    """The hosts a preset with these values talks to."""
    p = _preset(preset_id)
    if p is None:
        return []
    hosts = list(p["hosts"])
    if p.get("hostFrom"):
        host = https_host(preset_values(p, values).get(p["hostFrom"]))
        if host:
            hosts.append(host)
    return hosts


# ---------------------------------------------------------------- validation


def is_site_script_src(src: Any) -> bool:
    """Whether ``src`` is an address a site script may load from."""
    return isinstance(src, str) and utf16_length(src) <= 2000 and HTTPS_SRC.fullmatch(src) is not None and not has_lone_surrogate(src)


def site_script_attribute_problem(name: str, value: Any) -> Optional[str]:
    """The problem with the attributes of an external script, or None: ``async`` and ``defer`` (no value), ``type`` = ``module``, ``crossorigin``
    (``anonymous`` or none), ``integrity`` (sha256/384/512 hashes) and ``data-*`` (not ``data-qs-*``, ``data-src``, ``data-type``; text up to 500 characters)."""
    if name in ("async", "defer"):
        return None if value is True or (isinstance(value, str) and value == "") else f"{name} takes no value"
    if not isinstance(value, str):
        return f"{name} must be text"
    if name == "type":
        return None if value == "module" else 'type may only be "module"'
    if name == "crossorigin":
        return None if value in ("", "anonymous") else 'crossorigin is empty or "anonymous" (a built page may not ask for credentials)'
    if name == "integrity":
        return None if _INTEGRITY.fullmatch(value) else "integrity is one or more sha256-, sha384- or sha512- hashes, base64, separated by a space"
    if name in ("data-src", "data-type"):
        return f"{name} belongs to the engine (it writes it on a script that waits for consent)"
    if _DATA_NAME.fullmatch(name):
        ok = len(value) <= 500 and _CONTROL.search(value) is None and not has_lone_surrogate(value)
        return None if ok else f"{name} is text of at most 500 characters without control characters or lone surrogates"
    return f"the attribute {utf16_slice(name, 30)} is not allowed (async, defer, type, crossorigin, integrity and data-* are)"


def _page_list(p: Any) -> Optional[list]:
    if not isinstance(p, dict):
        return None
    if isinstance(p.get("only"), list) and "except" not in p:
        return p["only"]
    if isinstance(p.get("except"), list) and "only" not in p:
        return p["except"]
    return None


def validate_site_scripts(scripts: Any = UNSET, page_ids: Optional[Iterable[str]] = None) -> list[dict]:
    """Checks the ``scripts`` of a site.  ``page_ids``: the ids of the site's pages (the page filter may only name those; without them the ids are only checked
    for their form).  Errors ``{path, code, message}`` with ``path`` like ``scripts[2].values.measurementId``.  An absent value (``UNSET``) is valid; ``None`` is not."""
    errors: list[dict] = []

    def add(path: str, code: str, message: str) -> None:
        errors.append({"path": path, "code": code, "message": message})

    if scripts is UNSET:
        return errors
    if not isinstance(scripts, list):
        add("scripts", "invalid_type", "scripts must be a list.")
        return errors
    if len(scripts) > MAX_SITE_SCRIPTS:
        add("scripts", "too_many_scripts", f"A site has at most {MAX_SITE_SCRIPTS} scripts.")
    known_pages = set(page_ids) if page_ids is not None else None
    seen: set[str] = set()
    for i, raw in enumerate(scripts[: MAX_SITE_SCRIPTS + 1]):
        at = f"scripts[{i}]"
        if not isinstance(raw, dict):
            add(at, "invalid_script", "A script must be an object.")
            continue
        sid = raw.get("id")
        if not isinstance(sid, str) or _ID.fullmatch(sid) is None:
            add(f"{at}.id", "invalid_script_id", "The id has 1 to 32 characters of A-Z, a-z, 0-9, _ and -.")
        elif sid in seen:
            add(f"{at}.id", "duplicate_script_id", f"The id {sid} is used twice.")
        else:
            seen.add(sid)
        name = raw.get("name")
        if not isinstance(name, str) or len(js_trim(name)) < 1 or len(name) > 80 or _CONTROL.search(name) is not None or has_lone_surrogate(name):
            add(f"{at}.name", "invalid_script_name", "The name has 1 to 80 characters.")
        if not isinstance(raw.get("enabled"), bool):
            add(f"{at}.enabled", "invalid_type", "enabled must be true or false.")
        placement = raw.get("placement")
        if not isinstance(placement, str) or placement not in ("head", "bodyEnd"):
            add(f"{at}.placement", "invalid_placement", 'placement is "head" or "bodyEnd".')
        consent = raw.get("consent")
        if not isinstance(consent, str) or (consent != "none" and consent not in SITE_SCRIPT_CATEGORIES):
            add(f"{at}.consent", "invalid_consent", 'consent is "none", "analytics", "marketing" or "preferences".')
        p = raw.get("pages")
        if not (isinstance(p, str) and p == "all"):
            listed = _page_list(p)
            if listed is None or len(listed) > 500 or not all(isinstance(x, str) and _PAGE_ID.fullmatch(x) is not None for x in listed):
                add(f"{at}.pages", "invalid_pages", 'pages is "all", { "only": [page ids] } or { "except": [page ids] }.')
            elif known_pages is not None:
                for pid in listed:
                    if pid not in known_pages:
                        add(f"{at}.pages", "unknown_page", f"The page {pid} does not exist.")

        def unexpected(kind: str, fields: list[str]) -> None:
            for f in fields:
                if f in raw:
                    add(f"{at}.{f}", "unexpected_field", f"{f} does not belong to a script of kind {kind}.")

        kind = raw.get("kind")
        if isinstance(kind, str) and kind == "preset":
            unexpected("preset", ["src", "attributes", "code"])
            preset = _preset(raw.get("preset"))
            if preset is None:
                add(f"{at}.preset", "unknown_preset", "The preset does not exist: see siteScriptPresets.")
                continue
            values = raw["values"] if "values" in raw else {}
            if not isinstance(values, dict):
                add(f"{at}.values", "invalid_type", "values must be an object.")
                continue
            fields = {f["name"] for f in preset["values"]}
            for k in js_keys(values):
                if k not in fields:
                    add(f"{at}.values.{utf16_slice(k, 30)}", "unknown_preset_value", f"The preset {preset['id']} has no value {utf16_slice(k, 30)}.")
            for f in preset["values"]:
                has_value = f["name"] in values
                val = values[f["name"]] if has_value else None
                if not has_value or (isinstance(val, str) and val == ""):
                    if f["required"]:
                        add(f"{at}.values.{f['name']}", "missing_preset_value", f"{f['label']} is required.")
                elif not isinstance(val, str) or not preset_value_ok(f, val):
                    add(f"{at}.values.{f['name']}", "invalid_preset_value", f"{f['label']} is not valid (for example {f['example']}).")
        elif isinstance(kind, str) and kind == "external":
            unexpected("external", ["preset", "values", "code"])
            src = raw.get("src")
            if not is_site_script_src(src):
                add(f"{at}.src", "invalid_src", "src is an absolute https address of at most 2000 characters, without credentials.")
            elif _AUTHORITY_AT.match(src) is not None:
                add(f"{at}.src", "invalid_src", "src has no user name or password.")
            if "attributes" in raw:
                attributes = raw["attributes"]
                if not isinstance(attributes, dict):
                    add(f"{at}.attributes", "invalid_type", "attributes must be an object.")
                else:
                    for k in js_keys(attributes):
                        problem = site_script_attribute_problem(k, attributes[k])
                        if problem:
                            add(f"{at}.attributes.{utf16_slice(k, 30)}", "invalid_integrity" if k == "integrity" else "invalid_script_attribute", f"{problem}.")
        elif isinstance(kind, str) and kind == "code":
            unexpected("code", ["preset", "values", "src", "attributes"])
            code = raw.get("code")
            if not isinstance(code, str):
                add(f"{at}.code", "invalid_code", "code is JavaScript text.")
            elif len(code.encode("utf-8", "surrogatepass")) > MAX_SITE_SCRIPT_CODE:
                add(f"{at}.code", "code_too_large", f"The code is at most {MAX_SITE_SCRIPT_CODE // 1024} KB.")
            elif js_trim(code) == "" or "\x00" in code or has_lone_surrogate(code) or code.startswith("\ufeff"):
                add(f"{at}.code", "invalid_code", "The code is not empty, has no NUL character, no lone surrogate (a half of a pair has no UTF-8 form) and does not start with a byte order mark.")
        else:
            add(f"{at}.kind", "invalid_kind", 'kind is "preset", "external" or "code".')
    return errors


def usable_site_scripts(scripts: Any) -> tuple[list[dict], list[str]]:
    """The valid scripts of a list (an entry with an error is dropped), at most 20, as the build uses them, and why the others were skipped."""
    if not isinstance(scripts, list):
        return [], []
    problems: list[str] = []
    out: list[dict] = []
    for i, raw in enumerate(scripts[:MAX_SITE_SCRIPTS]):
        errs = [e for e in validate_site_scripts([raw]) if e["code"] != "unknown_page"]
        # a duplicate id is the one error that depends on the others
        if not errs and not any(s["id"] == raw["id"] for s in out):
            out.append(raw)
        else:
            problems.append(f"site_script_invalid: scripts[{i}] is skipped ({errs[0]['code'] if errs else 'duplicate_script_id'})")
    if len(scripts) > MAX_SITE_SCRIPTS:
        problems.append(f"site_script_invalid: only the first {MAX_SITE_SCRIPTS} scripts are used")
    return out, problems


# ---------------------------------------------------------------- files, hosts, identity


def script_file_address(body: str) -> str:
    """``/assets/site.<first 20 hex characters of the SHA-256 of the body, UTF-8>.js``, without the site's prefix."""
    return f"/assets/site.{hashlib.sha256(body.encode('utf-8', 'surrogatepass')).hexdigest()[:20]}.js"


def entry_body(script: dict) -> Optional[str]:
    """The inline part of the preset or code of an entry (what its one file holds); None when the entry has no file."""
    if script["kind"] == "code":
        return script["code"]
    if script["kind"] == "preset":
        for part in render_preset(script["preset"], script.get("values") or {}):
            if part["kind"] == "code":
                return part["code"]
    return None


def site_script_files(site: Any) -> list[dict]:
    """Every file the site's scripts need, one per enabled valid entry that has inline code (kind ``code``: the body is exactly the ``code``; kind ``preset``:
    the preset's template filled by :func:`fill_preset_template`), plus the engine's consent file when some enabled entry has a category.  ``{address, body, entryId}``
    each (``entryId`` is ``qs-consent`` for the consent file)."""
    files: list[dict] = []
    consent = False
    usable, _ = usable_site_scripts((site or {}).get("scripts") if isinstance(site, dict) else None)
    for script in usable:
        if script["enabled"] is not True:
            continue
        body = entry_body(script)
        if body is not None:
            files.append({"address": script_file_address(body), "body": body, "entryId": script["id"]})
        consent = consent or script["consent"] != "none"
    if consent:
        e = engine_scripts()["consent"]
        files.append({"address": e["address"], "body": e["body"], "entryId": "qs-consent"})
    return files


def site_script_bodies(scripts: Any) -> dict[str, str]:
    """The files a site's scripts may be built into, by address (without the site's prefix) with their exact body: the owner's own and the two files of the
    engine (consent, forms)."""
    _checked_engine_scripts()
    out = {f["address"]: f["body"] for f in site_script_files({"scripts": scripts or []})}
    for e in engine_scripts().values():
        out[e["address"]] = e["body"]
    return out


def script_hosts_of(scripts: Any) -> set[str]:
    """The outside hosts the owner's scripts talk to: the host of an ``external`` address, what a preset always uses and the host of the address a preset is
    given (a self-hosted Matomo; the preset's default when none is given).  Only enabled scripts count."""
    out: set[str] = set()
    for s in scripts if isinstance(scripts, list) else []:
        if not isinstance(s, dict) or s.get("enabled") is not True:
            continue
        if s.get("kind") == "external":
            host = https_host(s.get("src"))
            if host:
                out.add(host)
        elif s.get("kind") == "preset":
            preset = _preset(s.get("preset"))
            if preset is not None:
                out.update(preset_hosts(preset["id"], s.get("values") if isinstance(s.get("values"), dict) else {}))
    return out


def _utf8(text: str) -> bytes:
    """The UTF-8 of a text as JavaScript writes it (a lone surrogate is U+FFFD)."""
    return re.sub("[\ud800-\udfff]", "\ufffd", text).encode("utf-8")


def script_summary(s: dict) -> dict:
    """What an audit entry says about a script: its name, kind, state and a hash of what it runs, never the code."""
    if s.get("kind") == "code":
        what = s.get("code") or ""
    elif s.get("kind") == "external":
        what = s.get("src") or ""
    else:
        what = json.dumps({"preset": s.get("preset"), "values": s.get("values") or {}}, separators=(",", ":"), ensure_ascii=False)
    return {"id": s.get("id"), "name": s.get("name"), "kind": s.get("kind"), "enabled": s.get("enabled"), "placement": s.get("placement"),
            "consent": s.get("consent"), "hash": hashlib.sha256(_utf8(str(what))).hexdigest()[:16]}


def script_identity(s: dict) -> str:
    """The identity of a script: a hash of everything that makes it run differently (kind, address, integrity, crossorigin and other attributes, code, preset and
    values, placement, pages, consent); not its label, id or whether it is on.  A version records the identities of its scripts; activating it checks them against
    the site's now."""
    keys = ("kind", "preset", "values", "src", "attributes", "code", "placement", "pages", "consent")
    picked = {k: s[k] for k in keys if k in s}
    return hashlib.sha256(_utf8(canonical_json(picked))).hexdigest()[:20]


def enabled_script_ids(scripts: Any) -> list[str]:
    """The identities of the scripts that are on, sorted."""
    return sorted(script_identity(s) for s in (scripts or []) if isinstance(s, dict) and s.get("enabled") is True)
