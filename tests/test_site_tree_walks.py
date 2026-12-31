"""Documents are walked, never searched as text (Node: ``site-block-packs.test.ts``, "come from the block tree"): the packs a version uses, the blocks lost with a theme
change, the bindings of a text and the uses of an action read the parsed tree, so a paragraph that contains JSON-looking text counts for nothing."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from qodalis_server_site.actions import SiteActions
from qodalis_server_site.service_scripts import SiteScriptsMixin
from qodalis_server_site.service_texts import _has_binding
from qodalis_server_site.tree import block_types_of, for_each_block, has_text_binding, tree_has

TEXT = '"type":"shop:grid" and "bind":{"text":"promo"} and "actionId":"a1"'


def test_the_blocks_of_a_document_are_the_entries_of_blocks_and_children_a_text_that_looks_like_json_is_not_one():
    doc = {"version": 1, "blocks": [{"id": "b", "type": "richText", "settings": {"body": TEXT, "type": "shop:grid"}}]}
    assert block_types_of([doc]) == {"richText"}
    assert block_types_of([{"blocks": [{"id": "a", "type": "columns", "children": [{"id": "c", "type": "shop:grid"}]}]}]) == {"columns", "shop:grid"}
    assert block_types_of([{"blocks": [{"id": "a", "type": "hero", "settings": {"link": {"type": "shop:grid"}}}]}]) == {"hero"}
    seen: list[str] = []
    for_each_block([doc], lambda b: seen.append(b["type"]))
    assert seen == ["richText"]


def test_the_packs_of_a_version_come_from_the_block_tree():
    def used(blocks: list) -> dict:
        bundle = {"pages": [{"id": "p", "document": {"version": 1, "blocks": blocks}}], "parts": [], "packs": [{"id": "shop", "blocks": [{"type": "shop:grid"}]}]}
        return SiteScriptsMixin._used_pack_blocks(bundle)

    assert used([{"id": "b", "type": "richText", "settings": {"body": TEXT, "type": "shop:grid"}}]) == {}
    assert used([{"id": "b", "type": "columns", "children": [{"id": "c", "type": "shop:grid", "settings": {}}]}]) == {"shop": ["shop:grid"]}


def test_a_text_binding_is_a_bind_object_in_the_tree_never_text_that_looks_like_one():
    assert has_text_binding([{"settings": {"body": TEXT}}], "promo") is False
    assert has_text_binding([{"settings": {"title": {"bind": {"text": "promo"}}}}], "promo") is True
    assert has_text_binding([{"settings": {"title": {"bind": {"text": "other"}}}}], "promo") is False
    assert _has_binding({"blocks": [{"settings": {"body": TEXT}}]}, "promo") is False
    assert _has_binding({"blocks": [{"settings": {"t": {"bind": {"text": "promo"}}}}]}, "promo") is True


def test_an_action_use_is_an_object_with_the_action_id_in_the_settings_not_text_that_contains_it():
    assert tree_has({"settings": {"body": TEXT}}, lambda o: o.get("actionId") == "a1") is False
    assert tree_has({"settings": {"x": [{"actionId": "a1"}]}}, lambda o: o.get("actionId") == "a1") is True

    pages = [{"id": "p1", "title": "Text", "document": {"blocks": [{"id": "t", "type": "richText", "settings": {"body": TEXT}}]}},
             {"id": "p2", "title": "Link", "document": {"blocks": [{"id": "l", "type": "button", "settings": {"link": {"type": "action", "actionId": "a1"}}}]}}]
    parts = [{"id": "q1", "name": "Footer", "document": {"blocks": [{"id": "f", "type": "richText", "settings": {"body": TEXT}}]}}]

    async def list_pages(_site: str) -> list:
        return pages

    async def list_parts(_site: str) -> list:
        return parts

    stub = SimpleNamespace(store=SimpleNamespace(list_pages=list_pages, list_parts=list_parts))
    found = asyncio.run(SiteActions._used_by(stub, {"id": "s"}, "a1"))
    assert found == [{"pageId": "p2", "pageTitle": "Link", "blockId": "l"}]
