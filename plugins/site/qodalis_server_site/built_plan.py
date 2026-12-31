"""What a built page of the site may hold besides the scripts of its theme and packs: a port of the engine's ``built-plan.ts``.

``site_form_targets`` (the paths a ``<form>`` may post to) is ported completely.  ``site_built_plan`` also builds the exact ``<script>`` tags
of the site's own list per placement (the engine's ``siteScriptTags``): scripts of the kinds ``preset`` (its external part and its one file),
``external`` and ``code``, the consent file's tag and the forms file's tag.  The addresses of the engine's two own files are read from the
catalogue (``engineScripts`` of ``catalog.json``), the validation of the scripts is ``site_scripts``.
"""

from __future__ import annotations

import re
from typing import Any, Optional

from .site_scripts import consent_script_address, forms_script_address, render_preset, script_file_address, usable_site_scripts

# ``/assets/site.<20 hex of the SHA-256 of the file>.js`` of the engine's consent and forms files, from the catalogue (``engineScripts``).
CONSENT_SCRIPT_ADDRESS = consent_script_address()
FORMS_SCRIPT_ADDRESS = forms_script_address()

# JavaScript ``\s`` and the characters Python's ``\s`` adds, for classes that refuse them.
_ANY_WS_CLASS = "\t\n\x0b\x0c\r \xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff\x1c-\x1f\x85"

_SAFE_PATH = re.compile("/(?![/\\\\])[^" + _ANY_WS_CLASS + "\x00-\x1f\x7f\\\\]*")
_ACTION_ID = re.compile(r"[A-Za-z0-9_-]{1,32}")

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


def _consent_texts(language: Any, own: Any) -> tuple:
    primary = ("" if language is None else str(language)).split("-")[0].lower()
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
    if isinstance(pages, str):
        return True
    if "only" in pages:
        return page_id in pages["only"]
    return page_id not in pages["except"]


def site_script_tags(site: Any, page_id: str) -> dict:
    """The exact ``<script>`` tags the engine writes for the site's own list on one page, by placement (the engine's ``siteScriptTags``); ``bodyEnd`` starts
    with the forms file's tag.  One tag per part of an entry: a preset writes its external part and the file of its inline part, in that order."""
    site = site if isinstance(site, dict) else {}
    base_path = site.get("basePath") if isinstance(site.get("basePath"), str) else ""
    site_id = site.get("id") if isinstance(site.get("id"), str) else ""
    language = site.get("language") if site.get("language") is not None else "en"
    text, accept, reject = _consent_texts(language, site.get("consent"))
    entries: list = []
    usable, _ = usable_site_scripts(site.get("scripts"))
    for script in usable:
        if script["enabled"] is not True:
            continue
        parts: list = []
        if script["kind"] == "external":
            parts.append((script["src"], script.get("attributes") or {}))
        elif script["kind"] == "preset":
            for p in render_preset(script["preset"], script.get("values") or {}):
                if p["kind"] == "external":
                    parts.append((p["src"], p["attributes"]))
        if script["kind"] == "code":
            body = script["code"]
        elif script["kind"] == "preset":
            body = next((p["code"] for p in render_preset(script["preset"], script.get("values") or {}) if p["kind"] == "code"), None)
        else:
            body = None
        if body is not None:
            parts.append((base_path + script_file_address(body), {}))
        for address, attributes in parts:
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
