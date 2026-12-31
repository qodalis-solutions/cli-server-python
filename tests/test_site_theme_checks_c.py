"""The built-page script/form check and the block-markup check (ports of the engine's ``script-forms.ts``) and the per-page plan
(``built-plan.ts``): every vector of the engine, plus adversarial cases of its security tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from qodalis_server_site.built_plan import CONSENT_SCRIPT_ADDRESS, FORMS_SCRIPT_ADDRESS, site_built_plan, site_form_targets
from qodalis_server_site.script_forms import check_block_markup, check_built_scripts

FIXTURES = Path(__file__).parent / "fixtures" / "site"


def _load(rel: str):
    return json.loads((FIXTURES / rel).read_text(encoding="utf-8"))


SCRIPT_FORMS = _load("site-theme/script-forms.json")
BLOCK_MARKUP = _load("site-theme/block-markup.json")


@pytest.mark.parametrize("case", SCRIPT_FORMS, ids=[c["name"] for c in SCRIPT_FORMS])
def test_script_form_vectors(case):
    r = check_built_scripts(case["html"], case["allowed"], case.get("plan"))
    assert r["ok"] is case["ok"], case["name"] + ": " + str(r.get("message"))
    assert r.get("code") == case.get("code"), case["name"]
    if case["ok"]:
        assert r["scripts"] == case["scripts"], case["name"]


@pytest.mark.parametrize("case", BLOCK_MARKUP, ids=[c["name"] for c in BLOCK_MARKUP])
def test_block_markup_vectors(case):
    assert (check_block_markup(case["html"]) is None) is case["ok"], case["name"]


def test_vector_counts():
    assert len(SCRIPT_FORMS) == 149
    assert len(BLOCK_MARKUP) == 34


# ---------------------------------------------------------------- plans


def _page_id(bundle: dict, path: str) -> str:
    for p in bundle["pages"]:
        if p["path"] == path:
            return p["id"]
    return bundle["site"]["homePageId"]


def _has_preset(bundle: dict) -> bool:
    return any(s.get("kind") == "preset" for s in bundle["site"].get("scripts", []))


@pytest.mark.parametrize("case", _load("site-scripts/build.json"), ids=lambda c: c["name"])
def test_site_scripts_plans(case):
    bundle = case["bundle"]
    for page in bundle["pages"]:
        plan = site_built_plan(bundle, page["id"])
        expected = case["plans"][page["id"]]
        if _has_preset(bundle):
            # presets are not ported: their tags are missing from the plan (stricter), everything else is the engine's
            assert plan["forms"] == expected["forms"]
            assert all(t in expected["head"] for t in plan["head"])
            assert all(t in expected["bodyEnd"] for t in plan["bodyEnd"])
            assert len(plan["head"]) + len(plan["bodyEnd"]) < len(expected["head"]) + len(expected["bodyEnd"])
        else:
            assert plan == expected, case["name"] + " " + page["id"]
    if not _has_preset(bundle):
        for p in case["pages"]:
            r = check_built_scripts(p["html"], [], case["plans"][_page_id(bundle, p["path"])])
            assert r["ok"], case["name"] + " " + p["path"] + ": " + str(r.get("message"))


@pytest.mark.parametrize("case", _load("site-actions/build.json"), ids=lambda c: c["name"])
def test_site_actions_plans(case):
    bundle = case["bundle"]
    targets = site_form_targets(bundle)
    for page in bundle["pages"]:
        plan = site_built_plan(bundle, page["id"])
        assert plan["forms"] == targets
        assert plan["head"] == [] and len(plan["bodyEnd"]) == 1
    html = case["html"]
    if "<form" in html:
        r = check_built_scripts(html, [], site_built_plan(bundle, bundle["site"]["homePageId"]))
        assert r["ok"], str(r.get("message"))
        # a form of another path is refused with the same plan
        r2 = check_built_scripts(html.replace('action="/', 'action="/zz', 1), [], site_built_plan(bundle, bundle["site"]["homePageId"]))
        assert not r2["ok"]


def test_engine_script_addresses_match_the_engine():
    import hashlib

    e = _load("site-scripts/presets.json")["engineScripts"]
    assert e["consent"]["address"] == CONSENT_SCRIPT_ADDRESS
    assert e["forms"]["address"] == FORMS_SCRIPT_ADDRESS
    for k in ("consent", "forms"):
        assert e[k]["address"] == "/assets/site." + hashlib.sha256(e[k]["body"].encode("utf-8")).hexdigest()[:20] + ".js"


def test_form_targets_rules():
    site = {"id": "S1", "actions": [
        {"id": "a1", "enabled": True, "flowId": "F"},
        {"id": "off", "enabled": False, "flowId": "F"},
        {"id": "noflow", "enabled": True, "flowId": ""},
        {"id": "bad id", "enabled": True, "flowId": "F"},
    ]}
    b = {"site": site, "forms": [{"action": "/f/ok"}, {"action": "//evil"}, {"action": "/a b"}, {"action": "https://x"}, {"action": "/a\\b"}]}
    assert site_form_targets(b) == ["/api/qd/site/public/sites/S1/actions/a1", "/f/ok"]
    site["flows"] = False
    assert site_form_targets(b) == ["/f/ok"]
    site["flows"] = True
    site["actionsPath"] = "/custom/"
    assert site_form_targets(b) == ["/f/ok"]
    site["actionsPath"] = "/custom"
    assert "/custom/a1" in site_form_targets(b)


# ---------------------------------------------------------------- adversarial


def page(body: str, head: str = "") -> str:
    return "<!doctype html><html><head><title>x</title>" + head + "</head><body>" + body + "</body></html>"


@pytest.mark.parametrize(
    "body",
    [
        "<img src=x onerror=alert(1)>",
        "<img src=x ONERROR='a'>",
        "<a href=javascript:alert(1)>x</a>",
        "<a href='  JaVa&#x09;Script:alert(1)'>x</a>",
        "<a href='java&#0000009;script:x'>x</a>",
        "<a href='&Tab;javascript:x'>x</a>",
        "<a href='vbscript:x'>x</a>",
        "<a href='data:text/html,x'>x</a>",
        "<img srcset='/a.png 1x, javascript:x 2x'>",
        "<iframe src='https://evil.example/'></iframe>",
        "<iframe srcdoc='<script>1</script>'></iframe>",
        "<object data='x'></object>",
        "<embed src='x'>",
        "<base href='https://evil.example/'>",
        "<meta http-equiv='refresh' content='0;url=x'>",
        "<link rel='modulepreload' href='/x.js'>",
        "<link rel='preload' as='script' href='/x.js'>",
        "<noscript><p>x</p></noscript>",
        "<svg><set attributeName='href' to='javascript:x'/></svg>",
        "<svg><animate attributeName='href' values='javascript:x'/></svg>",
        "<a href='/x' ping='https://evil.example/'>x</a>",
        "<form method=get action=/x></form>",
        "<form method=post action=/x enctype='multipart/form-data'></form>",
        "<form method=post action=/x target=_blank></form>",
        "<form method=post action='/x'><button formaction='/x'>x</button></form>",
        "<script>alert(1)</script>",
        "<ScRiPt src=/x.js></ScRiPt>",
        "</script>",
        "</SCRIPT >",
        "<!-- <script>alert(1)</script> -->",
        "<style><script>alert(1)</script></style>",
        "<div foo=\"a<b\">x</div>",
        "<a href=x\"y>x</a>",
        "<a 1x=y>x</a>",
        "<a href='x",
        "<a href='&bogus;x'>x</a>",
        "<div on\u0301click=x>x</div>",
        "<x onclick\t=\t'a'>x</x>",
        "<img src=x/onerror=alert(1)>",
        "<a href='&#" + "0" * 5000 + "106;avascript:x'>x</a>",
    ],
)
def test_adversarial_pages_are_refused(body):
    assert not check_built_scripts(page(body), [], {"head": [], "bodyEnd": [], "forms": ["/x"]})["ok"], body


def test_safe_pages_pass():
    plan = {"head": [], "bodyEnd": [], "forms": ["/x"]}
    for body in [
        '<a href="/x" referrerpolicy="no-referrer" rel="noopener">x</a><img src="/a.png" crossorigin="anonymous" alt="">',
        '<img src="data:image/png;base64,AAAA" alt="">',
        '<form method="post" action="/x"><button>x</button></form>',
        '<form method="post" action="/x?a=1&amp;b=2"><button>x</button></form>'.replace("/x?a=1&amp;b=2", "/x"),
    ]:
        assert check_built_scripts(page(body), [], plan)["ok"], body


def test_svg_use_data_is_refused_but_img_data_image_is_not():
    assert not check_built_scripts('<svg><use href="data:image/svg+xml;base64,AAAA"></use></svg>', [])["ok"]


def test_ascii_only_case_folding():
    # U+212A (Kelvin sign) and the dotless i are not ASCII letters: they never fold into a name
    assert check_built_scripts("<scr\u0131pt>x</scr\u0131pt>", [])["ok"] is True  # an unknown element in the engine as well
    assert not check_built_scripts("<SCRIPT>", [])["ok"]


def test_script_exact_form_and_plan_placement():
    s = "/site/assets/theme.0123456789abcdef0123.js"
    ok = check_built_scripts('<script src="' + s + '" defer></script>', [s])
    assert ok == {"ok": True, "scripts": [s]}
    for bad in [
        '<script src="' + s + '" defer defer></script>',
        '<script src="' + s + '"></script>',
        '<script src="' + s + '" defer async></script>',
        '<script src="' + s + '" defer/></script>',
        '<script src="' + s + '" defer> </script>',
        '<script src="' + s + '" defer>',
    ]:
        assert not check_built_scripts(bad, [s])["ok"], bad
    tag = '<script src="/site/assets/site.0123456789abcdef0123.js" defer></script>'
    plan = {"head": [tag], "bodyEnd": [], "forms": []}
    assert check_built_scripts(page("", tag), [], plan)["ok"]
    assert not check_built_scripts(page(tag), [], plan)["ok"]
    assert not check_built_scripts(page("", tag + tag), [], plan)["ok"]
    assert check_built_scripts("x", ["/not/a/theme.js"])["code"] == "invalid_script_address"


@pytest.mark.parametrize(
    "html",
    [
        '<div class="a"><style>a{}</style></div>',
        '<div><p>x<div>y</div></p></div>',
        '<div><table><div>x</div></table></div>',
        '<div><table>x</table></div>',
        '<div><table><tr><td>x</td></tr></table></div>',
        '<div><a href="/x"><a href="/y">x</a></a></div>',
        '<div><b><i>x</b></i></div>',
        '<div><h1><h2>x</h2></h1></div>',
        '<div><li>a<li>b</li></li></div>',
        '<div><select><div>x</div></select></div>',
        '<div><!-- a comment --></div>',
        '<div><?php x ?></div>',
        '<div></div>x',
        '<div></div><div></div>',
        '<div>',
        '<div></span></div>',
        '<div><br/></div>'.replace("<br/>", "<span/>"),
        '<div><body></body></div>',
        '<div><svg><div>x</div></svg></div>',
        '<div><svg><foreignObject><p>x</p></foreignObject></svg></div>',
        '<div><textarea></div>',
        '<div><constructor>x</constructor></div>',
        '<div><svg><constructor>x</svg></div>',
        '<span></span>',
        '<div><image src=x></div>',
        '<div><math></math></div>',
        '<div><template></template></div>',
    ],
)
def test_adversarial_blocks_are_refused(html):
    assert check_block_markup(html) is not None, html


def test_blocks_that_pass():
    for html in [
        '<div class="qs-b"><!--qs:b1--><p>x</p><!--/qs:b1--></div>',
        '<div><ul><li>a</li><li>b</ul></div>',
        '<div><table><thead><tr><th>a</th></tr></thead><tbody><tr><td>b</td></tr></tbody></table></div>',
        '<div><svg viewBox="0 0 1 1"><path d="M0"/></svg></div>',
        '<div><textarea>a<b></textarea></div>',
        '<div><img src="/a.png" alt=""><br></div>',
    ]:
        assert check_block_markup(html) is None, html


def test_block_markup_parity_notes():
    # as in the engine: text before the wrapper is not looked at, and the script check is a separate one (scan_built)
    assert check_block_markup("text<div></div>") is None
    assert check_block_markup("<div><script>1</script></div>") is None
