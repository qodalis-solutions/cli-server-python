"""The engine's theme vectors (tests/fixtures/site/theme.json) against theme.validate_theme, byte for byte on errors."""
import json
import pathlib

import pytest

from qodalis_server_site.theme import palette_ids_of, used_palette_ids, validate_theme

VECTORS = json.loads((pathlib.Path(__file__).parent / "fixtures" / "site" / "theme.json").read_text(encoding="utf-8"))


def test_there_are_46_vectors():
    assert len(VECTORS) == 46


@pytest.mark.parametrize("case", VECTORS, ids=[c["name"] for c in VECTORS])
def test_vector(case):
    got = validate_theme(case["theme"], case.get("mediaIds"))
    # the vectors pin path and code (the message is free text), in order
    assert json.dumps([{"path": e["path"], "code": e["code"]} for e in got], ensure_ascii=False) == json.dumps(case["errors"], ensure_ascii=False)
    assert all(isinstance(e["message"], str) and e["message"] for e in got)


def test_media_are_not_checked_without_ids():
    t = {"fonts": {"custom": [{"id": "a", "family": "A", "media": "m"}]}}
    assert not any(e["code"] == "unknown_media" for e in validate_theme(t))
    assert any(e["code"] == "unknown_media" for e in validate_theme(t, []))


def test_booleans_and_infinity_are_not_numbers():
    base = VECTORS[0]["theme"]
    for bad in (True, float("inf"), float("nan")):
        errs = validate_theme({**base, "radius": bad})
        assert [(e["path"], e["code"]) for e in errs] == [("radius", "invalid_type")]


def test_code_point_limits():
    base = dict(VECTORS[0]["theme"])
    base["palette"] = [{"id": "😀" * 3, "name": "n", "light": "#fff", "dark": "#000"}]
    assert [e["code"] for e in validate_theme(base)] == ["invalid_id"]
    base["palette"] = [{"id": "a", "name": "😀" * 40, "light": "#fff", "dark": "#000"}]
    assert validate_theme(base) == []
    base["palette"][0]["name"] = "😀" * 41
    assert [e["code"] for e in validate_theme(base)] == ["too_long"]


def test_used_palette_ids_walks_blocks_children_and_every_set():
    doc = {"blocks": [
        {"type": "section", "style": {"base": {"background": "palette:brand", "backgroundImage": "palette:no"}, "tablet": {"color": "palette:ink"}},
         "children": [{"type": "text", "style": {"mobile": {"border": "palette:b-2", "color": "dark"}}}]},
        {"type": "text"}, "junk",
    ]}
    assert used_palette_ids(doc) == {"brand", "ink", "b-2"}
    assert used_palette_ids(None) == set() and used_palette_ids({"blocks": 3}) == set()


def test_palette_ids_of_theme():
    assert palette_ids_of({"palette": [{"id": "a"}, {"id": "b"}]}) == {"a", "b"}
    assert palette_ids_of({}) == set() and palette_ids_of(None) == set()
