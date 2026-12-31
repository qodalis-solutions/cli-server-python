"""The theme validator of the site engine (``validateTheme``, src/theme.ts) and the palette ids a document uses.

Limits count code points (a Python ``str`` is a sequence of code points, a lone surrogate counts one), the classes are
ASCII only (``re.ASCII`` plus ``fullmatch``, never ``$``), numbers are doubles (a ``bool`` is not a number)."""

from __future__ import annotations

import math
import re
from typing import Any, Iterable, Optional

FONT_KEYS = ["system-sans", "system-serif", "system-mono", "humanist", "geometric", "classic"]
SCALES = ["compact", "regular", "spacious"]
SCHEMES = ["auto", "light", "dark"]
BUTTONS = ["solid", "outline", "pill"]
SHADOWS = ["none", "sm", "md", "lg"]
DENSITIES = ["compact", "normal", "airy"]
HEADING_WEIGHTS = [400, 500, 600, 700, 800]
FONT_WEIGHTS = [100, 200, 300, 400, 500, 600, 700, 800, 900]
PALETTE_KEYS = ["background", "surface", "text", "muted", "primary", "primaryText", "border"]
MAX_PALETTE = 12
MAX_CUSTOM_FONTS = 4

_THEME_ID = re.compile(r"[a-z0-9-]{1,32}", re.ASCII)
_FAMILY = re.compile(r"[A-Za-z0-9 ._-]{1,40}", re.ASCII)
_CUSTOM_FONT = re.compile(r"custom:([a-z0-9-]{1,32})", re.ASCII)
_COLOR = re.compile(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})", re.ASCII)


def _err(errors: list, path: str, code: str, message: str) -> None:
    errors.append({"path": path, "code": code, "message": message})


def _is_number(v: Any) -> bool:
    if isinstance(v, bool):
        return False
    if isinstance(v, int):
        return True
    return isinstance(v, float) and math.isfinite(v)


def _absent(v: Any) -> bool:
    return v is None or v == ""


def _is_color(v: Any) -> bool:
    return isinstance(v, str) and _COLOR.fullmatch(v) is not None


def _num(n: float) -> str:
    return f"{n:g}"


def _validate_palette(errors: list, value: Any, path: str) -> None:
    if value is None:
        _err(errors, path, "required", "The palette is required.")
        return
    if not isinstance(value, dict):
        _err(errors, path, "invalid_type", "The palette must be an object.")
        return
    for k in PALETTE_KEYS:
        v = value.get(k)
        if _absent(v):
            _err(errors, f"{path}.{k}", "required", f"{k} is required.")
        elif not _is_color(v):
            _err(errors, f"{path}.{k}", "invalid_type", f"{k} must be a color like #rgb or #rrggbb.")


def _enum_field(errors: list, o: dict, name: str, values: list) -> None:
    v = o.get(name)
    if _absent(v):
        _err(errors, name, "required", f"{name} is required.")
    elif not isinstance(v, str):
        _err(errors, name, "invalid_type", f"{name} must be text.")
    elif v not in values:
        _err(errors, name, "invalid_option", f"{name} is not one of the options.")


def _number_field(errors: list, o: dict, name: str, lo: float, hi: float) -> None:
    v = o.get(name)
    if _absent(v):
        _err(errors, name, "required", f"{name} is required.")
    elif not _is_number(v):
        _err(errors, name, "invalid_type", f"{name} must be a number.")
    elif v < lo or v > hi:
        _err(errors, name, "out_of_range", f"{name} must be between {lo} and {hi}.")


def _optional_enum(errors: list, o: dict, name: str, values: list) -> None:
    v = o.get(name)
    if _absent(v):
        return
    if not isinstance(v, str):
        _err(errors, name, "invalid_type", f"{name} must be text.")
    elif v not in values:
        _err(errors, name, "invalid_option", f"{name} is not one of the options.")


def _optional_number_option(errors: list, o: dict, name: str, values: list, path: Optional[str] = None) -> None:
    v = o.get(name)
    if _absent(v):
        return
    path = name if path is None else path
    if not _is_number(v):
        _err(errors, path, "invalid_type", f"{name} must be a number.")
    elif v not in values:
        _err(errors, path, "invalid_option", f"{name} is not one of the options.")


def _custom_font_ids(fonts: Any) -> set:
    """The ids of ``fonts.custom`` that are well formed (for ``custom:<id>`` references)."""
    out: set = set()
    lst = fonts.get("custom") if isinstance(fonts, dict) else None
    for f in lst if isinstance(lst, list) else []:
        if isinstance(f, dict) and isinstance(f.get("id"), str) and _THEME_ID.fullmatch(f["id"]):
            out.add(f["id"])
    return out


def _font_field(errors: list, o: dict, name: str, custom: set) -> None:
    v = o.get(name)
    if _absent(v):
        _err(errors, name, "required", f"{name} is required.")
    elif not isinstance(v, str):
        _err(errors, name, "invalid_type", f"{name} must be text.")
    else:
        m = _CUSTOM_FONT.fullmatch(v)
        if v not in FONT_KEYS and not (m and m.group(1) in custom):
            _err(errors, name, "invalid_option", f"{name} is not one of the options.")


def _color_field(errors: list, o: dict, name: str, path: str) -> None:
    v = o.get(name)
    if _absent(v):
        _err(errors, path, "required", f"{name} is required.")
    elif not _is_color(v):
        _err(errors, path, "invalid_type", f"{name} must be a color like #rgb or #rrggbb.")


def _id_field(errors: list, o: dict, path: str, seen: set) -> None:
    v = o.get("id")
    if _absent(v):
        _err(errors, f"{path}.id", "required", "id is required.")
    elif not isinstance(v, str):
        _err(errors, f"{path}.id", "invalid_type", "id must be text.")
    elif not _THEME_ID.fullmatch(v):
        _err(errors, f"{path}.id", "invalid_id", "An id has 1 to 32 characters of a-z, 0-9 and -.")
    elif v in seen:
        _err(errors, f"{path}.id", "duplicate_id", f'The id "{v}" is used twice.')
    else:
        seen.add(v)


def _validate_palette_list(errors: list, value: Any) -> None:
    if _absent(value):
        return
    if not isinstance(value, list):
        _err(errors, "palette", "invalid_type", "The palette colours must be a list.")
        return
    if len(value) > MAX_PALETTE:
        _err(errors, "palette", "too_many_items", f"A theme has at most {MAX_PALETTE} palette colours.")
        return
    seen: set = set()
    for i, c in enumerate(value):
        p = f"palette[{i}]"
        if not isinstance(c, dict):
            _err(errors, p, "invalid_type", "A palette colour must be an object.")
            continue
        _id_field(errors, c, p, seen)
        name = c.get("name")
        if _absent(name):
            _err(errors, f"{p}.name", "required", "name is required.")
        elif not isinstance(name, str):
            _err(errors, f"{p}.name", "invalid_type", "name must be text.")
        elif len(name) > 40:
            _err(errors, f"{p}.name", "too_long", "name has at most 40 characters.")
        _color_field(errors, c, "light", f"{p}.light")
        _color_field(errors, c, "dark", f"{p}.dark")


def _validate_fonts(errors: list, value: Any, media: Optional[set]) -> None:
    if _absent(value):
        return
    if not isinstance(value, dict):
        _err(errors, "fonts", "invalid_type", "fonts must be an object.")
        return
    lst = value.get("custom")
    if _absent(lst):
        return
    if not isinstance(lst, list):
        _err(errors, "fonts.custom", "invalid_type", "The custom fonts must be a list.")
        return
    if len(lst) > MAX_CUSTOM_FONTS:
        _err(errors, "fonts.custom", "too_many_items", f"A theme has at most {MAX_CUSTOM_FONTS} custom fonts.")
        return
    seen: set = set()
    for i, f in enumerate(lst):
        p = f"fonts.custom[{i}]"
        if not isinstance(f, dict):
            _err(errors, p, "invalid_type", "A custom font must be an object.")
            continue
        _id_field(errors, f, p, seen)
        family = f.get("family")
        if _absent(family):
            _err(errors, f"{p}.family", "required", "family is required.")
        elif not isinstance(family, str) or not _FAMILY.fullmatch(family):
            _err(errors, f"{p}.family", "invalid_type", "family has 1 to 40 characters of letters, digits, space, . _ and -.")
        m = f.get("media")
        if _absent(m):
            _err(errors, f"{p}.media", "required", "media is required.")
        elif not isinstance(m, str):
            _err(errors, f"{p}.media", "invalid_type", "media must be an id.")
        elif len(m) > 64:
            _err(errors, f"{p}.media", "too_long", "media is not a valid id.")
        elif media is not None and m not in media:
            _err(errors, f"{p}.media", "unknown_media", "The font file does not exist.")
        _optional_number_option(errors, f, "weight", FONT_WEIGHTS, f"{p}.weight")


def validate_theme(tokens: Any, media_ids: Optional[Iterable[str]] = None) -> list:
    """The problems of a theme as ``[{path, code, message}]``, in the engine's order: colors, darkMode, darkColors,
    fontBody, fontHeading, scale, radius, containerWidth, buttonStyle, then the optional tokens scheme, buttons, shadow,
    density, headingWeight, palette, fonts. With ``media_ids`` a custom font's media must be one of them
    (``unknown_media``); without, the media are not checked."""
    errors: list = []
    if not isinstance(tokens, dict):
        _err(errors, "", "invalid_document", "The theme must be an object.")
        return errors
    _validate_palette(errors, tokens.get("colors"), "colors")
    _enum_field(errors, tokens, "darkMode", ["off", "auto"])
    _validate_palette(errors, tokens.get("darkColors"), "darkColors")
    custom = _custom_font_ids(tokens.get("fonts"))
    _font_field(errors, tokens, "fontBody", custom)
    _font_field(errors, tokens, "fontHeading", custom)
    _enum_field(errors, tokens, "scale", SCALES)
    _number_field(errors, tokens, "radius", 0, 24)
    _number_field(errors, tokens, "containerWidth", 960, 1440)
    _enum_field(errors, tokens, "buttonStyle", ["solid", "outline"])
    _optional_enum(errors, tokens, "scheme", SCHEMES)
    _optional_enum(errors, tokens, "buttons", BUTTONS)
    _optional_enum(errors, tokens, "shadow", SHADOWS)
    _optional_enum(errors, tokens, "density", DENSITIES)
    _optional_number_option(errors, tokens, "headingWeight", HEADING_WEIGHTS)
    _validate_palette_list(errors, tokens.get("palette"))
    _validate_fonts(errors, tokens.get("fonts"), None if media_ids is None else set(media_ids))
    return errors


def palette_ids_of(theme: Any) -> set:
    """The ids of the palette colours of a theme (as text, whatever the entry holds)."""
    lst = theme.get("palette") if isinstance(theme, dict) else None
    return {str(c.get("id")) if isinstance(c, dict) else "None" for c in lst} if isinstance(lst, list) else set()


def used_palette_ids(document: Any) -> set:
    """The ids named by ``palette:<id>`` style values of a document's blocks (every breakpoint set, every key but
    ``backgroundImage``; children included)."""
    out: set = set()
    stack = list(document.get("blocks", [])) if isinstance(document, dict) and isinstance(document.get("blocks"), list) else []
    while stack:
        block = stack.pop()
        if not isinstance(block, dict):
            continue
        style = block.get("style")
        if isinstance(style, dict):
            for s in style.values():
                if not isinstance(s, dict):
                    continue
                for key, value in s.items():
                    if key != "backgroundImage" and isinstance(value, str) and value.startswith("palette:"):
                        out.add(value[len("palette:"):])
        if isinstance(block.get("children"), list):
            stack.extend(block["children"])
    return out


def _parse_color(c: str) -> Optional[tuple]:
    if not _is_color(c):
        return None
    h = c[1:].lower()
    if len(h) == 3:
        h = h[0] + h[0] + h[1] + h[1] + h[2] + h[2]
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def _channel(v: int) -> float:
    s = v / 255
    return s / 12.92 if s <= 0.03928 else math.pow((s + 0.055) / 1.055, 2.4)


def contrast_ratio(a: str, b: str) -> float:
    """WCAG contrast ratio of two ``#rgb`` / ``#rrggbb`` colors (1 to 21; 1 when a color is invalid): the engine's ``contrastRatio``."""
    x, y = _parse_color(a), _parse_color(b)
    if x is None or y is None:
        return 1.0

    def lum(c: tuple) -> float:
        return 0.2126 * _channel(c[0]) + 0.7152 * _channel(c[1]) + 0.0722 * _channel(c[2])

    l1, l2 = lum(x), lum(y)
    return (max(l1, l2) + 0.05) / (min(l1, l2) + 0.05)
