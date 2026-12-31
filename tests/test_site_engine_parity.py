"""Parity with the site engine: the vectors of site texts and site actions, and own cases for the checks the document
validator gained with them (text bindings, action links, anchorRef, foreign own blocks, block style ids)."""
import copy
import json
import pathlib

import pytest

from qodalis_server_site import documents
from qodalis_server_site.documents import load_catalog, normalize_document, validate_document
from qodalis_server_site.site_actions import (
    MAX_SITE_ACTIONS, RESERVED_ACTION_FIELDS, action_link, action_value_ok, placeholder_action_links,
    usable_site_actions, validate_site_actions)
from qodalis_server_site.site_texts import (
    MAX_SITE_TEXTS, SITE_TEXT_NAME, UNSET, fit_bound_text, resolve_text_bindings, text_binding, usable_site_texts,
    validate_site_texts)

FIXTURES = pathlib.Path(__file__).parent / "fixtures" / "site"


def load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


VALIDATION = load("validation.json")
NORMALIZE = load("normalize.json")
TEXTS_VALIDATION = load("site-texts/validation.json")
TEXTS_BINDINGS = load("site-texts/bindings.json")
ACTIONS_VALIDATION = load("site-actions/validation.json")
ACTIONS_LINKS = load("site-actions/links.json")


def pairs(errors):
    return [(e["path"], e["code"]) for e in errors]


def expected(case):
    return [(e["path"], e["code"]) for e in case["errors"]]


def one_block(block_type, settings, **extra):
    return {"version": 1, "blocks": [{"id": "b", "type": block_type, "settings": settings, **extra}]}


# --------------------------------------------------------------------------------------------------------------------
# the vectors


def test_every_vector_file_is_there():
    assert len(VALIDATION) >= 465 and len(NORMALIZE) > 0
    assert len(TEXTS_VALIDATION) >= 16 and len(TEXTS_BINDINGS) >= 5
    assert len(ACTIONS_VALIDATION) >= 28 and len(ACTIONS_LINKS) > 0


@pytest.mark.parametrize("case", VALIDATION, ids=[c["name"] for c in VALIDATION])
def test_document_validation_vector(case):
    catalog = case.get("catalog") or load_catalog()
    assert pairs(validate_document(case["document"], catalog, case.get("refs"), case.get("page"))) == expected(case)


@pytest.mark.parametrize("case", NORMALIZE, ids=[c["name"] for c in NORMALIZE])
def test_document_normalize_vector(case):
    original = copy.deepcopy(case["document"])
    normalized = normalize_document(case["document"], load_catalog())
    assert json.dumps(normalized, sort_keys=True) == json.dumps(case["normalized"], sort_keys=True)
    assert case["document"] == original
    assert pairs(validate_document(normalized, load_catalog())) == expected(case)


@pytest.mark.parametrize("case", TEXTS_VALIDATION, ids=[c["name"] for c in TEXTS_VALIDATION])
def test_site_texts_validation_vector(case):
    texts = case["texts"] if "texts" in case else UNSET
    assert pairs(validate_site_texts(texts)) == expected(case)


@pytest.mark.parametrize("case", TEXTS_BINDINGS, ids=[c["name"] for c in TEXTS_BINDINGS])
def test_site_texts_binding_vector(case):
    doc = one_block("hero", {"title": case["value"]})
    refs = {"mediaIds": [], "formIds": [], "pageIds": [], "textNames": case["textNames"]}
    assert pairs(validate_document(doc, load_catalog(), refs)) == expected(case)


@pytest.mark.parametrize("case", ACTIONS_VALIDATION, ids=[c["name"] for c in ACTIONS_VALIDATION])
def test_site_actions_validation_vector(case):
    actions = case["actions"] if "actions" in case else UNSET
    assert pairs(validate_site_actions(actions, case.get("pageIds"))) == expected(case)


@pytest.mark.parametrize("case", ACTIONS_LINKS, ids=[c["name"] for c in ACTIONS_LINKS])
def test_site_actions_link_vector(case):
    doc = one_block("hero", {"title": "Hi", "primaryLabel": "Go", "primaryLink": case["link"]})
    refs = {"mediaIds": [], "formIds": [], "pageIds": ["P1"], "actionIds": case["actionIds"]}
    assert pairs(validate_document(doc, load_catalog(), refs)) == expected(case)


# --------------------------------------------------------------------------------------------------------------------
# site texts


def test_texts_null_is_not_absent():
    assert validate_site_texts() == [] and validate_site_texts(UNSET) == []
    assert pairs(validate_site_texts(None)) == [("texts", "invalid_type")]


def test_texts_limits_and_order():
    assert MAX_SITE_TEXTS == 100
    many = {"t%d" % i: "x" for i in range(101)}
    assert pairs(validate_site_texts(many)) == [("texts", "too_many_texts")]
    # a tab and a new line are allowed, a carriage return is not
    assert validate_site_texts({"a": "x\ty\nz"}) == []
    assert pairs(validate_site_texts({"a": "x\ry"})) == [("texts.a", "invalid_text_value")]
    assert pairs(validate_site_texts({"a": "\x7f"})) == [("texts.a", "invalid_text_value")]
    # a name that ends with a line feed is no name; the path shows 40 UTF-16 units of it
    assert pairs(validate_site_texts({"a\n": "x"})) == [("texts.a\n", "invalid_text_name")]
    assert pairs(validate_site_texts({"\U0001f600" * 30: "x"})) == [("texts." + "\U0001f600" * 20, "invalid_text_name")]
    # integer-like names come first, as in JavaScript
    assert pairs(validate_site_texts({"b!": "x", "10": "x", "2": "x"})) == [
        ("texts.2", "invalid_text_name"), ("texts.10", "invalid_text_name"), ("texts.b!", "invalid_text_name")]
    assert SITE_TEXT_NAME.fullmatch("a_1") and not SITE_TEXT_NAME.fullmatch("a\n")


def test_usable_texts_drop_the_invalid():
    out = usable_site_texts({"a": "x", "B": "y", "c": 5, "d": "z"})
    assert out["texts"] == {"a": "x", "d": "z"}
    assert [p.split(" (")[1] for p in out["problems"]] == ["invalid_text_name)", "invalid_text_value)"]
    assert usable_site_texts("x") == {"texts": {}, "problems": []}


def test_text_binding_is_exact():
    assert text_binding({"bind": {"text": "phone"}}) == "phone"
    for value in ({"bind": {"text": "phone"}, "x": 1}, {"bind": {"text": "phone", "x": 1}}, {"bind": {"text": "Phone"}},
                  {"bind": {"text": 5}}, {"bind": []}, {"bind": "phone"}, {}, [], "phone", None, {"bind": {"text": "a\n"}}):
        assert text_binding(value) is None


def test_fit_bound_text():
    assert fit_bound_text({"type": "string"}, "a \n b\r\nc") == {
        "text": "a b c", "note": "line breaks became spaces (the field is one line)"}
    assert fit_bound_text({"type": "text"}, "a\nb") == {"text": "a\nb", "note": None}
    cut = fit_bound_text({"type": "string", "maxLength": 3}, "abcdef")
    assert cut == {"text": "abc", "note": "cut at 3 characters"}
    assert fit_bound_text({"type": "string"}, "\U0001f600" * 301)["text"] == "\U0001f600" * 300
    big = "|a|\n|-|\n" + "|x|\n" * 101
    assert fit_bound_text({"type": "markdown", "table": True}, big)["text"] == ""
    assert fit_bound_text({"type": "markdown"}, big)["text"] == big


def test_resolve_text_bindings():
    fields = [
        {"name": "title", "type": "string"},
        {"name": "body", "type": "text"},
        {"name": "items", "type": "list", "itemFields": [{"name": "label", "type": "string", "maxLength": 3}]},
        {"name": "n", "type": "number"},
    ]
    settings = {
        "title": {"bind": {"text": "phone"}}, "body": {"bind": {"text": "fax"}}, "n": {"bind": {"text": "phone"}},
        "items": [{"label": {"bind": {"text": "hours"}}}, {"label": "plain"}, "row"],
    }
    original = copy.deepcopy(settings)
    used, missing, fitted = set(), [], []
    out = resolve_text_bindings(settings, fields, {"phone": "0123", "hours": "Mon-Fri"}, used, missing.append,
                                lambda name, field, note: fitted.append((name, field["name"], note)))
    assert settings == original
    assert out == {"title": "0123", "body": "", "n": {"bind": {"text": "phone"}},
                   "items": [{"label": "Mon"}, {"label": "plain"}, "row"]}
    assert used == {"phone", "fax", "hours"} and missing == ["fax"] and fitted == [("hours", "label", "cut at 3 characters")]
    plain = {"title": "x"}
    assert resolve_text_bindings(plain, fields, {}, set(), lambda n: None) is plain


# --------------------------------------------------------------------------------------------------------------------
# site actions


def act(**over):
    return {"id": "a1", "name": "Call me", "enabled": True, "flowId": "F1", "success": {"message": "Thanks"},
            "failure": "Try later", **over}


def test_actions_absent_null_and_limits():
    assert validate_site_actions() == [] and validate_site_actions(UNSET) == []
    assert pairs(validate_site_actions(None)) == [("actions", "invalid_type")]
    assert MAX_SITE_ACTIONS == 50 and "action" in RESERVED_ACTION_FIELDS
    assert pairs(validate_site_actions([act(success={"pageId": "P1"})], [])) == [("actions[0].success", "unknown_page")]
    assert validate_site_actions([act(success={"pageId": "P1"})], ["P1"]) == []
    assert pairs(validate_site_actions([act(success={"pageId": "P1"})])) == []  # no list of pages: not checked


def test_actions_text_rules_follow_javascript():
    # trim of JavaScript: a no-break space and a byte order mark are white space, so a name of them is empty
    assert pairs(validate_site_actions([act(name="\u00a0\ufeff")])) == [("actions[0].name", "invalid_action_name")]
    assert pairs(validate_site_actions([act(name="a\x1fb")])) == [("actions[0].name", "invalid_action_name")]
    assert pairs(validate_site_actions([act(name="a\x85b")])) == []  # NEL is no control character here
    assert pairs(validate_site_actions([act(name="x" * 81)])) == [("actions[0].name", "invalid_action_name")]
    assert pairs(validate_site_actions([act(name="\U0001f600" * 80)])) == []


def test_actions_input_size_counts_json_characters():
    assert validate_site_actions([act(input={"a": "x" * 4080})]) == []
    assert pairs(validate_site_actions([act(input={"a": "x" * 4090})])) == [("actions[0].input", "input_too_large")]
    # a lone surrogate is a 6 character escape in JSON
    assert pairs(validate_site_actions([act(input={"a": "\ud800" * 700})])) == [("actions[0].input", "input_too_large")]
    assert pairs(validate_site_actions([act(input=[])])) == [("actions[0].input", "invalid_input")]


def test_actions_field_and_limit_rules():
    def field(**over):
        return {"name": "a", "type": "text", "maxLength": 5, **over}
    assert pairs(validate_site_actions([act(fields=[field(maxLength=True)])])) == [("actions[0].fields[0].maxLength", "invalid_field_length")]
    assert pairs(validate_site_actions([act(fields=[field(maxLength=2.5)])])) == [("actions[0].fields[0].maxLength", "invalid_field_length")]
    assert validate_site_actions([act(fields=[field(maxLength=5.0)])]) == []
    assert pairs(validate_site_actions([act(fields=["x"])])) == [("actions[0].fields[0]", "invalid_type")]
    assert pairs(validate_site_actions([act(fields="x")])) == [("actions[0].fields", "invalid_type")]
    assert validate_site_actions([act(fields=None, limit=None, input=None)]) == []  # null is absent
    assert pairs(validate_site_actions([act(limit={"perVisitor": None})])) == [("actions[0].limit", "invalid_limit")]
    assert pairs(validate_site_actions([act(limit={"perHour": 1})])) == [("actions[0].limit", "invalid_limit")]
    assert pairs(validate_site_actions([act(limit={"perSite": 100001})])) == [("actions[0].limit", "invalid_limit")]
    assert validate_site_actions([act(limit={})]) == []
    assert pairs(validate_site_actions([act(success={"message": "x", "pageId": "P"})])) == [("actions[0].success", "invalid_success")]
    assert pairs(validate_site_actions([act(), "x"])) == [("actions[1]", "invalid_action")]


def test_usable_actions_drop_the_invalid():
    out = usable_site_actions([act(), act(), act(id="a2", enabled=1), act(id="a3", success={"pageId": "P9"})])
    assert [a["id"] for a in out["actions"]] == ["a1", "a3"]  # an unknown page is not a reason to drop
    assert [p.split("(")[1] for p in out["problems"]] == ["duplicate_action_id)", "invalid_type)"]
    assert usable_site_actions(None) == {"actions": [], "problems": []}


def test_action_value_ok_and_action_link():
    assert action_value_ok("product_id", "42")
    assert action_value_ok("product_id", {"from": "row", "field": "id"})
    assert not action_value_ok("product_id", {"from": "row", "field": "id", "x": 1})
    assert not action_value_ok("product_id", {"from": "row", "field": "1id"})
    assert not action_value_ok("website", "x") and not action_value_ok("A", "x") and not action_value_ok("a", 5)
    assert action_value_ok("a", "x" * 500) and not action_value_ok("a", "x" * 501)
    assert not action_value_ok("a", "\U0001f600" * 251)  # 502 UTF-16 units, as the engine counts
    assert not action_value_ok("a", "x\ny")
    link = {"type": "action", "actionId": "a1", "values": {"product_id": "42", "bad": 5, "website": "x",
                                                            "r": {"from": "row", "field": "id", "x": 1}}}
    assert action_link(link) == {"type": "action", "actionId": "a1", "values": {"product_id": "42"}}
    assert action_link({"type": "action", "actionId": "a1", "values": {"bad": 5}}) == {"type": "action", "actionId": "a1"}
    assert action_link({"type": "action", "actionId": "a b"}) is None
    assert action_link({"type": "action", "placeholder": "Call"}) == {"type": "action", "placeholder": "Call"}
    assert action_link({"type": "action", "placeholder": " "}) is None
    assert action_link({"type": "url", "actionId": "a1"}) is None and action_link("x") is None


def test_placeholder_action_links():
    doc = {"a": [{"type": "action", "actionId": "a1", "values": {"x": "1"}}, {"type": "action", "actionId": "zz"}],
           "b": {"type": "url", "url": "/x"}}
    assert placeholder_action_links(doc, [act(), "junk"]) == {
        "a": [{"type": "action", "placeholder": "Call me"}, {"type": "action", "placeholder": "Action"}],
        "b": {"type": "url", "url": "/x"}}
    assert doc["a"][0]["actionId"] == "a1"


# --------------------------------------------------------------------------------------------------------------------
# the document validator: checks added with them


REFS = {"mediaIds": [], "formIds": [], "pageIds": ["P1"]}


def hero(link):
    return one_block("hero", {"title": "Hi", "primaryLabel": "Go", "primaryLink": link})


def test_refs_keys_text_names_and_action_ids():
    bound = one_block("hero", {"title": {"bind": {"text": "fax"}}})
    assert validate_document(bound, None, {**REFS}) == []  # absent textNames: not checked
    assert validate_document(bound, None, {**REFS, "textNames": None}) == []
    assert pairs(validate_document(bound, None, {**REFS, "textNames": []})) == [("blocks[0].settings.title", "unknown_text")]
    assert validate_document(bound, None, {**REFS, "textNames": ["fax"]}) == []
    assert validate_document(bound, None, None) == []
    link = {"type": "action", "actionId": "a1"}
    assert validate_document(hero(link), None, {**REFS}) == []
    assert pairs(validate_document(hero(link), None, {**REFS, "actionIds": []})) == [
        ("blocks[0].settings.primaryLink.actionId", "unknown_action")]
    assert validate_document(hero(link), None, {**REFS, "actionIds": ("a1",)}) == []


def test_text_binding_only_in_text_fields():
    binding = {"bind": {"text": "phone"}}
    refs = {**REFS, "textNames": ["phone"]}
    # a number, a select and a media field take no binding
    assert pairs(validate_document(one_block("hero", {"title": "x", "image": binding}), None, refs)) == [
        ("blocks[0].settings.image", "invalid_type")]
    # a list row, a text field and a markdown field do
    assert validate_document(one_block("richText", {"body": binding}), None, refs) == []
    assert validate_document(one_block("cards", {"items": [{"title": binding, "text": binding}]}), None, refs) == []
    errors = validate_document(one_block("cards", {"items": [{"title": {"bind": {"text": "fax"}}}]}), None, refs)
    assert pairs(errors) == [("blocks[0].settings.items[0].title", "unknown_text")] and errors[0]["blockId"] == "b"
    # an empty binding object is no binding: text expected
    assert pairs(validate_document(one_block("richText", {"body": {"bind": {}}}), None, refs)) == [
        ("blocks[0].settings.body", "invalid_type")]
    # a bound text skips the length and line checks (the build fits it)
    assert validate_document(one_block("hero", {"title": binding}), None, refs) == []


def test_action_link_checks():
    refs = {**REFS, "actionIds": ["a1"]}

    def codes(link, r=refs):
        return pairs(validate_document(hero(link), None, r))
    path = "blocks[0].settings.primaryLink"
    assert codes({"type": "action", "actionId": "a1", "values": {"product_id": "1"}}) == []
    assert codes({"type": "action", "actionId": "a" * 33}) == [(path + ".actionId", "invalid_link"), ]
    assert codes({"type": "action", "actionId": "a1\n"}) == [(path + ".actionId", "invalid_link")]
    assert codes({"type": "action", "actionId": "a2"}) == [(path + ".actionId", "unknown_action")]
    assert codes({"type": "action", "actionId": "a1", "values": None}) == [(path + ".values", "invalid_link")]
    assert codes({"type": "action", "actionId": "a1", "values": []}) == [(path + ".values", "invalid_link")]
    assert codes({"type": "action", "actionId": "a1", "values": {"a%d" % i: "x" for i in range(11)}}) == [
        (path + ".values", "invalid_link")]
    assert codes({"type": "action", "actionId": "a1", "values": {"website": "x"}}) == [(path + ".values", "invalid_link")]
    assert codes({"type": "action", "actionId": 5}) == [(path, "invalid_link")]
    assert codes({"type": "action"}) == [(path, "invalid_link")]
    assert codes({"type": "action", "actionId": "a1", "x": 1}) == [(path, "invalid_link")]
    assert codes({"type": "action", "actionId": "a1", "placeholder": "x"}) == [(path, "invalid_link")]
    assert codes({"type": "action", "placeholder": "Call"}) == []
    assert codes({"type": "action", "placeholder": ""}) == [(path + ".placeholder", "invalid_link")]
    assert codes({"type": "action", "placeholder": "x" * 81}) == [(path + ".placeholder", "invalid_link")]
    assert codes({"type": "action", "placeholder": "x", "values": {}}) == [(path, "invalid_link")]
    assert codes({"type": "button"}) == [(path + ".type", "invalid_type")]


OWN_CATALOG = {
    **load_catalog(),
    "blocks": load_catalog()["blocks"] + [{
        "type": "shop:toc", "title": "Table of contents", "category": "content", "container": True,
        "fields": [{"name": "target", "label": "Target", "type": "anchorRef"},
                   {"name": "id", "label": "Id", "type": "anchor"}],
        "styles": ["paddingTop"], "source": {"kind": "pack", "id": "shop"}, "needsStorage": True,
        "variants": [{"id": "wide", "name": "Wide"}],
    }],
}


def test_anchor_ref_never_declares_an_anchor():
    def codes(*blocks):
        doc = {"version": 1, "blocks": [dict(b, id="b%d" % i) for i, b in enumerate(blocks)]}
        return pairs(validate_document(doc, OWN_CATALOG))
    toc = {"type": "shop:toc", "settings": {"target": "intro"}}
    assert codes(toc, toc) == []  # a reference repeats freely
    assert codes({"type": "shop:toc", "settings": {"target": "main"}}) == [("blocks[0].settings.target", "invalid_anchor")]
    assert codes({"type": "shop:toc", "settings": {"target": "x-sent"}}) == [("blocks[0].settings.target", "invalid_anchor")]
    assert codes({"type": "shop:toc", "settings": {"target": "Intro"}}) == [("blocks[0].settings.target", "invalid_anchor")]
    assert codes({"type": "shop:toc", "settings": {"target": "intro\n"}}) == [("blocks[0].settings.target", "invalid_anchor")]
    assert codes({"type": "shop:toc", "settings": {"target": 5}}) == [("blocks[0].settings.target", "invalid_type")]
    # an anchor and a reference of the same name are different things
    assert codes({"type": "shop:toc", "settings": {"target": "intro", "id": "intro"}}) == []
    assert codes({"type": "shop:toc", "settings": {"id": "a"}}, {"type": "shop:toc", "settings": {"id": "a"}}) == [
        ("blocks[1].settings.id", "duplicate_anchor")]
    # a definition with variants, source and needsStorage is an ordinary definition
    assert codes({"type": "shop:toc", "settings": {}, "children": [{"id": "k", "type": "richText", "settings": {"body": "x"}}]}) == []


def test_foreign_own_blocks_check_only_the_structure():
    def check(block, depth_blocks=None):
        return validate_document({"version": 1, "blocks": [block]}, None, REFS)
    assert check({"id": "a", "type": "shop:grid", "settings": {"anything": [1, {"x": None}]}}) == []
    assert pairs(check({"id": "a", "type": "shop:grid"})) == [("blocks[0].settings", "invalid_document")]
    assert pairs(check({"id": "a", "type": "shop:grid", "settings": []})) == [("blocks[0].settings", "invalid_document")]
    assert pairs(check({"id": "a b", "type": "shop:grid", "settings": {}})) == [("blocks[0].id", "invalid_id")]
    # not a name of that form: unknown
    for name in ("shop", "Shop:grid", "shop:Grid", "shop:", ":grid", "s:grid", "shop:grid\n", "a" * 41 + ":grid", "shop:1x",
                 "shop:grid:x"):
        assert pairs(check({"id": "a", "type": name, "settings": {}})) == [("blocks[0].type", "unknown_block")], name
    assert check({"id": "a", "type": "sh:g", "settings": {}}) == []
    assert check({"id": "a", "type": "a" * 40 + ":" + "b" * 40, "settings": {}}) == []
    # style, hideOn and the catalogue's rules do not apply; the variant and the children do
    assert check({"id": "a", "type": "shop:grid", "settings": {}, "style": 5, "hideOn": "x"}) == []
    assert pairs(check({"id": "a", "type": "shop:grid", "settings": {}, "variant": "Bad"})) == [("blocks[0].variant", "invalid_variant")]
    assert pairs(check({"id": "a", "type": "shop:grid", "settings": {}, "children": "x"})) == [("blocks[0].children", "invalid_type")]
    assert check({"id": "a", "type": "shop:grid", "settings": {}, "children": []}) == []
    # children are blocks without a parent: a section inside is fine, a duplicate id is not, an error carries its own id
    nested = {"id": "a", "type": "shop:grid", "settings": {}, "children": [
        {"id": "s", "type": "section", "settings": {}}, {"id": "a", "type": "richText", "settings": {"body": "x"}},
        {"id": "u", "type": "nope", "settings": {}}]}
    errors = check(nested)
    assert pairs(errors) == [("blocks[0].children[1].id", "duplicate_id"), ("blocks[0].children[2].type", "unknown_block")]
    assert [e["blockId"] for e in errors] == ["a", "u"]
    # an own block can hold anything, up to the depth limit
    deep = {"id": "d6", "type": "richText", "settings": {"body": "x"}}
    for i in (5, 4, 3, 2, 1):
        deep = {"id": "d%d" % i, "type": "shop:grid", "settings": {}, "children": [deep]}
    assert check(deep) == []
    deeper = {"id": "d0", "type": "shop:grid", "settings": {}, "children": [deep]}
    assert pairs(check(deeper)) == [("blocks[0]" + ".children[0]" * 5 + ".children", "too_deep")]
    # the error of a foreign block has its id
    assert check({"id": "a", "type": "shop:grid", "settings": 1})[0]["blockId"] == "a"
    # a container of the catalogue holding an own block: allowedChildren is not applied to an unknown type
    columns = {"id": "c", "type": "columns", "settings": {}, "children": [{"id": "g", "type": "shop:grid", "settings": {}}]}
    assert check(columns) == []


def test_block_style_id_form():
    def codes(variant):
        return pairs(validate_document(one_block("richText", {"body": "x"}, variant=variant)))
    for ok in ("wide", "a", "a-b-2", "a" * 32):
        assert codes(ok) == [], ok
    for bad in ("", "Wide", "1a", "-a", "a_b", "a" * 33, "a b", "wide\n", 5, True, [], {}):
        assert codes(bad) == [("blocks[0].variant", "invalid_variant")], bad
    assert pairs(validate_document({"version": 1, "blocks": [{"id": "b", "type": "richText", "settings": {"body": "x"}, "variant": None}]})) == []
    # the variant is checked before the other rules of the block
    doc = one_block("richText", {"body": 5}, variant="X")
    assert pairs(validate_document(doc)) == [("blocks[0].variant", "invalid_variant"), ("blocks[0].settings.body", "invalid_type")]


def test_variant_survives_normalization():
    doc = one_block("richText", {"body": "x", "extra": 1}, variant="wide")
    assert normalize_document(doc, load_catalog())["blocks"][0] == {
        "id": "b", "type": "richText", "settings": {"body": "x"}, "variant": "wide"}


def test_field_type_list_of_nothing_and_label_messages():
    catalog = {"blocks": [{"type": "t", "title": "T", "category": "content", "fields": [
        {"name": "rows", "label": "Rows", "type": "list", "itemFields": [], "maxItems": 1},
        {"name": "df", "label": "Data", "type": "datafield", "fieldTypes": []},
    ]}], "styles": load_catalog()["styles"]}
    refs = {"mediaIds": [], "formIds": [], "pageIds": [], "collections": {"a/b": {"keyField": "k", "fields": [
        {"name": "k", "type": "text"}]}}}
    page = {"kind": "item", "itemCollection": "a/b"}
    doc = one_block("t", {"rows": [{"x": 1}, {}], "df": "k"})
    errors = validate_document(doc, catalog, refs, page)
    assert pairs(errors) == [("blocks[0].settings.rows", "too_many_items"), ("blocks[0].settings.df", "unknown_field")]
    assert errors[0]["message"] == "Rows has at most 1 items."
    # an empty itemFields keeps no key of a row in normalization, as in the engine
    assert normalize_document(doc, catalog)["blocks"][0]["settings"]["rows"] == [{}, {}]


def test_document_size_counts_a_lone_surrogate_as_six_bytes():
    assert documents._json_size({"a": "\ud800"}, 10**9) == len('{"a":"\\ud800"}'.encode())
    pad = "\ud800" * (documents.MAX_BYTES // 6)
    assert pairs(validate_document({"version": 1, "blocks": [], "pad": pad})) == [("", "too_long")]
