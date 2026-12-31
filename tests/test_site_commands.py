"""The site commands for sites, the theme, info and stats (Node: site-commands-sites.test.ts): every command's success, validation error, permission
refusal and not-found; targets, paging, ``--yes``.  The server does not render, so a live site cannot be published from here (the build steps are in
test_site_commands_publish_data.py)."""

from __future__ import annotations

import re

import json

from .site_commands_helpers import Env, env, penv  # noqa: F401


def test_info_and_stats_print_the_engine_and_the_counts_as_json_too(env: Env):
    assert "Engine" in env.plain("site info")
    assert env.json("site info --json")["render"] == "client"
    stats = env.json("site stats --json")
    assert stats["sites"] == 1 and stats["pages"] == 2
    assert "Sites" in env.plain("site stats")


def test_the_bare_site_command_lists_the_groups(env: Env):
    plain = env.plain("site")
    for g in ["sites", "pages", "parts", "menus", "media", "forms", "data", "theme", "themes", "publish", "versions", "redirects", "export", "flows", "actions", "automations"]:
        assert g in plain


def test_sites_show_by_id_name_and_address_json_is_what_set_accepts_not_found(env: Env):
    for ref in [env.site["id"], "Demo", "/demo", "demo"]:
        assert "Demo" in env.plain(f"site sites show {ref}"), ref
    shown = env.json("site sites show Demo --json")
    assert shown["id"] == env.site["id"] and shown["name"] == "Demo" and shown["pathPrefix"] == "/demo"
    missing = env.run("site sites show nothing")
    assert missing.exit_code == 1 and re.search(r"site not found: nothing; sites: Demo \([0-9A-Z]{26}\)", missing.plain)
    assert "usage: site sites show <site>" in env.plain("site sites show")


def test_an_ambiguous_name_is_an_error_that_lists_the_candidates(env: Env):
    other = env.make_site("Demo", pathPrefix="/other")
    res = env.run("site sites show Demo")
    assert res.exit_code == 1 and "names more than one site" in res.plain
    assert env.site["id"] in res.plain and other["id"] in res.plain
    assert env.run(f"site sites show {other['id']}").exit_code == 0
    assert other["id"] in env.plain("site sites show /other")


def test_sites_list_paging_by_page_size_and_skip_take_q_json_the_total(env: Env):
    env.make_site("Two", pathPrefix="/two")
    env.make_site("Three", pathPrefix="/three")
    p1 = env.json("site sites list --json --size 2")
    assert [len(p1["items"]), p1["total"]] == [2, 3]
    assert len(env.json("site sites list --json --size 2 --page 2")["items"]) == 1
    assert len(env.json("site sites list --json --take 1 --skip 2")["items"]) == 1
    assert env.json("site sites list --json --q thr")["total"] == 1
    bad = env.run("site sites list --size 500")
    assert bad.exit_code == 1 and "size must be" in bad.plain
    assert "No sites" in env.plain("site sites list --q zzz")


def test_sites_create_from_pairs_and_json_validation_errors(env: Env):
    made = env.run("site sites create Shop path=/shop language=de hosts=shop.example.com indexable=false")
    assert made.exit_code == 0 and 'Site "Shop" created' in made.plain
    shop = env.json("site sites show Shop --json")
    assert shop["pathPrefix"] == "/shop" and shop["language"] == "de" and shop["hosts"] == ["shop.example.com"] and shop["indexable"] is False
    assert 'Site "Blog" created' in env.plain('site sites create Blog --json \'{"pathPrefix":"/blog","title":"The blog"}\'')
    assert env.json("site sites show Blog --json")["title"] == "The blog"
    clash = env.run("site sites create Again path=/shop hosts=shop.example.com")
    assert clash.exit_code == 1 and "already has this address" in clash.plain
    assert 'unknown key "colour"; the keys are: name, title' in env.plain("site sites create X colour=red")
    assert "name is required" in env.plain("site sites create")
    assert "--json is not valid JSON" in env.plain("site sites create X --json {bad")


def test_sites_create_set_rm_are_refused_without_the_permission(penv: Env):
    penv.refused("site sites create Nope", penv.tokens["reader"], "site:admin")
    penv.refused("site sites rm Demo --yes", penv.tokens["reader"], "site:admin")
    assert "Site \"Demo\" deleted" in penv.plain("site sites rm Demo --yes", penv.tokens["root"])
    assert penv.json("site sites list --json", penv.tokens["root"])["total"] == 0
    assert "site not found" in penv.plain("site sites rm Demo --yes", penv.tokens["root"])


def test_sites_set_pairs_a_no_op_the_revision_and_the_permission_of_the_field(penv: Env):
    site = penv.site
    ok = penv.plain('site sites set Demo name="Demo shop" language=de footer-text="Bye"')
    assert 'Site "Demo shop" changed (revision 2)' in ok
    shown = penv.json(f"site sites show {site['id']} --json")
    assert shown["name"] == "Demo shop" and shown["language"] == "de" and shown["footerText"] == "Bye" and shown["revision"] == 2
    assert "No change" in penv.plain(f'site sites set {site["id"]} name="Demo shop"')
    stale = penv.run(f"site sites set {site['id']} name=Other --revision 1")
    assert stale.exit_code == 1 and "changed by someone else" in stale.plain
    assert "nothing to change" in penv.plain(f"site sites set {site['id']}")
    assert "language" in penv.plain(f"site sites set {site['id']} language=!!")
    assert "indexable must be true or false" in penv.plain(f"site sites set {site['id']} indexable=maybe")
    assert "site not found" in penv.plain("site sites set nothing name=x")
    tokens = penv.tokens
    refused = penv.run(f"site sites set {site['id']} hosts=a.example.com --yes", tokens["designer"])
    assert refused.exit_code == 1 and "needs permission site:admin" in refused.plain
    assert penv.run(f"site sites set {site['id']} title=Designed", tokens["designer"]).exit_code == 0
    assert penv.run(f"site sites set {site['id']} hosts=a.example.com --yes", tokens["root"]).exit_code == 0


def test_sites_set_moving_a_live_site_needs_yes(env: Env):
    env.publish_live(env.site["id"], [env.site["homePageId"]])
    guard = env.run(f"site sites set {env.site['id']} path=/moved")
    assert guard.exit_code == 1 and "Would move the live site" in guard.plain
    assert env.json(f"site sites show {env.site['id']} --json")["pathPrefix"] == "/demo"
    moved = env.plain(f"site sites set {env.site['id']} path=/moved --yes")
    assert "changed (revision" in moved
    assert "build and upload it again" in moved


def test_logo_favicon_header_and_menus_are_named_by_file_part_and_menu_names(env: Env):
    from qodalis_server_site.service_base import SYSTEM_CALLER

    header = env.call(env.service.create_part, env.site["id"], {"kind": "header", "name": "Top bar"}, SYSTEM_CALLER)
    menu = env.call(env.service.create_menu, env.site["id"], {"name": "Main", "items": []}, SYSTEM_CALLER)
    assert env.run('site sites set Demo header="Top bar" header-menu=Main').exit_code == 0
    shown = env.json("site sites show Demo --json")
    assert shown["header"] == header["id"] and shown["headerMenuId"] == menu["id"]
    assert env.run("site sites set Demo header=none header-menu=").exit_code == 0
    shown = env.json("site sites show Demo --json")
    assert shown["header"] is None and shown["headerMenuId"] is None
    assert "part not found" in env.plain('site sites set Demo header="Nope"')


def test_sites_rm_needs_yes_and_says_what_it_would_do(env: Env):
    guard = env.run("site sites rm Demo")
    assert guard.exit_code == 1 and 'Would delete the site "Demo" with its 2 page(s)' in guard.plain
    assert env.json("site sites list --json")["total"] == 1
    assert 'Site "Demo" deleted' in env.plain("site sites rm Demo --yes")


def test_check_address_free_taken_invalid(env: Env):
    assert "served" in env.plain("site sites check-address path=/free")
    taken = env.run("site sites check-address path=/demo")
    assert taken.exit_code == 1 and "already has this address" in taken.plain
    assert env.run(f"site sites check-address path=/demo site={env.site['id']}").exit_code == 0
    assert env.json("site sites check-address path=/x --json")["ok"] is True
    assert env.run("site sites check-address path=Bad").exit_code == 1


def test_theme_show_presets_apply_preset_set_validation_permission(penv: Env):
    theme = penv.json("site theme show Demo")
    assert theme
    presets = penv.json("site theme presets --json")
    assert len(presets) > 1
    assert presets[1]["id"] in penv.plain("site theme presets")
    # a round trip: show prints what set accepts
    assert "No change" in penv.plain(f"site theme set Demo --json '{json.dumps(theme)}'")
    assert 'applied to "Demo"' in penv.plain(f"site theme apply-preset Demo {presets[1]['id']}")
    assert penv.json("site theme show Demo") != theme
    assert "preset not found: nope; the presets are" in penv.plain("site theme apply-preset Demo nope")
    bad = penv.run('site theme set Demo --json \'{"colors":1}\'')
    assert bad.exit_code == 1 and "theme is not valid" in bad.plain
    assert "usage: site theme set" in penv.plain("site theme set Demo")
    assert "site not found" in penv.plain("site theme show nothing")
    penv.refused(f"site theme apply-preset Demo {presets[0]['id']}", penv.tokens["reader"], "site:design")


def test_sites_list_is_a_table_with_the_address_and_state_and_the_bare_group_is_the_list(env: Env):
    from .command_helpers import run_command

    other = env.make_site("One", pathPrefix="/one")
    env.publish_live(other["id"], [other["homePageId"]])
    res = run_command(env.client, env.cli, "site sites list", env.tokens.get("root"), output_version=2)
    table = next(o for o in res.body["outputs"] if o["type"] == "table")
    assert len(table["rows"]) == 2
    assert "One" in res.plain and "live" in res.plain
    assert "One" in env.plain("site sites")
    assert "No sites" not in env.plain("site sites list")
