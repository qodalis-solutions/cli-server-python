"""The engine's parts.json (validate_chrome / validate_parts) and the Phase 4 checks of normalization, plus what the
vectors cannot hold (key order, lone surrogates, code point lengths)."""
import copy
import json
import pathlib

import pytest

from qodalis_server_site.documents import (
    load_catalog, normalize_document, validate_chrome, validate_document, validate_parts)

PARTS = json.loads((pathlib.Path(__file__).parent / "fixtures" / "site" / "parts.json").read_text(encoding="utf-8"))


def pairs(errors):
    return [(e["path"], e["code"]) for e in errors]


def test_parts_vectors_are_present():
    assert len(PARTS) == 26


@pytest.mark.parametrize("case", PARTS, ids=[c["name"] for c in PARTS])
def test_parts_vector(case):
    fn = case["fn"]
    if fn == "parts":
        actual = validate_parts(case.get("input"))
    else:
        actual = validate_chrome(case.get("input"), case.get("parts"), site=(fn == "site"))
    assert pairs(actual) == [(e["path"], e["code"]) for e in case["errors"]]


def test_chrome_without_parts_checks_only_the_form():
    assert validate_chrome({"header": "anything", "footer": 5}) == [
        {"path": "footer", "code": "invalid_type", "message": "The footer must be text."}]
    assert pairs(validate_chrome({"header": "x" * 65})) == [("header", "too_long")]
    assert validate_chrome({"header": "\U0001F600" * 64}) == []  # 64 code points, 256 bytes
    assert pairs(validate_chrome({"header": "default"}, {}, site=True)) == [("header", "unknown_part")]
    assert validate_chrome(None) == [] and validate_chrome({"header": None, "footer": ""}) == []


def test_validate_parts_ids_are_ascii_and_end_anchored():
    assert pairs(validate_parts([{"id": "a\n", "kind": "header"}])) == [("parts[0].id", "invalid_id")]
    assert pairs(validate_parts([{"id": "\u00e9", "kind": "header"}])) == [("parts[0].id", "invalid_id")]
    assert validate_parts(None) == []


def test_shared_in_part_comes_before_the_other_errors_of_the_block():
    doc = {"version": 1, "blocks": [{"id": "s", "type": "shared", "settings": {}}]}
    assert pairs(validate_document(doc, None, None, {"part": "header"})) == [
        ("blocks[0].type", "shared_in_part"), ("blocks[0].settings.part", "required")]
    assert pairs(validate_document(doc)) == [("blocks[0].settings.part", "required")]


def test_menu_part_and_palette_refs():
    def doc(*blocks):
        return {"version": 1, "blocks": list(blocks)}

    menu = {"id": "m", "type": "menu", "settings": {"menu": "nope"}}
    assert pairs(validate_document(doc(menu), None, {"menuIds": ["x"]})) == [("blocks[0].settings.menu", "unknown_menu")]
    assert validate_document(doc(menu), None, {}) == []  # menuIds absent: not checked
    shared = {"id": "s", "type": "shared", "settings": {"part": "H"}}
    parts = {"H": {"kind": "header"}}
    assert pairs(validate_document(doc(shared), None, {"parts": parts})) == [("blocks[0].settings.part", "wrong_part_kind")]
    assert pairs(validate_document(doc(shared), None, {"parts": {}})) == [("blocks[0].settings.part", "unknown_part")]
    styled = {"id": "r", "type": "richText", "settings": {"body": "x"}, "style": {"base": {"background": "palette:brand"}}}
    assert validate_document(doc(styled), None, {}) == []
    assert pairs(validate_document(doc(styled), None, {"paletteIds": ["x"]})) == [
        ("blocks[0].style.base.background", "invalid_style")]


def test_style_errors_come_in_a_fixed_order():
    block = {"id": "r", "type": "richText", "settings": {"body": "x"}, "style": {
        "zz": {}, "mobile": {"hidden": 1, "paddingTop": "no"}, "10": {}, "base": {"width": "x", "gap": "md"}}}
    assert pairs(validate_document({"version": 1, "blocks": [block]})) == [
        ("blocks[0].style.base.gap", "unknown_style"), ("blocks[0].style.base.width", "invalid_style"),
        ("blocks[0].style.mobile.hidden", "invalid_style"), ("blocks[0].style.mobile.paddingTop", "invalid_style"),
        ("blocks[0].style.10", "unknown_style"), ("blocks[0].style.zz", "unknown_style")]


def test_normalize_hide_on_and_hero_layout():
    catalog = load_catalog()
    doc = {"version": 1, "blocks": [
        {"id": "a", "type": "richText", "settings": {}, "hideOn": ["tablet"]},
        {"id": "b", "type": "hero", "settings": {"layout": "split"}},
        {"id": "c", "type": "hero", "settings": {"layout": "split", "variant": "centered"}}]}
    original = copy.deepcopy(doc)
    out = normalize_document(doc, catalog)
    assert doc == original
    assert out["blocks"][0] == {"id": "a", "type": "richText", "settings": {},
                                "style": {"tablet": {"hidden": True}, "mobile": {"hidden": False}}}
    assert out["blocks"][1]["settings"] == {"variant": "image-right"}
    assert out["blocks"][2]["settings"] == {"layout": "split", "variant": "centered"}


def test_normalize_does_not_depend_on_key_order():
    a = {"version": 1, "blocks": [{"id": "a", "type": "heading", "settings": {"ti\x00tle": "1", "title": "2"}}]}
    b = {"version": 1, "blocks": [{"id": "a", "type": "heading", "settings": {"title": "2", "ti\x00tle": "1"}}]}
    assert normalize_document(a, {"blocks": []}) == normalize_document(b, {"blocks": []})
    assert normalize_document(a, {"blocks": []})["blocks"][0]["settings"]["title"] == "2"


def test_too_many_shared_blocks_goes_on():
    blocks = [{"id": f"s{i}", "type": "shared", "settings": {"part": "P"}} for i in range(21)]
    errors = pairs(validate_document({"version": 1, "blocks": blocks}))
    assert errors[0] == ("blocks", "too_many_shared") and len(errors) == 1
