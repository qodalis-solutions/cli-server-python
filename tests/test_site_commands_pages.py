"""The site commands for pages and parts (Node: site-commands-pages.test.ts): success, validation error, permission refusal, not found, the round trips,
``--file``, ``--yes``, targets.  The build steps (publish and unpublish) answer the client-render message here."""

from __future__ import annotations

import json

from qodalis_server_site.service_base import SYSTEM_CALLER

from .site_commands_helpers import Env, doc, env, penv  # noqa: F401


def shell(text: str) -> str:
    return "'" + text.replace("'", "'\\''") + "'"


def test_pages_list_show_by_id_and_site_path_not_found(env: Env):
    about, site = env.about, env.site
    assert "/about" in env.plain("site pages list Demo")
    assert env.json("site pages list Demo --json --size 1 --page 2")["total"] == 2
    assert env.json("site pages list Demo --json --q abo")["total"] == 1
    assert "No pages" in env.plain("site pages list Demo --state published")
    assert "state must be one of" in env.plain("site pages list Demo --state bogus")
    for ref in [about["id"], "Demo:/about", f"{site['id']}:/about", "/demo:about"]:
        assert "About" in env.plain(f"site pages show {ref}"), ref
    shown = env.json("site pages show Demo:/about --json")
    assert shown["id"] == about["id"] and shown["path"] == "/about" and shown["state"] == "draft"
    assert "page not found: /nothing" in env.plain("site pages show Demo:/nothing")
    assert "page not found" in env.plain("site pages show nothing")
    assert "usage: site pages show <page>" in env.plain("site pages show")


def test_pages_create_set_mv_cp_and_validation_errors(env: Env):
    site = env.site
    made = env.plain('site pages create Demo "Company" slug=company seo-title="About the company" in-sitemap=false')
    assert 'Page "Company" created: /company' in made
    company = env.json("site pages show Demo:/company --json")
    assert company["slug"] == "company" and company["inSitemap"] is False and company["seo"]["title"] == "About the company"
    assert "/company/team" in env.plain("site pages create Demo Team parent=Demo:/company")
    assert "another page in this place has this slug" in env.plain("site pages create Demo X slug=company")
    assert 'unknown key "colour"' in env.plain("site pages create Demo X colour=red")
    assert env.run("site pages create Demo X layout=wide-ish").exit_code == 1
    assert "title is required" in env.plain("site pages create Demo")
    assert "page not found" in env.plain("site pages create Demo X parent=Demo:/missing")
    assert "/from-json" in env.plain("site pages create Demo FromJson --json '{\"slug\":\"from-json\",\"layout\":\"default\"}'")
    assert 'Page "The company" saved (revision 2)' in env.plain('site pages set Demo:/company title="The company" seo-description="Who we are"')
    seo = env.json("site pages show Demo:/company --json")["seo"]
    assert seo["title"] == "About the company" and seo["description"] == "Who we are"
    assert "No change" in env.plain('site pages set Demo:/company title="The company"')
    assert "nothing to change" in env.plain("site pages set Demo:/company")
    stale = env.run("site pages set Demo:/company title=Other --revision 1")
    assert stale.exit_code == 1 and "changed by someone else" in stale.plain
    assert "is now at /team" in env.plain("site pages mv Demo:/company/team parent=none position=0")
    assert "cannot be moved into itself" in env.plain("site pages mv Demo:/team parent=Demo:/team")
    assert "site not found" in env.plain("site pages mv Demo:/team parent=nope:/x")
    assert 'Page copied: "Team (copy)"' in env.plain("site pages cp Demo:/team")
    assert "home page cannot be duplicated" in env.plain(f"site pages cp {site['homePageId']}")


def test_pages_mv_keeps_the_parent_when_none_is_given(env: Env):
    env.plain('site pages create Demo Company slug=company')
    env.plain("site pages create Demo Team parent=Demo:/company")
    assert "is now at /company/team" in env.plain("site pages mv Demo:/company/team position=0")


def test_pages_rm_needs_yes_and_lists_the_pages_it_would_delete(env: Env):
    guard = env.run("site pages rm Demo:/about")
    assert guard.exit_code == 1 and "Would delete 1 page(s): /about" in guard.plain
    assert env.svc("get_page", env.about["id"])
    assert "Deleted 1 page" in env.plain("site pages rm Demo:/about --yes")
    assert "page not found" in env.plain("site pages rm Demo:/about --yes")
    assert "usage: site pages rm" in env.plain("site pages rm")


def test_pages_publish_and_unpublish_say_where_to_publish_on_a_server_that_does_not_render(env: Env):
    for line in ["site pages publish Demo:/about", "site pages unpublish Demo:/about --yes"]:
        res = env.run(line)
        assert res.exit_code == 1 and "publish from the Console or with `site-engine publish`" in res.plain
    assert "usage: site pages publish" in env.plain("site pages publish")


def test_pages_unpublish_without_yes_says_what_it_would_do_when_the_server_renders(tmp_path):
    from .site_commands_helpers import make_env

    with make_env(tmp_path) as e:
        e.service.options.render = "server"
        res = e.run("site pages unpublish Demo:/about")
        assert res.exit_code == 1 and "Would take /about off the live site" in res.plain


def test_pages_revisions_list_show_one_restore(env: Env):
    env.run('site pages set Demo:/about title="Second"')
    env.run('site pages set Demo:/about title="Third"')
    assert env.json("site pages revisions Demo:/about --json")["total"] == 3
    assert "Revision" in env.plain("site pages revisions Demo:/about")
    assert env.json("site pages revisions Demo:/about 1")["snapshot"]["title"] == "About"
    assert "revision not found" in env.plain("site pages revisions Demo:/about 99")
    assert "revision must be a whole number" in env.plain("site pages revisions Demo:/about x")
    assert "restored to revision 1 (saved as revision 4)" in env.plain("site pages restore Demo:/about 1")
    assert env.json("site pages show Demo:/about --json")["title"] == "About"
    assert "usage: site pages restore" in env.plain("site pages restore Demo:/about")


def test_page_document_get_set_round_trip_file_invalid_missing_file_and_files_read(penv: Env):
    document = penv.json("site pages doc get Demo:/about")
    assert document["blocks"][0]["settings"]["body"] == "About us"
    penv.put_file("/docs/about.json", json.dumps(document))
    assert "No change" in penv.plain("site pages doc set Demo:/about --file /docs/about.json")
    edited = {**document, "blocks": [{**document["blocks"][0], "settings": {"body": "New text"}}]}
    penv.put_file("/docs/edited.json", json.dumps(edited))
    assert 'Document of "About" saved (revision 2)' in penv.plain("site pages doc set Demo:/about --file /docs/edited.json")
    assert penv.json("site pages doc get Demo:/about")["blocks"][0]["settings"]["body"] == "New text"
    assert "revision 3" in penv.plain(f"site pages doc set Demo:/about --json {shell(json.dumps(doc(('b9', 'Inline'))))}")
    bad = penv.run('site pages doc set Demo:/about --json \'{"version":1,"blocks":[{"id":"x","type":"nope"}]}\'')
    assert bad.exit_code == 1 and "document is not valid" in bad.plain
    assert "file not found: /docs/missing.json" in penv.plain("site pages doc set Demo:/about --file /docs/missing.json")
    penv.put_file("/docs/broken.json", "{nope")
    assert "is not valid JSON" in penv.plain("site pages doc set Demo:/about --file /docs/broken.json")
    assert "give --json or --file, not both" in penv.plain("site pages doc set Demo:/about --file /docs/about.json --json {}")
    assert "usage: site pages doc set" in penv.plain("site pages doc set Demo:/about")
    assert "must be a JSON object" in penv.plain("site pages doc set Demo:/about --json [1]")
    no_files = penv.run("site pages doc set Demo:/about --file /docs/about.json", penv.tokens["editor"])
    assert "missing permission files:read" in no_files.plain
    assert penv.run("site pages doc set Demo:/about --file /docs/about.json", penv.tokens["files"]).exit_code == 0


def test_the_whole_page_round_trip_show_json_then_set_json_changes_nothing(env: Env):
    shown = env.run("site pages show Demo:/about --json").text
    assert "No change" in env.plain(f"site pages set Demo:/about --json {shell(shown)}")
    assert env.json("site pages show Demo:/about --json")["revision"] == 1


def test_page_permission_refusals_name_the_permission(penv: Env):
    reader = penv.tokens["reader"]
    for line in ["site pages create Demo X", "site pages set Demo:/about title=x", "site pages mv Demo:/about position=0", "site pages cp Demo:/about", "site pages rm Demo:/about --yes", "site pages doc set Demo:/about --json {}"]:
        penv.refused(line, reader, "site:edit")
    penv.refused("site pages publish Demo:/about", reader, "site:publish")
    assert penv.run("site pages list Demo", reader).exit_code == 0


def test_parts_create_each_kind_list_show_set_cp_usage_rm_errors(penv: Env):
    assert 'Part "Top bar" (header) created' in penv.plain('site parts create Demo header "Top bar"')
    assert penv.run('site parts create Demo shared Signup --json \'{"version":1,"blocks":[]}\'').exit_code == 0
    assert "usage: site parts create" in penv.plain("site parts create Demo footer")
    assert "kind is required" in penv.plain("site parts create Demo gadget X")
    assert "exists already" in penv.plain("site parts create Demo shared Signup")
    assert [p["name"] for p in penv.json("site parts list Demo --json --kind shared")["items"]] == ["Signup"]
    assert "Top bar (header)" in penv.plain('site parts show Demo:"Top bar"')
    assert "part not found: Nothing" in penv.plain("site parts show Demo:Nothing")
    assert 'Part "Signup box" saved (revision 2)' in penv.plain('site parts set Demo:Signup name="Signup box"')
    assert "No change" in penv.plain('site parts set Demo:"Signup box" name="Signup box"')
    assert "nothing to change" in penv.plain('site parts set Demo:"Signup box"')
    assert "changed by someone else" in penv.plain('site parts set Demo:"Signup box" name=x --revision 1')
    assert 'Part copied: "Signup box (copy)"' in penv.plain('site parts cp Demo:"Signup box"')
    assert "used by: nothing" in penv.plain('site parts usage Demo:"Signup box"')
    guard = penv.run('site parts rm Demo:"Signup box (copy)"')
    assert guard.exit_code == 1 and "Would delete 1 part" in guard.plain
    assert "Deleted 1 part" in penv.plain('site parts rm Demo:"Signup box (copy)" --yes')
    assert "part not found" in penv.plain('site parts rm Demo:"Signup box (copy)" --yes')
    editor = penv.tokens["editor"]
    assert "site:design" in penv.run("site parts create Demo footer Foot", editor).plain
    assert penv.run("site parts create Demo snippet Snip", editor).exit_code == 0
    assert penv.run("site parts rm Demo:Snip --yes", editor).exit_code == 0


def test_an_ambiguous_part_name_lists_the_candidates_and_usage_of_a_used_part(env: Env):
    sid = env.site["id"]
    env.call(env.service.create_part, sid, {"kind": "snippet", "name": "Box"}, SYSTEM_CALLER)
    env.call(env.service.create_part, sid, {"kind": "shared", "name": "Box"}, SYSTEM_CALLER)
    res = env.run("site parts show Demo:Box")
    assert res.exit_code == 1 and ("names more than one part of Demo: Box (snippet" in res.plain or "names more than one part of Demo: Box (shared" in res.plain)
    header = env.call(env.service.create_part, sid, {"kind": "header", "name": "Top"}, SYSTEM_CALLER)
    env.call(env.service.update_site, sid, {"header": header["id"]}, SYSTEM_CALLER)
    assert "site header" in env.plain("site parts usage Demo:Top")
    assert "in use" in env.plain("site parts rm Demo:Top --yes")


def test_part_document_and_the_whole_part_round_trip(env: Env):
    sid = env.site["id"]
    env.call(env.service.create_part, sid, {"kind": "shared", "name": "Signup", "document": doc(("s1", "Sign up now"))}, SYSTEM_CALLER)
    document = env.json("site parts doc get Demo:Signup")
    env.put_file("/docs/part.json", json.dumps(document))
    assert "No change" in env.plain("site parts doc set Demo:Signup --file /docs/part.json")
    edited = {**document, "blocks": [{**document["blocks"][0], "settings": {"body": "Join us"}}]}
    assert "saved (revision 2)" in env.plain(f"site parts doc set Demo:Signup --json {shell(json.dumps(edited))}")
    assert "document is not valid" in env.plain('site parts doc set Demo:Signup --json \'{"version":1,"blocks":[{"id":"x","type":"nope"}]}\'')
    shown = env.run("site parts show Demo:Signup --json").text
    assert "No change" in env.plain(f"site parts set Demo:Signup --json {shell(shown)}")
    assert "part not found" in env.plain("site parts doc get Demo:Nothing")
    assert "usage: site parts doc set" in env.plain("site parts doc set Demo:Signup")
