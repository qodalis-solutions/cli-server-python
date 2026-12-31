"""The site engine's vectors (tests/fixtures/site, copied by scripts/sync-site-engine.py) against the Python
implementation of document normalization and validation, plus checks the vectors cannot hold."""
import copy
import json
import pathlib

import pytest

from qodalis_server_site import documents
from qodalis_server_site.documents import load_catalog, normalize_document, validate_document

FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "site"
VALIDATION = json.loads((FIXTURES / "validation.json").read_text(encoding="utf-8"))
NORMALIZE = json.loads((FIXTURES / "normalize.json").read_text(encoding="utf-8"))


def pairs(errors):
    return [(e["path"], e["code"]) for e in errors]


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def test_vector_files_are_not_empty():
    assert len(VALIDATION) >= 465
    assert len(NORMALIZE) > 0


@pytest.mark.parametrize("case", VALIDATION, ids=[c["name"] for c in VALIDATION])
def test_validation_vector(case):
    errors = validate_document(case["document"], case.get("catalog") or load_catalog(), case.get("refs"), case.get("page"))
    assert pairs(errors) == [(e["path"], e["code"]) for e in case["errors"]]


@pytest.mark.parametrize("case", NORMALIZE, ids=[c["name"] for c in NORMALIZE])
def test_normalize_vector(case):
    original = copy.deepcopy(case["document"])
    normalized = normalize_document(case["document"], load_catalog())
    assert canonical(normalized) == canonical(case["normalized"])
    assert case["document"] == original  # the input is not modified
    assert pairs(validate_document(normalized, load_catalog())) == [(e["path"], e["code"]) for e in case["errors"]]


def test_errors_carry_a_message_and_the_block_id():
    doc = {"version": 1, "blocks": [{"id": "h", "type": "heading", "settings": {}}]}
    errors = validate_document(doc, load_catalog())
    assert errors and all(e["message"] for e in errors)
    assert all(e.get("blockId") == "h" for e in errors)


def test_document_that_is_not_a_dict():
    for value in (None, [], "x", 1, True):
        assert pairs(validate_document(value, load_catalog())) == [("", "invalid_document")]
    assert normalize_document(None) is None
    assert normalize_document([1, "a\x00b"]) == [1, "a\x00b"]  # like the engine: only an object is normalized


def test_bool_is_not_a_version():
    assert pairs(validate_document({"version": True, "blocks": []})) == [("version", "invalid_document")]


def test_size_limit_is_counted_in_utf8_bytes_of_the_compact_json():
    def doc_of_size(target):
        # 1 block of richText with a markdown text, padded to the target size
        doc = {"version": 1, "blocks": [{"id": "a", "type": "richText", "settings": {"body": ""}}],
               "pad": ""}
        base = len(json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        doc["pad"] = "é" * ((target - base) // 2) + "x" * ((target - base) % 2)
        return doc

    at_limit = doc_of_size(documents.MAX_BYTES)
    assert len(json.dumps(at_limit, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) == documents.MAX_BYTES
    assert ("", "too_long") not in pairs(validate_document(at_limit))
    over = doc_of_size(documents.MAX_BYTES + 1)
    assert pairs(validate_document(over)) == [("", "too_long")]
    # many multi-byte characters: fewer characters than bytes
    wide = {"version": 1, "blocks": [], "pad": "€" * (documents.MAX_BYTES // 3 + 1)}
    assert pairs(validate_document(wide)) == [("", "too_long")]


def test_size_counts_the_same_bytes_as_json_dumps():
    doc = {"version": 1, "blocks": [{"id": "a", "type": "x", "n": [1, 2.5, None, True, "é€😀", {"k": []}]}]}
    expected = len(json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    assert documents._json_size(doc, 10**9) == expected


def test_very_deep_nesting_stops_at_too_deep_without_recursion_error():
    leaf = {"id": "leaf", "type": "richText", "settings": {}}
    for i in range(5000):
        leaf = {"id": f"c{i}", "type": "columns", "settings": {}, "children": [leaf]}
    doc = {"version": 1, "blocks": [leaf]}
    # 5001 nested blocks: over the block count, refused before any block is checked
    assert pairs(validate_document(doc)) == [("blocks", "too_many_blocks")]
    assert normalize_document(doc)["blocks"][0]["id"] == "c4999"
    assert normalize_document(doc)["blocks"][0]["id"] == "c4999"

    # deep but few blocks is impossible; deep values inside an unknown setting are ignored by the validator
    deep = []
    for _ in range(50000):
        deep = [deep]
    block = {"id": "a", "type": "unknownthing", "settings": {"x": deep}}
    assert pairs(validate_document({"version": 1, "blocks": [block]})) == [("blocks[0].type", "unknown_block")]
    assert normalize_document({"version": 1, "blocks": [block]})["blocks"][0]["settings"]["x"] is not deep

    # nesting beyond the limit with a handful of blocks stops at too_deep
    chain = {"id": "d7", "type": "richText", "settings": {}}
    for i in (6, 5, 4, 3, 2, 1):
        chain = {"id": f"d{i}", "type": "columns", "settings": {}, "children": [chain]}
    assert ("blocks[0]" + ".children[0]" * 5 + ".children", "too_deep") in pairs(
        validate_document({"version": 1, "blocks": [chain]}))


def test_trailing_newline_is_not_a_valid_id_anchor_or_url():
    catalog = load_catalog()
    block = {"id": "ab\n", "type": "richText", "settings": {}}
    assert ("blocks[0].id", "invalid_id") in pairs(validate_document({"version": 1, "blocks": [block]}, catalog))
    assert not documents._ID.fullmatch("ab\n")
    assert not documents._ANCHOR.fullmatch("ab\n")
    assert not documents._is_valid_address("/x\n")


def test_load_catalog_has_the_38_blocks():
    assert len(load_catalog()["blocks"]) == 38


def test_page_context_and_collection_refs():
    doc = {"version": 1, "blocks": []}
    refs = {"mediaIds": [], "formIds": [], "pageIds": [], "collections": {"a/b": {"keyField": None, "fields": []}}}
    assert pairs(validate_document(doc, None, refs, {"kind": "item", "itemCollection": "a/b"})) == [
        ("itemCollection", "not_an_item_collection")]
    assert pairs(validate_document(doc, None, None, {"kind": "x"})) == [("kind", "invalid_option")]
    assert pairs(validate_document(doc, None, None, {"kind": "item"})) == [("itemCollection", "required")]
    assert validate_document(doc, None, refs, {"kind": "page"}) == []


def test_lone_surrogates_count_as_their_six_character_escape_in_the_size():
    # the engine measures JSON.stringify, which writes a lone surrogate as \\udXXX (6 bytes), not as U+FFFD (3)
    doc = {"version": 1, "blocks": [], "pad": "\ud800", "\udc00": 1}
    assert documents._json_size(doc, 10**9) == len(
        '{"version":1,"blocks":[],"pad":"\\ud800","\\udc00":1}'.encode())
    assert validate_document(doc) == []
