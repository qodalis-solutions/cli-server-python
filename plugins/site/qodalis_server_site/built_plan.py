"""What a built page of the site may hold besides the scripts of its theme and packs: a port of the engine's ``built-plan.ts``.

``site_form_targets`` (the paths a ``<form>`` may post to) is ported completely.  ``site_built_plan`` also builds the exact ``<script>`` tags
of the site's own list per placement (the engine's ``siteScriptTags``): scripts of the kinds ``external`` and ``code``, the consent
file's tag and the forms file's tag.  NOT ported: the ``preset`` kind (the engine's script presets); a preset entry contributes no tag, so
a page that holds a preset's script is refused (stricter than the engine, never looser).  The addresses of the engine's two own files are
constants of the engine version (``engine_version.txt``), checked against the engine vectors by the tests.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Optional

# ``/assets/site.<20 hex of the SHA-256 of the file>.js`` of the engine's consent and forms files (``engineScripts`` of the engine).
CONSENT_SCRIPT_ADDRESS = "/assets/site.1662771859dd6caa56c3.js"
FORMS_SCRIPT_ADDRESS = "/assets/site.9c7fcdbdae2fc75604ad.js"

MAX_SITE_SCRIPTS = 20
MAX_SITE_SCRIPT_CODE = 64 * 1024
_CATEGORIES = ("analytics", "marketing", "preferences")

# JavaScript ``\s`` and the characters Python's ``\s`` adds, for classes that refuse them.
_ANY_WS_CLASS = "\t\n\x0b\x0c\r \xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff\x1c-\x1f\x85"
_JS_WS = "\t\n\x0b\x0c\r \xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"

_SAFE_PATH = re.compile("/(?![/\\\\])[^" + _ANY_WS_CLASS + "\x00-\x1f\x7f\\\\]*")
_ACTION_ID = re.compile(r"[A-Za-z0-9_-]{1,32}")
_ID = _ACTION_ID
_PAGE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_HTTPS_SRC = re.compile(
    r"https://[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+(:[0-9]{1,5})?"
    "([/?#][^" + _ANY_WS_CLASS + "\"'<>\\\\`\x00-\x1f\x7f]*)?"
)
_SHA = r"sha(?:256-[A-Za-z0-9+/]{43}=|384-[A-Za-z0-9+/]{64}|512-[A-Za-z0-9+/]{86}==)"
_INTEGRITY = re.compile("(?:" + _SHA + ")(?: " + _SHA + ")*")
_DATA_NAME = re.compile(r"data-(?!qs-)[a-z][a-z0-9-]{0,63}")
_CONTROL = re.compile("[\x00-\x1f\x7f]")

_CONSENT_TEXTS = {
    "en": ("This site uses scripts that set cookies or measure visits. Do you accept them?", "Accept", "Reject"),
    "de": ("Diese Website verwendet Skripte, die Cookies setzen oder Besuche messen. Akzeptieren Sie diese?", "Akzeptieren", "Ablehnen"),
    "es": ("Este sitio usa scripts que guardan cookies o miden las visitas. ¿Los aceptas?", "Aceptar", "Rechazar"),
    "fr": ("Ce site utilise des scripts qui déposent des cookies ou mesurent les visites. Les acceptez-vous ?", "Accepter", "Refuser"),
    "it": ("Questo sito usa script che salvano cookie o misurano le visite. Li accetti?", "Accetta", "Rifiuta"),
    "ja": ("このサイトは、Cookie を設定したり訪問数を計測したりするスクリプトを使用します。許可しますか？", "許可する", "拒否する"),
    "ko": ("이 사이트는 쿠키를 저장하거나 방문을 측정하는 스크립트를 사용합니다. 허용하시겠습니까?", "허용", "거부"),
    "pt": ("Este site usa scripts que guardam cookies ou medem as visitas. Aceita-os?", "Aceitar", "Recusar"),
    "ro": ("Acest site folosește scripturi care salvează cookie-uri sau măsoară vizitele. Le accepți?", "Accept", "Refuz"),
    "ru": ("Этот сайт использует скрипты, которые сохраняют cookie или измеряют посещения. Вы согласны?", "Принять", "Отклонить"),
    "zh": ("本网站使用会设置 Cookie 或统计访问的脚本。您是否接受？", "接受", "拒绝"),
}


def _utf16_key(s: str) -> bytes:
    return s.encode("utf-16-be", "surrogatepass")


def _lone_surrogate(s: str) -> bool:
    return any(0xD800 <= ord(c) <= 0xDFFF for c in s)


def _js_trim(s: str) -> str:
    return s.strip(_JS_WS)


def _esc(s: Any) -> str:
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;").replace("'", "&#39;")


def actions_route(site: Any) -> Optional[str]:
    """The public route of the actions of a site: ``actionsPath``, else ``/api/qd/site/public/sites/<id>/actions``; None when it is not a safe path."""
    if not isinstance(site, dict):
        return None
    p = site.get("actionsPath")
    if not isinstance(p, str):
        p = "/api/qd/site/public/sites/" + str(site.get("id")) + "/actions"
    return p if _SAFE_PATH.fullmatch(p) is not None and not p.endswith("/") else None


def site_form_targets(bundle: Any) -> list:
    """The paths a ``<form>`` of the site's pages may post to: the action of each form of the bundle and the route of each usable action."""
    out: set = set()
    if not isinstance(bundle, dict):
        return []
    forms = bundle.get("forms")
    for f in forms if isinstance(forms, list) else []:
        if isinstance(f, dict) and isinstance(f.get("action"), str) and _SAFE_PATH.fullmatch(f["action"]) is not None:
            out.add(f["action"])
    site = bundle.get("site")
    base = actions_route(site)
    if base is not None and site.get("flows") is not False and isinstance(site.get("actions"), list):
        for a in site["actions"]:
            if (
                isinstance(a, dict)
                and a.get("enabled") is True
                and isinstance(a.get("id"), str)
                and _ACTION_ID.fullmatch(a["id"]) is not None
                and isinstance(a.get("flowId"), str)
                and a["flowId"] != ""
            ):
                out.add(base + "/" + a["id"])
    return sorted(out, key=_utf16_key)


# ---------------------------------------------------------------- the site's own scripts


def _attribute_problem(name: str, value: Any) -> Optional[str]:
    if name in ("async", "defer"):
        return None if value is True or (isinstance(value, str) and value == "") else name + " takes no value"
    if not isinstance(value, str):
        return name + " must be text"
    if name == "type":
        return None if value == "module" else 'type may only be "module"'
    if name == "crossorigin":
        return None if value in ("", "anonymous") else "crossorigin is empty or anonymous"
    if name == "integrity":
        return None if _INTEGRITY.fullmatch(value) is not None else "integrity is not valid"
    if name in ("data-src", "data-type"):
        return name + " belongs to the engine"
    if _DATA_NAME.fullmatch(name) is not None:
        return None if len(value) <= 500 and _CONTROL.search(value) is None and not _lone_surrogate(value) else name + " is not valid text"
    return "the attribute is not allowed"


def _src_ok(src: Any) -> bool:
    return (
        isinstance(src, str)
        and len(src.encode("utf-16-le", "surrogatepass")) // 2 <= 2000
        and _HTTPS_SRC.fullmatch(src) is not None
        and not _lone_surrogate(src)
        and re.match(r"https://[^/?#]*@", src) is None
    )


def _script_problem(raw: Any) -> Optional[str]:
    """The first problem of one script entry as the engine's ``validateSiteScripts`` sees it (without the page ids), or None."""
    if not isinstance(raw, dict):
        return "invalid_script"
    if not isinstance(raw.get("id"), str) or _ID.fullmatch(raw["id"]) is None:
        return "invalid_script_id"
    name = raw.get("name")
    if not isinstance(name, str) or len(_js_trim(name)) < 1 or len(name) > 80 or _CONTROL.search(name) is not None or _lone_surrogate(name):
        return "invalid_script_name"
    if not isinstance(raw.get("enabled"), bool):
        return "invalid_type"
    if not isinstance(raw.get("placement"), str) or raw["placement"] not in ("head", "bodyEnd"):
        return "invalid_placement"
    consent = raw.get("consent")
    if not isinstance(consent, str) or (consent != "none" and consent not in _CATEGORIES):
        return "invalid_consent"
    p = raw.get("pages")
    if p != "all":
        lst = None
        if isinstance(p, dict):
            if isinstance(p.get("only"), list) and "except" not in p:
                lst = p["only"]
            elif isinstance(p.get("except"), list) and "only" not in p:
                lst = p["except"]
        if lst is None or len(lst) > 500 or not all(isinstance(x, str) and _PAGE_ID.fullmatch(x) is not None for x in lst):
            return "invalid_pages"
    kind = raw.get("kind")
    if kind == "preset":
        for f in ("src", "attributes", "code"):
            if f in raw:
                return "unexpected_field"
        if not isinstance(raw.get("preset"), str):
            return "unknown_preset"
        if "values" in raw and not isinstance(raw["values"], dict):
            return "invalid_type"
        return None
    if kind == "external":
        for f in ("preset", "values", "code"):
            if f in raw:
                return "unexpected_field"
        if not _src_ok(raw.get("src")):
            return "invalid_src"
        if "attributes" in raw:
            if not isinstance(raw["attributes"], dict):
                return "invalid_type"
            for k, v in raw["attributes"].items():
                if _attribute_problem(k, v) is not None:
                    return "invalid_script_attribute"
        return None
    if kind == "code":
        for f in ("preset", "values", "src", "attributes"):
            if f in raw:
                return "unexpected_field"
        code = raw.get("code")
        if not isinstance(code, str):
            return "invalid_code"
        if len(code.encode("utf-8", "surrogatepass")) > MAX_SITE_SCRIPT_CODE:
            return "code_too_large"
        if _js_trim(code) == "" or "\x00" in code or _lone_surrogate(code) or code.startswith("\ufeff"):
            return "invalid_code"
        return None
    return "invalid_kind"


def _usable_scripts(scripts: Any) -> list:
    if not isinstance(scripts, list):
        return []
    out: list = []
    for raw in scripts[:MAX_SITE_SCRIPTS]:
        if _script_problem(raw) is None and not any(s["id"] == raw["id"] for s in out):
            out.append(raw)
    return out


def _consent_texts(language: Any, own: Any) -> tuple:
    primary = ("en" if language is None else str(language)).split("-")[0].lower()
    d = _CONSENT_TEXTS.get(primary, _CONSENT_TEXTS["en"])
    own = own if isinstance(own, dict) else {}

    def pick(key: str, default: str) -> str:
        v = own.get(key)
        return v if isinstance(v, str) and v != "" else default

    return pick("text", d[0]), pick("accept", d[1]), pick("reject", d[2])


def _attr_text(attrs: Any, skip_type: bool) -> str:
    out = ""
    for k, v in (attrs if isinstance(attrs, dict) else {}).items():
        if skip_type and k == "type":
            out += ' data-type="' + _esc(v) + '"'
        elif v is True or v == "":
            out += " " + k
        else:
            out += " " + k + '="' + _esc(v) + '"'
    return out


def _applies(script: dict, page_id: str) -> bool:
    pages = script["pages"]
    if pages == "all":
        return True
    if "only" in pages:
        return page_id in pages["only"]
    return page_id not in pages["except"]


def site_script_tags(site: Any, page_id: str) -> dict:
    """The exact ``<script>`` tags the engine writes for the site's own list on one page, by placement (the engine's ``siteScriptTags``);
    ``bodyEnd`` starts with the forms file's tag.  Preset entries are not ported (they contribute no tag)."""
    site = site if isinstance(site, dict) else {}
    base_path = site.get("basePath") if isinstance(site.get("basePath"), str) else ""
    site_id = site.get("id") if isinstance(site.get("id"), str) else ""
    language = site.get("language") if site.get("language") is not None else "en"
    text, accept, reject = _consent_texts(language, site.get("consent"))
    entries: list = []
    for script in _usable_scripts(site.get("scripts")):
        if script["enabled"] is not True or script["kind"] == "preset":
            continue
        if script["kind"] == "external":
            address, attributes = script["src"], script.get("attributes", {})
        else:
            address = base_path + "/assets/site." + hashlib.sha256(script["code"].encode("utf-8")).hexdigest()[:20] + ".js"
            attributes = {}
        if script["consent"] != "none":
            tag = (
                '<script type="text/plain" data-qs-consent="' + script["consent"] + '" data-src="' + _esc(address) + '"'
                + _attr_text(attributes, True) + "></script>"
            )
        else:
            tag = '<script src="' + _esc(address) + '"' + _attr_text(attributes, False) + "></script>"
        entries.append((script, tag))

    def tags(placement: str) -> list:
        out = [t for s, t in entries if s["placement"] == placement and _applies(s, page_id)]
        if placement == "bodyEnd" and any(s["consent"] != "none" and _applies(s, page_id) for s, _ in entries):
            out.append(
                '<script src="' + _esc(base_path + CONSENT_SCRIPT_ADDRESS) + '" defer data-qs-site="' + _esc(site_id) + '" data-qs-text="' + _esc(text)
                + '" data-qs-accept="' + _esc(accept) + '" data-qs-reject="' + _esc(reject) + '"></script>'
            )
        return out

    forms_tag = '<script src="' + _esc(base_path + FORMS_SCRIPT_ADDRESS) + '" defer></script>'
    return {"head": tags("head"), "bodyEnd": [forms_tag] + tags("bodyEnd")}


def site_built_plan(bundle: Any, page_id: str) -> dict:
    """The plan ``script_forms.check_built_scripts`` takes for the page ``page_id`` of this bundle: ``{"head", "bodyEnd", "forms"}``."""
    site = bundle.get("site") if isinstance(bundle, dict) else None
    tags = site_script_tags(site, page_id)
    return {"head": tags["head"], "bodyEnd": tags["bodyEnd"], "forms": site_form_targets(bundle)}
