"""The engine's vectors of the site scripts (``tests/fixtures/site/site-scripts``): validation, presets with the files they write, and what a build writes.
The server decides with these functions what it accepts, so every vector must agree with the engine."""

import hashlib
import json
from pathlib import Path

import pytest

from qodalis_server_site.built_plan import site_built_plan
from qodalis_server_site.documents import load_catalog
from qodalis_server_site.site_texts import UNSET
from qodalis_server_site.site_scripts import (
    engine_scripts, fill_preset_template, preset_hosts, render_preset, script_hosts_of, site_script_bodies, site_script_files, site_script_presets,
    validate_site_scripts,
)

FIXTURES = Path(__file__).parent / "fixtures" / "site" / "site-scripts"


def load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


VALIDATION = load("validation.json")
PRESETS = load("presets.json")
BUILD = load("build.json")


@pytest.mark.parametrize("case", VALIDATION, ids=[c["name"] for c in VALIDATION])
def test_validation_vector(case):
    errors = validate_site_scripts(case.get("scripts", UNSET), case.get("pageIds"))
    assert [{"path": e["path"], "code": e["code"]} for e in errors] == case["errors"]
    assert all(isinstance(e["message"], str) and e["message"] for e in errors)


def test_validation_of_an_absent_list_is_valid_and_null_is_not():
    assert validate_site_scripts() == []
    assert [e["code"] for e in validate_site_scripts(None)] == ["invalid_type"]


def test_the_catalogue_and_the_engine_files_are_the_engines():
    assert site_script_presets() == PRESETS["presets"]
    assert engine_scripts() == PRESETS["engineScripts"]
    assert load_catalog()["siteScriptPresets"] == PRESETS["presets"]
    for e in engine_scripts().values():
        assert e["sha256"] == hashlib.sha256(e["body"].encode("utf-8")).hexdigest()
        assert e["address"] == f"/assets/site.{e['sha256'][:20]}.js"


@pytest.mark.parametrize("case", PRESETS["cases"], ids=[c["id"] for c in PRESETS["cases"]])
def test_every_preset_writes_what_the_engine_writes(case):
    assert render_preset(case["id"], case["values"]) == case["parts"]
    assert preset_hosts(case["id"], case["values"]) == case["hosts"]


@pytest.mark.parametrize("case", PRESETS["files"], ids=[c["name"] for c in PRESETS["files"]])
def test_the_files_of_a_list_of_scripts(case):
    files = site_script_files({"scripts": case["scripts"]})
    assert [{"address": f["address"], "sha256": hashlib.sha256(f["body"].encode("utf-8")).hexdigest(), "entryId": f["entryId"]} for f in files] == case["files"]


@pytest.mark.parametrize("case", BUILD, ids=[c["name"] for c in BUILD])
def test_what_a_build_writes(case):
    bundle = case["bundle"]
    scripts = bundle["site"].get("scripts") or []
    assert sorted(script_hosts_of(scripts)) == case["scriptHosts"]
    # the build's files are the entries' files and the consent file (the forms file only on a page with an action button)
    engine = {e["address"] for e in engine_scripts().values()}
    built = sorted(({"path": f["address"], "sha256": hashlib.sha256(f["body"].encode("utf-8")).hexdigest()} for f in site_script_files(bundle["site"])), key=lambda f: f["path"])
    assert built == sorted(case["scriptFiles"], key=lambda f: f["path"])
    bodies = site_script_bodies(scripts)
    for f in built:
        assert hashlib.sha256(bodies[f["path"]].encode("utf-8")).hexdigest() == f["sha256"]
    assert engine <= set(bodies)
    for page_id, plan in case["plans"].items():
        assert site_built_plan(bundle, page_id) == plan
    # the tags of the plan are in the page the engine built for it
    html = {p["path"]: p["html"] for p in case["pages"]}
    for page in bundle["pages"]:
        for tag in (case["plans"][page["id"]]["head"] + case["plans"][page["id"]]["bodyEnd"][1:]):  # the forms tag only with an action button
            if html.get(page["path"]) is not None:
                assert tag in html[page["path"]], (page["id"], tag)


def test_the_template_rule_is_one_pass():
    assert fill_preset_template("a{{x}}b{{y}}{{x}}", {"x": "{{y}}", "y": "Q"}) == "a{{y}}bQ{{y}}"
    assert fill_preset_template("{{missing}}", {}) == ""
    assert fill_preset_template("{{ x }}", {"x": "1"}) == "{{ x }}"


def test_the_host_of_an_address_is_what_a_url_object_says_and_only_for_https():
    from qodalis_server_site.site_scripts import https_host

    assert https_host("https://Cdn.Example.com/x.js") == "cdn.example.com"
    assert https_host("https://a.example.com:443/x") == "a.example.com"
    assert https_host("https://a.example.com:8443/x") == "a.example.com:8443"
    assert https_host("https://a.example.com:99999/x") is None
    assert https_host("http://a.example.com/x") is None
    assert https_host(None) is None and https_host("not an address") is None


def test_the_hosts_of_the_scripts_count_only_the_scripts_that_are_on():
    external = {"id": "e", "name": "E", "kind": "external", "src": "https://cdn.example.com/a.js", "enabled": True, "placement": "head", "pages": "all", "consent": "none"}
    preset = {"id": "p", "name": "P", "kind": "preset", "preset": "matomo", "values": {"url": "https://stats.example.com/", "siteId": "1"}, "enabled": True, "placement": "head",
              "pages": "all", "consent": "none"}
    assert script_hosts_of([external, preset]) == {"cdn.example.com", "stats.example.com"}
    assert script_hosts_of([{**external, "enabled": False}, {**preset, "enabled": False}]) == set()
    assert script_hosts_of([{**preset, "preset": "umami", "values": {"websiteId": "9f3b1c2e-1a2b-4c3d-8e9f-0a1b2c3d4e5f"}}]) == {"cloud.umami.is"}
    assert script_hosts_of(None) == set()


def test_the_identity_of_a_script_ignores_its_label_id_and_switch_and_nothing_else():
    from qodalis_server_site.site_scripts import enabled_script_ids, script_identity, script_summary

    base = {"id": "a", "name": "A", "kind": "external", "src": "https://cdn.example.com/a.js", "enabled": True, "placement": "head", "pages": "all", "consent": "none"}
    ident = script_identity(base)
    assert len(ident) == 20 and script_identity({**base, "id": "b", "name": "B", "enabled": False}) == ident
    for change in ({"src": "https://cdn.example.com/b.js"}, {"placement": "bodyEnd"}, {"consent": "analytics"}, {"pages": {"only": ["P"]}}, {"attributes": {"defer": True}}):
        assert script_identity({**base, **change}) != ident
    assert enabled_script_ids([base, {**base, "id": "c", "src": "https://cdn.example.com/c.js", "enabled": False}]) == [ident]
    summary = script_summary({"id": "c", "name": "C", "kind": "code", "code": "secret()", "enabled": True, "placement": "head", "pages": "all", "consent": "none"})
    assert "secret" not in json.dumps(summary) and len(summary["hash"]) == 16 and summary["kind"] == "code"


def test_a_trusted_theme_is_a_bundled_one_or_one_marked_trusted():
    from qodalis_server_site.model import is_trusted_theme

    assert is_trusted_theme({"source": "bundled"}) and is_trusted_theme({"source": "store", "trust": {"trusted": True}})
    assert not any(is_trusted_theme(t) for t in (None, {}, {"source": "upload"}, {"source": "store"}, {"source": "store", "trust": {"trusted": False}}, {"source": "upload", "trust": {}}))
