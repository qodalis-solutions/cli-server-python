"""The pure helpers of applying a theme (Node: theme-apply.ts): tokens, menus, package paths, links, and the reserved addresses."""

from __future__ import annotations

import pytest

from qodalis_server_site.theme_apply import (first_segment, has_open_form, is_reserved_address, keep_site_own, map_menus, package_paths_of, remap_document,
                                             reserved_targets, tokens_of, walk, warning)


@pytest.mark.parametrize("url", ["/api/x", "/./api/x", "/x/../api/v1/qd/site", "/%2e/qd/admin", "/%2e%2e/api", "/\\api", "/a/%2e%2e/%2e%2e/ws", "/API/x", "/%61pi/x",
                                 "/%252e/x", "/ws", "/assets/theme.js", "  /api/x  ", "/%E0%A4%A"])
def test_reserved_addresses_resolve_like_a_browser(url):
    assert is_reserved_address(url) is True


@pytest.mark.parametrize("url", ["/", "/about", "/about/../contact", "/apiary", "/x?next=/api", "/x#/qd", "/a/./b", "//api/x", "https://example.com/api", "#", "about", ""])
def test_other_addresses_are_not_reserved(url):
    assert is_reserved_address(url) is False


def test_the_servers_own_mounts_are_added_to_the_floor():
    assert is_reserved_address("/blog", ["blog"]) is True
    assert is_reserved_address("/Blog/x", ["blog"]) is True
    assert is_reserved_address("/blog") is False


def test_first_segment():
    assert first_segment("/About/x") == "about"
    assert first_segment("/") == ""
    assert first_segment("/a/../../b") == "b"
    assert first_segment("about") is None
    assert first_segment("//x") is None
    assert first_segment("/%2") is None
    assert first_segment("/%ff") is None  # not UTF-8: decodeURIComponent throws
    assert first_segment("/%252e%252e/x") is None


def test_reserved_targets_finds_url_links_anywhere():
    doc = {"blocks": [{"settings": {"link": {"type": "url", "url": "/api/x"}, "rows": [{"cta": {"type": "url", "url": "/ok"}}, {"cta": {"type": "url", "url": "/ws"}}]}}]}
    assert reserved_targets(doc) == ["/api/x", "/ws"]
    assert reserved_targets(doc, [], ["ok"]) == ["/api/x", "/ok", "/ws"]


def test_tokens_of_puts_the_scheme_on_top():
    manifest = {"tokens": {"colors": {"primary": "#111", "background": "#fff"}, "radius": 4}, "schemes": [{"id": "dark", "tokens": {"colors": {"primary": "#eee"}, "radius": 8}}]}
    assert tokens_of(manifest, None) == {"colors": {"primary": "#111", "background": "#fff"}, "radius": 4}
    assert tokens_of(manifest, "dark") == {"colors": {"primary": "#eee", "background": "#fff"}, "radius": 8}
    assert tokens_of(manifest, "nope")["radius"] == 4
    assert manifest["tokens"]["radius"] == 4  # the manifest is not changed


def test_keep_site_own_keeps_uploaded_fonts_and_the_palette_colours_still_used():
    nxt = {"palette": [{"id": "a", "value": "#111"}], "fonts": {"body": "x"}}
    site = {"fonts": {"custom": [{"id": "f1"}]}, "palette": [{"id": "a", "value": "#222"}, {"id": "b", "value": "#333"}, {"id": "c", "value": "#444"}]}
    out = keep_site_own(nxt, site, {"a", "c"})
    assert out["keptColours"] == ["c"]
    assert out["tokens"]["fonts"] == {"body": "x", "custom": [{"id": "f1"}]}
    assert [c["id"] for c in out["tokens"]["palette"]] == ["a", "c"]
    assert nxt["palette"] == [{"id": "a", "value": "#111"}]


def test_walk_maps_and_drops_blocks_with_their_children():
    blocks = [{"id": "1", "children": [{"id": "2"}, {"id": "3"}]}, {"id": "4"}, {}]
    kept = walk(blocks, lambda b: None if b.get("id") == "3" else b)
    assert kept == [{"id": "1", "children": [{"id": "2"}]}, {"id": "4"}, {}]


def test_map_menus_binds_the_demo_menus_and_drops_the_missing_ones():
    doc = {"blocks": [{"id": "m1", "type": "menu", "settings": {"menu": "header"}}, {"id": "m2", "type": "menu", "settings": {"menu": "footer"}}, {"id": "t", "type": "text"}]}
    out = map_menus(doc, {"header": "MENU1", "footer": None})
    assert out["dropped"] == 1
    assert out["document"]["blocks"] == [{"id": "m1", "type": "menu", "settings": {"menu": "MENU1"}}, {"id": "t", "type": "text"}]


def test_package_paths_and_their_alt_text_and_remapping():
    doc = {"blocks": [{"id": "i", "type": "image", "settings": {"image": "assets/a.svg", "imageAlt": "A", "items": [{"pic": "assets/b.png"}]},
                       "style": {"desktop": {"backgroundImage": "assets/c.jpg"}}},
                      {"id": "l", "type": "button", "settings": {"link": {"type": "page", "pageId": "about"}, "other": {"type": "page", "pageId": "gone"}}},
                      {"id": "f", "type": "form", "settings": {}}]}
    assert package_paths_of(doc) == {"assets/a.svg": "A", "assets/b.png": None, "assets/c.jpg": None}
    out = remap_document(doc, {"assets/a.svg": "MEDIA1"}, {"about": "PAGE1"}, "FORM1")
    blocks = out["blocks"]
    assert blocks[0]["settings"]["image"] == "MEDIA1" and blocks[0]["settings"]["items"] == [{"pic": ""}] and blocks[0]["style"]["desktop"]["backgroundImage"] == ""
    assert blocks[1]["settings"]["link"] == {"type": "page", "pageId": "PAGE1"} and blocks[1]["settings"]["other"] == {"type": "url", "url": "#"}
    assert blocks[2]["settings"] == {"form": "FORM1"}
    assert doc["blocks"][0]["settings"]["image"] == "assets/a.svg"  # the document is not changed


def test_has_open_form():
    assert has_open_form({"blocks": [{"type": "form", "settings": {}}]}) is True
    assert has_open_form({"blocks": [{"type": "form", "settings": {"form": "F"}}]}) is False
    assert has_open_form({"blocks": [{"type": "section", "children": [{"type": "form"}]}]}) is True


def test_warning_has_a_code_a_message_and_params():
    assert warning("palette_kept", "Kept", {"colours": ["a"]}) == {"code": "palette_kept", "message": "Kept", "params": {"colours": ["a"]}}
    assert warning("x", "y")["params"] == {}
