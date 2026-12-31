"""What the plugin knows of the site engine: its version, the page templates, the default theme and the theme validator
(``validateTheme``).  No engine code runs in Python: this server does not render (``info.render`` is ``client``)."""

from __future__ import annotations

import copy
import json
import re
from functools import lru_cache
from importlib import resources
from typing import Any

from .documents import load_catalog

ENGINE = 1

FONT_KEYS = ["system-sans", "system-serif", "system-mono", "humanist", "geometric", "classic"]
SCALES = ["compact", "regular", "spacious"]
PALETTE_KEYS = ["background", "surface", "text", "muted", "primary", "primaryText", "border"]
_COLOR = re.compile(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})", re.ASCII)


@lru_cache(maxsize=1)
def _engine_data() -> dict:
    return json.loads(resources.files(__package__).joinpath("engine_data.json").read_text(encoding="utf-8"))


def engine_version() -> str:
    return resources.files(__package__).joinpath("engine_version.txt").read_text(encoding="utf-8").strip()


def templates() -> list[dict]:
    """The page templates (``blank``, ``landing``, ``about``, ``pricing``, ``contact``, ``faq``): ``{id, name,
    description, document}``."""
    return _engine_data()["templates"]


def template_document(template_id: str) -> Any:
    """A copy of the document of a template, or None."""
    for t in templates():
        if t["id"] == template_id:
            return copy.deepcopy(t["document"])
    return None


def default_theme() -> dict:
    return copy.deepcopy(_engine_data()["defaultTheme"])


def catalog() -> dict:
    return load_catalog()


def _err(errors: list, path: str, code: str, message: str) -> None:
    errors.append({"path": path, "code": code, "message": message})


def _validate_palette(errors: list, value: Any, path: str) -> None:
    if value is None:
        _err(errors, path, "required", "The palette is required.")
        return
    if not isinstance(value, dict):
        _err(errors, path, "invalid_type", "The palette must be an object.")
        return
    for k in PALETTE_KEYS:
        v = value.get(k)
        if v is None or v == "":
            _err(errors, f"{path}.{k}", "required", f"{k} is required.")
        elif not isinstance(v, str) or not _COLOR.fullmatch(v):
            _err(errors, f"{path}.{k}", "invalid_type", f"{k} must be a color like #rgb or #rrggbb.")


def _enum_field(errors: list, o: dict, name: str, values: list) -> None:
    v = o.get(name)
    if v is None or v == "":
        _err(errors, name, "required", f"{name} is required.")
    elif not isinstance(v, str):
        _err(errors, name, "invalid_type", f"{name} must be text.")
    elif v not in values:
        _err(errors, name, "invalid_option", f"{name} is not one of the options.")


def _number_field(errors: list, o: dict, name: str, lo: float, hi: float) -> None:
    v = o.get(name)
    if v is None or v == "":
        _err(errors, name, "required", f"{name} is required.")
    elif isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v in (float("inf"), float("-inf")):
        _err(errors, name, "invalid_type", f"{name} must be a number.")
    elif v < lo or v > hi:
        _err(errors, name, "out_of_range", f"{name} must be between {lo:g} and {hi:g}.")


def validate_theme(tokens: Any) -> list:
    """The problems of a theme, in the order colors, darkMode, darkColors, fontBody, fontHeading, scale, radius,
    containerWidth, buttonStyle (a missing value is ``required``, a wrong type ``invalid_type``, a value outside the
    options ``invalid_option``, outside its range ``out_of_range``)."""
    errors: list = []
    if not isinstance(tokens, dict):
        _err(errors, "", "invalid_document", "The theme must be an object.")
        return errors
    _validate_palette(errors, tokens.get("colors"), "colors")
    _enum_field(errors, tokens, "darkMode", ["off", "auto"])
    _validate_palette(errors, tokens.get("darkColors"), "darkColors")
    _enum_field(errors, tokens, "fontBody", FONT_KEYS)
    _enum_field(errors, tokens, "fontHeading", FONT_KEYS)
    _enum_field(errors, tokens, "scale", SCALES)
    _number_field(errors, tokens, "radius", 0, 24)
    _number_field(errors, tokens, "containerWidth", 960, 1440)
    _enum_field(errors, tokens, "buttonStyle", ["solid", "outline"])
    return errors


def theme_presets() -> list[dict]:
    """The ready-made themes of the engine (``themePresets``): ``{id, name, description, theme}``."""
    return copy.deepcopy(_engine_data()["presets"])


def base_theme_manifest() -> dict:
    """The manifest of the built-in theme ``base`` (the engine's ``baseTheme``): the look the engine has always had, with no files; its eight presets
    are its colour schemes.  A package cannot take the id ``base``."""
    return {
        "api": 1, "id": "base", "name": "Base", "version": engine_version(), "author": "Qodalis Solutions",
        "description": "The built-in look of the site builder: clean and neutral, with eight colour schemes.", "engine": ">=3.1.0",
        "tokens": default_theme(), "schemes": [{"id": p["id"], "name": p["name"], "tokens": p["theme"]} for p in theme_presets()],
    }
