"""The block-template compile check (plugins/site/qodalis_server_site/block_template.py) against the shared vectors of the site engine
(tests/fixtures/site/site-theme/template-check.json) and the adversarial inputs of the engine's security tests."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "site"))

from qodalis_server_site.block_template import (  # noqa: E402
    compile_template,
    decode_references,
    normalize_url,
    srcset_urls,
)

VECTORS = json.loads((Path(__file__).parent / "fixtures" / "site" / "site-theme" / "template-check.json").read_text(encoding="utf-8"))

FIELDS = [
    {"name": "x", "label": "X", "type": "string"},
    {"name": "body", "label": "Body", "type": "markdown"},
    {"name": "on", "label": "On", "type": "boolean"},
    {"name": "cta", "label": "Link", "type": "link"},
    {"name": "items", "label": "Items", "type": "list", "itemFields": [{"name": "label", "label": "Label", "type": "string"}]},
]


def codes(src: str, container: bool = False, fields=FIELDS):
    r = compile_template(src, fields, container)
    return {e["code"] for e in r["errors"]}


@pytest.mark.parametrize("case", VECTORS, ids=[f"{i:03d}-{c['name']}" for i, c in enumerate(VECTORS)])
def test_vector(case):
    files = case.get("files", [])
    r = compile_template(case["template"], case["fields"], case.get("container", False), lambda p: p in files)
    assert [{"code": e["code"], "line": e["line"]} for e in r["errors"]] == case["errors"]
    assert [w["code"] for w in r["warnings"]] == case["warnings"]
    assert (r["template"] is None) == bool(case["errors"])


def test_vector_count():
    assert len(VECTORS) == 181


# (template, container, code that must be among the errors)
REFUSED = [
    # control blocks only in element content
    ("<div title=\"{{#if x}}\" b='{{/if}}\" onclick=alert(1) '>hi</div>", False, "control_tag_outside_content"),
    ("{{#if x}}<textarea>{{/if}}<img src=x onerror=alert(1)></textarea>", False, "unbalanced_element"),
    ("<div {{#if on}}hidden{{/if}}>x</div>", False, "control_tag_outside_content"),
    ('<div data-{{#if on}}a{{/if}}="1">x</div>', False, "control_tag_outside_content"),
    ('<div class="a"{{#if on}} id="b"{{/if}}>x</div>', False, "control_tag_outside_content"),
    ("<textarea>{{#if on}}a{{/if}}</textarea>", False, "control_tag_outside_content"),
    ("<title>{{#each items}}{{label}}{{/each}}</title>", False, "control_tag_outside_content"),
    ('<a href="{{#if on}}/a{{/if}}">x</a>', False, "control_tag_outside_content"),
    ("<{{#if on}}b{{/if}}>x</div>", False, "control_tag_outside_content"),
    ("{{#if on}}<div>{{else}}<div class=\"b\">{{/if}}x</div>", False, "unbalanced_element"),
    ("<div>{{#if on}}</div><div>{{/if}}</div>", False, "unbalanced_element"),
    ("{{#each items}}<li>{{label}}</ul>{{/each}}", False, "unbalanced_element"),
    ('<a title="{{#if on}}x{{else}}y" class=" {{/if}}">z</a>', False, "control_tag_outside_content"),
    # children and md only in element content
    ("<div title='{{children}}'></div>", True, "html_tag_outside_content"),
    ("<div title={{children}}></div>", True, "template_tag_in_markup"),
    ('<div title="{{md body}}"></div>', False, "html_tag_outside_content"),
    ('<a href="/x/{{md body}}">x</a>', False, "html_tag_outside_content"),
    ("<textarea>{{md body}}</textarea>", False, "html_tag_outside_content"),
    ("<title>{{children}}</title>", True, "html_tag_outside_content"),
    # foreign content
    ("<svg><title><img src=x onerror=alert(1)></title></svg>", False, "forbidden_element"),
    ("<SVG></SVG>", False, "forbidden_element"),
    ("<svg:svg></svg:svg>", False, "forbidden_element"),
    ("<x:svg></x:svg>", False, "forbidden_element"),
    ("<math><mi>x</mi></math>", False, "forbidden_element"),
    ("<MATH></MATH>", False, "forbidden_element"),
    ("<script>alert(1)</script>", False, "forbidden_element"),
    ("<iframe src=/a></iframe>", False, "forbidden_element"),
    # rcdata
    ("<textarea><img src=x onerror=alert(1)></textarea>", False, "rcdata_markup"),
    ("<title><b>x</b></title>", False, "rcdata_markup"),
    ("<textarea><!-- qs:list --></textarea>", False, "rcdata_markup"),
    ("<textarea>a < b</textarea>", False, "rcdata_markup"),
    ("<textarea>a", False, "unclosed_element"),
    # children
    ("<div>{{children}}</div><p>{{children}}</p>", True, "children_repeated"),
    ("{{#if on}}{{children}}{{else}}{{children}}{{/if}}", True, "children_repeated"),
    ("{{children}}" * 2000, True, "children_repeated"),
    ("<ul>{{#if x}}{{children}}{{/if}}</ul>", True, "children_in_restricted_element"),
    ("<li>x</li>", False, "root_needs_parent"),
    ("{{#if x}}<li>a</li>{{else}}<div>b</div>{{/if}}", False, "root_needs_parent"),
    ("<p>{{md body}}</p>", False, "markdown_in_restricted_element"),
    ("<ul>{{md body}}</ul>", False, "markdown_in_restricted_element"),
    # structure
    ("</div><div class=\"x\">y</div><div>", False, "unbalanced_element"),
    ("<select><option>a</select><table>", False, "unbalanced_element"),
    ("<div>" * 70 + "</div>" * 70, False, "template_too_deep"),
    # addresses
    ('<img src="https://x.y/a.png" alt="">', False, "unsafe_url"),
    ('<img srcset="https://x.y/a.png 1x" alt="">', False, "unsafe_url"),
    ('<video poster="https://x.y/a.png"></video>', False, "unsafe_url"),
    ('<a href="x" ping="https://x.y/p">a</a>', False, "forbidden_attribute"),
    ('<audio src="http://x.y/a.mp3"></audio>', False, "unsafe_url"),
    ('<blockquote cite="https://x.y/">a</blockquote>', False, "unsafe_url"),
    ('<img src="//x.y/a.png" alt="">', False, "unsafe_url"),
    ('<a href="//x.y/a">a</a>', False, "unsafe_url"),
    ('<a href="ftp://x.y/a">a</a>', False, "unsafe_url"),
    ('<source src="data:image/png;base64,AAAA">', False, "unsafe_url"),
    ('<a href="data:image/png;base64,AAAA">a</a>', False, "unsafe_url"),
    ('<img src="https://{{x}}/a.png" alt="">', False, "unsafe_url"),
    ('<a href="{{x}}">a</a>', False, "unsafe_url_template"),
    ('<a href="javascript:alert(1)">a</a>', False, "unsafe_url"),
    ('<a href="jav&#x61;script:alert(1)">a</a>', False, "unsafe_url"),
    ('<a href="&#106;avascript:alert(1)">a</a>', False, "unsafe_url"),
    ('<a href="java&Tab;script:alert(1)">a</a>', False, "unsafe_url"),
    ('<a href="javascript&colon;alert(1)">a</a>', False, "unsafe_url"),
    ('<a href="  javascript:alert(1)">a</a>', False, "unsafe_url"),
    ('<a href="&unknownthing;x/y">a</a>', False, "unsafe_url"),
    ('<img srcset="/a.png 1x, javascript:x 2x" alt="">', False, "unsafe_url"),
    ('<img srcset="/a.png 1x,javascript:x 2x" alt="">', False, "unsafe_url"),
    ('<img srcset="/a{{x}}.png 1x" alt="">', False, "unsafe_url_template"),
    ("<a href=\"/a\" target=\"_top\">a</a>", False, "invalid_target"),
    ("<a href=\"/a\" target=\"_BLANK\">a</a>", False, "invalid_target"),
    ("<a href=\"/a\" target=\"{{x}}\">a</a>", False, "invalid_target"),
    ("<a href=\"/a\" target=\"\">a</a>", False, "invalid_target"),
    # attributes
    ("<button form=\"f\">x</button>", False, "forbidden_attribute"),
    ("<button FORMACTION=\"/x\">x</button>", False, "forbidden_attribute"),
    ('<div style="x">a</div>', False, "style_attribute"),
    ('<div onclick="x">a</div>', False, "event_handler_attribute"),
    ('<div data-block-id="1">a</div>', False, "reserved_attribute"),
    ('<div data-qs-x="1">a</div>', False, "reserved_attribute"),
    ('<div foo="1">x</div>', False, "unknown_attribute"),
    ('<div><img src="/a.png" alt="" colspan="2"></div>', False, "unknown_attribute"),
    ('<div><a href="/x" attributionsrc>x</a></div>', False, "unknown_attribute"),
    ('<div title="a < b">x</div>', False, "less_than_in_attribute"),
    ("<div title='a <b'>x</div>", False, "less_than_in_attribute"),
    ('<div title="{{x}} < b">x</div>', False, "less_than_in_attribute"),
    ('<div><a href="/x" referrerpolicy="unsafe-url">x</a></div>', False, "unsafe_attribute_value"),
    ('<div><a href="/x" referrerpolicy="origin">x</a></div>', False, "unsafe_attribute_value"),
    ('<div><img src="/a.png" alt="" crossorigin="use-credentials"></div>', False, "unsafe_attribute_value"),
    # DOM clobbering
    ('<div><img name="getElementById" src="/a.png" alt=""></div>', False, "unknown_attribute"),
    ('<div><button name="cookie">x</button></div>', False, "reserved_dom_name"),
    ('<div id="{{x}}">x</div>', False, "dom_name_needs_prefix"),
    ('<div id="{{x}}-box">x</div>', False, "dom_name_needs_prefix"),
    ('<div id="item{{x}}">x</div>', False, "dom_name_needs_prefix"),
    ('<div id="-{{x}}">x</div>', False, "dom_name_needs_prefix"),
    ('<button name="{{x}}">x</button>', False, "dom_name_needs_prefix"),
    ('<div id="cookie">x</div>', False, "reserved_dom_name"),
    ('<div id="COOKIE">x</div>', False, "reserved_dom_name"),
    ('<div id="qs-menu">x</div>', False, "reserved_dom_name"),
    ('<div id="__x">x</div>', False, "reserved_dom_name"),
    ('<label for="nope">x</label>', False, "id_reference_undefined"),
    # parsing
    ("<p>a < b</p>", False, "bare_less_than"),
    ("<p>{{#if x}}&#{{/if}}60;</p>", False, "entity_split"),
    ("<p>&{{f}}</p>", False, "entity_split"),
    ("<div><!-- x --></div>", False, "template_markup_declaration"),
    ("{{{x}}}", False, "template_raw_output"),
    ("{{x", False, "template_syntax"),
    ("{{#if x}}", False, "template_unbalanced"),
    ('{{asset "assets/../x.svg"}}', False, "template_asset_path"),
    ('{{asset "assets//x.svg"}}', False, "template_asset_path"),
    ('{{asset "/etc/passwd"}}', False, "template_asset_path"),
    ("a\x01b", False, "invalid_character"),
    ("a\ue100b", False, "invalid_character"),
    ("a\ue101b", False, "invalid_character"),
    ("x" * (64 * 1024 + 1), False, "template_too_large"),
    ("é" * (32 * 1024 + 1), False, "template_too_large"),
    ("{{x}}" * 2001, False, "template_too_complex"),
    ("{{#if on}}" * 7 + "{{/if}}" * 7, False, "template_too_deep"),
    ("{{#each items}}" * 4 + "{{/each}}" * 4, False, "template_too_deep"),
    # the engine fails on this name (a function in its plain-object tables); refused here
    ("<constructor></constructor>", False, "forbidden_element"),
]


@pytest.mark.parametrize("src,container,code", REFUSED, ids=[f"{i:03d}" for i in range(len(REFUSED))])
def test_refused(src, container, code):
    assert code in codes(src, container)


ACCEPTED = [
    ('<ul>{{#each items}}<li>{{label}}</li>{{/each}}</ul>{{#if on}}<b>a</b>{{else}}<i>b</i>{{/if}}', False),
    ("<ul>{{#each items}}<li>{{label}}{{/each}}</ul>", False),
    ("<textarea>{{x}}</textarea><title>{{x}}</title>", False),
    ("<div>{{md body}}{{children}}</div>", True),
    ("<textarea>a &lt; b</textarea><title>T</title>", False),
    ('<a href="https://x.y/z">a</a>', False),
    ('<a href="mailto:a@b.c">a</a><a href="tel:+1">a</a>', False),
    ('<img src="data:image/png;base64,AAAA" alt="">', False),
    ('<div><img src="data:image/svg+xml,%3Csvg xmlns=%22http://www.w3.org/2000/svg%22/%3E" alt=""></div>', False),
    ('<a href="/a" target="_self">a</a>', False),
    ('<div title="a &lt; b">x</div>', False),
    ('<div id="item-{{x}}">x</div><div id="item_{{x}}">y</div>', False),
    ('<div id="shop-grid">x</div>', False),
    ("<p>a &lt; b &gt; c > d</p>", False),
    ("<p>a &amp; {{f}}</p>".replace("{{f}}", "{{x}}"), False),
    ('<div itemscope itemtype="https://schema.org/Product"><span itemprop="name">x</span></div>', False),
    ('<div><a href="/x" referrerpolicy="no-referrer">x</a></div>', False),
    ('<div><img src="/a.png" alt="" crossorigin></div>', False),
    ('<a href="/p/{{x}}" class="c {{x}}">a</a>', False),
    ('<a href="{{link cta}}">a</a>', False),
    ('<div>{{#if (eq x "a")}}y{{/if}}</div>', False),
]


@pytest.mark.parametrize("src,container", ACCEPTED, ids=[f"{i:03d}" for i in range(len(ACCEPTED))])
def test_accepted(src, container):
    r = compile_template(src, FIELDS, container)
    assert r["errors"] == []
    assert r["template"] is not None


def test_if_eq_literal_limit_counts_utf16_units():
    fields = [{"name": "tone", "label": "T", "type": "select", "options": []}]
    ok = compile_template('{{#if (eq tone "' + "\U0001F600" * 32 + '")}}{{/if}}', fields)
    assert ok["errors"] == []
    bad = compile_template('{{#if (eq tone "' + "\U0001F600" * 33 + '")}}{{/if}}', fields)
    assert [e["code"] for e in bad["errors"]] == ["template_syntax", "template_unbalanced"]


def test_js_whitespace_not_python_whitespace():
    # \x85 is whitespace for Python's \s but not for JavaScript's; U+FEFF the other way round
    assert "template_syntax" in codes("{{#if\x85on}}{{/if}}")
    assert codes("{{#if\ufeffon}}x{{/if}}") == set()


def test_missing_file_and_assets():
    r = compile_template('<img src="{{asset "assets/x.svg"}}" alt="">', [], False, lambda p: False)
    assert [(e["code"], e["line"]) for e in r["errors"]] == [("missing_file", 1)]
    r = compile_template('<img src="{{asset "assets/x.svg"}}" alt="">', [], False, lambda p: True)
    assert r["errors"] == [] and r["template"]["assets"] == ["assets/x.svg"]


def test_container_warning():
    r = compile_template("<div>x</div>", [], True)
    assert [w["code"] for w in r["warnings"]] == ["children_unused"]


def test_non_string_source():
    assert compile_template(None, [], False)["errors"][0]["code"] == "template_syntax"


def test_decode_helpers():
    assert decode_references("&#x6a;&#106;&Tab;&comma;&unknown;")["unknown"] is True
    assert decode_references("a&unk;/b")["unknownBeforePath"] is True
    assert decode_references("/a&unk;")["unknownBeforePath"] is False
    assert decode_references("&#0;&#xD800;&#1114112;&#" + "9" * 5000 + ";")["value"] == "\ufffd" * 4
    assert normalize_url("\x01 \tjava\nscript:x") == ("javascript:x", False)
    assert srcset_urls("/a.png 1x, /b.png 2x,/c.png") == ["/a.png", "/b.png", "/c.png"]
    assert srcset_urls("a,, b (x,y) 1x, c") == ["a", "b", "c"]


def _timed(src: str) -> float:
    t = time.time()
    compile_template(src, FIELDS, False)
    return time.time() - t


@pytest.mark.parametrize(
    "src",
    [
        '<a href="' + "&x;" * 20000 + '">a</a>',
        '<a href="' + "&#x;&#1;" * 9000 + '">a</a>',
        "<i>a</i>" * 8000,
        "{{#if on}}a{{/if}}" * 300 + "<b>x</b>" * 5000,
        "<textarea>" + "a" * 60000 + "</textarea>",
        "<textarea>" * 6000,
        '<a b="' * 10000,
        '<a href="/{{x}}">' * 3000,
    ],
    ids=["refs", "badrefs", "tags", "blocks", "rcdata", "rcdata-open", "attrs", "urls"],
)
def test_linear_time(src):
    assert _timed(src) < 5
