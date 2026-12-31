"""Site texts: ``site.texts``, an object of named texts a field can be bound to with ``{ "bind": { "text": "<name>" } }``.

A port of ``src/site-texts.ts`` of ``@qodalis/site-engine`` (validation, binding and the pure part of the build:
``fit_bound_text`` and ``resolve_text_bindings``), proven by the engine's vectors (``site-texts/validation.json`` and
``bindings.json``). The server decides with these functions what it accepts, so they are as strict as the engine's.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Optional

MAX_SITE_TEXTS = 100
MAX_SITE_TEXT_LENGTH = 2000
SITE_TEXT_NAME = re.compile(r"[a-z][a-z0-9_]{0,39}", re.ASCII)  # whole-value match only: use fullmatch
_CONTROL = re.compile(r"[\u0000-\u0008\u000b-\u001f\u007f]")
_BINDABLE = ("string", "text", "markdown")
_DEFAULT_MAX_LENGTH = {"string": 300, "text": 2000, "markdown": 20000}


class _Unset:
    def __repr__(self) -> str:  # pragma: no cover
        return "UNSET"


UNSET: Any = _Unset()
"""The value of an absent ``texts`` (the engine's ``undefined``): valid. ``None`` (JSON ``null``) is not absent; it is
``invalid_type``, as in the engine."""


def has_lone_surrogate(text: str) -> bool:
    """A UTF-16 surrogate that is not half of a pair. A Python ``str`` holds a pair as one character, so any surrogate
    character left is a lone one."""
    return any("\ud800" <= c <= "\udfff" for c in text)


def utf16_length(text: str) -> int:
    """The length in UTF-16 code units, as JavaScript's ``.length``."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def utf16_slice(text: str, count: int) -> str:
    """The first ``count`` UTF-16 code units of ``text`` (``text.slice(0, count)``; it can end in half a pair)."""
    return text.encode("utf-16-le", "surrogatepass")[: count * 2].decode("utf-16-le", "surrogatepass")


_JS_SPACE = frozenset(
    "\t\n\x0b\x0c\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000\ufeff"
)


def js_trim(text: str) -> str:
    """``String.prototype.trim`` (its set of white space and line terminators, not Python's)."""
    start, end = 0, len(text)
    while start < end and text[start] in _JS_SPACE:
        start += 1
    while end > start and text[end - 1] in _JS_SPACE:
        end -= 1
    return text[start:end]


def js_keys(obj: dict) -> list:
    """The keys of an object in the order of ``Object.keys``: integer-like keys ascending first, then the others in
    insertion order."""
    index, other = [], []
    for key in obj:
        if isinstance(key, str) and re.fullmatch(r"0|[1-9][0-9]{0,9}", key, re.ASCII) and int(key) < 4294967295:
            index.append(key)
        else:
            other.append(key)
    index.sort(key=int)
    return index + other


def validate_site_texts(texts: Any = UNSET) -> list:
    """Checks ``site.texts``, an object of named texts (at most 100; name ``[a-z][a-z0-9_]{0,39}``, text up to 2,000
    characters, new lines allowed). Errors ``{path, code, message}``; codes ``invalid_type``, ``too_many_texts``,
    ``invalid_text_name``, ``invalid_text_value``. An absent value (``UNSET``, the default) is valid; ``None`` is not."""
    errors: list = []
    if texts is UNSET:
        return errors
    if not isinstance(texts, dict):
        return [{"path": "texts", "code": "invalid_type", "message": "texts must be an object of named texts."}]
    names = js_keys(texts)
    if len(names) > MAX_SITE_TEXTS:
        errors.append({"path": "texts", "code": "too_many_texts",
                       "message": "A site has at most %d texts." % MAX_SITE_TEXTS})
    for name in names[: MAX_SITE_TEXTS + 1]:
        if not isinstance(name, str) or not SITE_TEXT_NAME.fullmatch(name):
            shown = utf16_slice(name, 40) if isinstance(name, str) else str(name)[:40]
            errors.append({"path": "texts." + shown, "code": "invalid_text_name",
                           "message": "A text name is a-z, 0-9 and _, starting with a letter (1 to 40 characters)."})
            continue
        value = texts[name]
        if (
            not isinstance(value, str)
            or len(value) > MAX_SITE_TEXT_LENGTH
            or _CONTROL.search(value) is not None
            or has_lone_surrogate(value)
        ):
            errors.append({"path": "texts." + name, "code": "invalid_text_value",
                           "message": "A text is at most %d characters, without control characters." % MAX_SITE_TEXT_LENGTH})
    return errors


def usable_site_texts(texts: Any) -> dict:
    """The valid texts of a value (an invalid one is dropped), as the build uses them: ``{"texts": {...}, "problems":
    [...]}``."""
    out: dict = {}
    problems: list = []
    if not isinstance(texts, dict):
        return {"texts": out, "problems": problems}
    count = 0
    for name in js_keys(texts):
        errs = validate_site_texts({name: texts[name]})
        if errs or count >= MAX_SITE_TEXTS:
            code = errs[0]["code"] if errs else "too_many_texts"
            shown = utf16_slice(name, 40) if isinstance(name, str) else str(name)[:40]
            problems.append("site_text_invalid: the text %s is skipped (%s)" % (shown, code))
            continue
        out[name] = texts[name]
        count += 1
    return {"texts": out, "problems": problems}


def text_binding(value: Any) -> Optional[str]:
    """The name a field value binds to (``{"bind": {"text": "<name>"}}``, nothing else in either object), or None when
    the value is not a binding."""
    if not isinstance(value, dict) or len(value) != 1:
        return None
    bound = value.get("bind")
    if not isinstance(bound, dict):
        return None
    name = bound.get("text")
    if len(bound) == 1 and isinstance(name, str) and SITE_TEXT_NAME.fullmatch(name):
        return name
    return None


def _table_too_big(body: str) -> bool:
    from .documents import table_too_big  # documents imports this module: import it late

    return table_too_big(body)


def fit_bound_text(field: dict, text: str) -> dict:
    """A site's text as the field it is bound to would take it, by the limits the validator applies to the field's own
    text: a ``string`` is one line (line breaks become one space), at most ``maxLength`` characters (default 300 /
    2,000 / 20,000: longer text is cut there) and a ``table`` field takes no Markdown table of more than 100 rows or 12
    columns (the text is left out). Returns ``{"text": str, "note": str | None}``; ``note`` says what was done."""
    notes: list = []
    out = text
    kind = field.get("type")
    if kind == "string" and ("\r" in out or "\n" in out):
        out = js_trim(re.sub(r"[ \t]*[\r\n]+[ \t]*", " ", out))
        notes.append("line breaks became spaces (the field is one line)")
    maximum = field.get("maxLength")
    if maximum is None:
        maximum = _DEFAULT_MAX_LENGTH.get(kind) if isinstance(kind, str) else None
    if maximum is not None and len(out) > maximum:
        out = out[: max(int(maximum), 0)]
        notes.append("cut at %d characters" % maximum)
    if field.get("table") and _table_too_big(out):
        out = ""
        notes.append("left out (the table has too many rows or columns for the field)")
    return {"text": out, "note": ", ".join(notes) if notes else None}


def resolve_text_bindings(
    settings: dict,
    fields: list,
    texts: dict,
    used: set,
    missing: Callable[[str], Any],
    fitted: Optional[Callable[[str, dict, str], Any]] = None,
) -> dict:
    """A copy of the settings in which every bound text field (also in the rows of a list) holds the site's text: a name
    that is not a text of the site gives an empty text and a call of ``missing(name)``. ``used`` collects the names the
    settings used; ``fitted(name, field, note)`` is called when ``fit_bound_text`` changed the text. Returns the
    settings object itself when nothing is bound."""
    out: Optional[dict] = None

    def put(name: str, value: Any) -> None:
        nonlocal out
        if out is None:
            out = dict(settings)
        out[name] = value

    for field in fields:
        name_of_field = field["name"]
        if name_of_field not in settings:
            continue
        value = settings[name_of_field]
        kind = field.get("type")
        if kind in _BINDABLE:
            bound = text_binding(value)
            if bound is not None:
                used.add(bound)
                if bound in texts:
                    fit = fit_bound_text(field, texts[bound])
                    if fit["note"] is not None and fitted is not None:
                        fitted(bound, field, fit["note"])
                    put(name_of_field, fit["text"])
                else:
                    missing(bound)
                    put(name_of_field, "")
        elif kind == "list" and isinstance(value, list) and field.get("itemFields") is not None:
            changed = False
            rows = []
            for row in value:
                if not isinstance(row, dict):
                    rows.append(row)
                    continue
                resolved = resolve_text_bindings(row, field["itemFields"], texts, used, missing, fitted)
                changed = changed or resolved is not row
                rows.append(resolved)
            if changed:
                put(name_of_field, rows)
    return out if out is not None else settings

