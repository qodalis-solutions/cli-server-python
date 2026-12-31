"""The site commands for menus, media and forms (Node: site-commands-content.test.ts): success, validation error, permission refusal, not found, the round
trips, ``--yes``, targets."""

from __future__ import annotations

import json
import re

from qodalis_server_site.service_base import SYSTEM_CALLER

from .site_commands_helpers import Env, env, penv  # noqa: F401
from .site_helpers import PNG

FIELDS = [{"name": "email", "label": "Email", "type": "email", "required": True}, {"name": "message", "label": "Message", "type": "textarea"}]


def shell(text: str) -> str:
    return "'" + text.replace("'", "'\\''") + "'"


def test_menus_create_with_items_list_show_set_items_round_trips_rm(env: Env):
    items = [{"label": "About", "link": {"type": "page", "pageId": env.about["id"]}},
             {"label": "Docs", "link": {"type": "url", "url": "https://example.com/docs"}, "children": [{"label": "API", "link": {"type": "url", "url": "/api"}}]}]
    assert 'Menu "Main" created' in env.plain(f"site menus create Demo Main --json {shell(json.dumps(items))}")
    assert env.json("site menus list Demo --json")["total"] == 1
    assert "Main" in env.plain("site menus list Demo")
    menu = env.json("site menus show Demo:Main --json")
    assert len(menu["items"]) == 2
    assert "3 item(s)" in env.plain("site menus show Demo:Main")
    assert "No change" in env.plain(f"site menus set Demo:Main --json {shell(json.dumps(menu))}")
    assert "No change" in env.plain(f"site menus items set Demo:Main --json {shell(env.run('site menus items get Demo:Main').text)}")
    assert 'Menu "Main menu" saved' in env.plain('site menus set Demo:Main name="Main menu"')
    assert "has 1 item" in env.plain('site menus items set Demo:"Main menu" --json \'[{"label":"Home","link":{"type":"url","url":"/"}}]\'')
    assert "URL must be http" in env.plain('site menus items set Demo:"Main menu" --json \'[{"label":"x","link":{"type":"url","url":"javascript:1"}}]\'')
    assert "must be a JSON list" in env.plain('site menus items set Demo:"Main menu" --json {}')
    assert "usage: site menus items set" in env.plain('site menus items set Demo:"Main menu"')
    assert "nothing to change" in env.plain('site menus set Demo:"Main menu"')
    assert "usage: site menus create" in env.plain("site menus create Demo")
    assert "menu not found: Nothing" in env.plain("site menus show Demo:Nothing")
    guard = env.run('site menus rm Demo:"Main menu"')
    assert guard.exit_code == 1 and 'Would delete the menu "Main menu"' in guard.plain
    assert 'Menu "Main menu" deleted' in env.plain('site menus rm Demo:"Main menu" --yes')
    assert "menu not found" in env.plain('site menus rm Demo:"Main menu" --yes')


def test_a_menu_the_site_uses_is_refused_for_deletion_and_the_permissions(penv: Env):
    penv.call(penv.service.create_menu, penv.site["id"], {"name": "Head", "items": []}, SYSTEM_CALLER)
    penv.run("site sites set Demo header-menu=Head")
    assert "in use" in penv.plain("site menus rm Demo:Head --yes")
    reader, editor = penv.tokens["reader"], penv.tokens["editor"]
    for line in ["site menus create Demo X", "site menus set Demo:Head name=Y"]:
        penv.refused(line, reader, "site:edit")
    assert "missing permission site:design" in penv.plain("site menus set Demo:Head name=Y", editor)
    assert penv.run("site menus show Demo:Head", reader).exit_code == 0


def test_media_link_list_show_set_alt_usage_rm_validation_not_found(env: Env):
    env.put_file("/pics/logo.png", PNG)
    assert "Linked: /pics/logo.png" in env.plain('site media link Demo /pics/logo.png alt="Shop logo" width=1 height=1')
    assert "Already linked" in env.plain("site media link Demo /pics/logo.png")
    assert env.json("site media list Demo --json")["total"] == 1
    assert env.json("site media list Demo --q shop --json")["total"] == 1
    assert "No files linked" in env.plain("site media list Demo --q nothing")
    shown = env.json("site media show Demo:/pics/logo.png --json")
    assert shown["path"] == "/pics/logo.png" and shown["alt"] == "Shop logo" and shown["mime"] == "image/png"
    assert "Shop logo" in env.plain("site media show Demo:logo.png")
    assert "Alt text of /pics/logo.png saved" in env.plain('site media set Demo:logo.png alt="New alt"')
    assert "No change" in env.plain('site media set Demo:logo.png alt="New alt"')
    assert "alt is required for images" in env.plain("site media set Demo:logo.png alt=")
    assert "nothing to change" in env.plain("site media set Demo:logo.png")
    assert "used by: nothing" in env.plain("site media usage Demo:logo.png")
    assert env.run("site media link Demo /pics/logo.png").exit_code == 0
    missing = env.plain("site media link Demo /pics/missing.png alt=x").lower()
    assert "does not exist" in missing or "not found" in missing
    assert "absolute path" in env.plain("site media link Demo pics/logo.png alt=x")
    assert "usage: site media link" in env.plain("site media link Demo")
    env.put_file("/pics/other.png", PNG)
    assert "alt is required for images" in env.plain("site media link Demo /pics/other.png")
    assert "file not found" in env.plain("site media show Demo:/pics/none.png")
    env.run("site sites set Demo logo=/pics/logo.png")
    assert "site logoMediaId" in env.plain("site media usage Demo:logo.png")
    assert "in use" in env.plain("site media rm Demo:logo.png --yes")
    env.run("site sites set Demo logo=none")
    guard = env.run("site media rm Demo:logo.png")
    assert guard.exit_code == 1 and "Would unlink 1 file(s)" in guard.plain
    assert "Unlinked 1 file" in env.plain("site media rm Demo:logo.png --yes")
    assert env.svc("list_media", env.site["id"], {})["total"] == 0


def test_media_permissions_link_needs_edit_and_files_read(penv: Env):
    penv.put_file("/pics/logo.png", PNG)
    t = penv.tokens
    penv.refused("site media link Demo /pics/logo.png alt=x", t["reader"], "site:edit")
    assert "missing permission files:read" in penv.plain("site media link Demo /pics/logo.png alt=x", t["editor"])
    assert "Linked" in penv.plain("site media link Demo /pics/logo.png alt=x", t["files"])
    assert penv.run("site media list Demo", t["reader"]).exit_code == 0
    penv.refused("site media rm Demo:logo.png --yes", t["reader"], "site:edit")


def test_forms_create_list_show_set_pairs_round_trip_rm_validation(env: Env):
    assert "with 2 field" in env.plain(f"site forms create Demo Contact --json {shell(json.dumps(FIELDS))}")
    env.put_file("/forms/news.json", json.dumps({"name": "Newsletter", "fields": [{"name": "email", "label": "Email", "type": "email"}], "submitLabel": "Join"}))
    assert 'Form "Newsletter" created' in env.plain("site forms create Demo --file /forms/news.json")
    assert env.json("site forms list Demo --json")["total"] == 2
    assert "Contact" in env.plain("site forms list Demo")
    form = env.json("site forms show Demo:Contact --json")
    assert form["name"] == "Contact" and form["submitLabel"] == "Send"
    assert "email" in env.plain("site forms show Demo:Contact")
    assert "No change" in env.plain(f"site forms set Demo:Contact --json {shell(json.dumps(form))}")
    assert 'Form "Contact" saved' in env.plain("site forms set Demo:Contact submit-label=Go notify=true retention-days=30 public-fields=message")
    got = env.json("site forms show Demo:Contact --json")
    assert got["submitLabel"] == "Go" and got["notify"] is True and got["retentionDays"] == 30 and got["publicFields"] == ["message"]
    assert "No change" in env.plain("site forms set Demo:Contact submit-label=Go")
    assert "nothing to change" in env.plain("site forms set Demo:Contact")
    assert 'unknown key "colour"; the keys are: name, submit-label' in env.plain("site forms set Demo:Contact colour=red")
    assert "notify must be true or false" in env.plain("site forms set Demo:Contact notify=maybe")
    assert "whole number" in env.plain("site forms set Demo:Contact retention-days=x")
    assert "fields[0].name" in env.plain('site forms create Demo Broken --json \'[{"name":"A b","label":"x","type":"text"}]\'')
    assert "fields" in env.plain("site forms create Demo NoFields")
    # an unknown form names the forms of the site
    assert re.search(r"form not found: Nothing; forms of Demo: Contact \([0-9A-Z]{26}\), Newsletter \([0-9A-Z]{26}\)", env.plain("site forms show Demo:Nothing"))
    guard = env.run("site forms rm Demo:Newsletter")
    assert guard.exit_code == 1 and 'Would delete the form "Newsletter" with its 0 submission' in guard.plain
    assert 'Form "Newsletter" deleted' in env.plain("site forms rm Demo:Newsletter --yes")


def test_forms_submissions_list_show_mark_rm_export_permission_not_found_yes(penv: Env):
    env = penv
    env.run(f"site forms create Demo Contact --json {shell(json.dumps(FIELDS))}")
    form = env.json("site forms show Demo:Contact --json")
    for email in ["a@x.io", "b@x.io"]:
        env.call(env.service.submit_form, form["id"], {"email": email, "message": "Hi there"}, "127.0.0.1")
    listing = env.json("site forms submissions Demo:Contact --json")
    assert listing["total"] == 2
    assert len(env.json("site forms submissions Demo:Contact --json --size 1 --page 2")["items"]) == 1
    assert "No submissions" in env.plain("site forms submissions Demo:Contact --status spam")
    assert "status must be one of" in env.plain("site forms submissions Demo:Contact --status bogus")
    first, second = listing["items"]
    assert first["data"]["email"] in env.plain(f"site forms submission show Demo:Contact {first['id']}")
    assert env.json(f"site forms submission show Demo:Contact {first['id']} --json")["id"] == first["id"]
    assert "submission not found" in env.plain("site forms submission show Demo:Contact 00000000000000000000000000")
    assert "2 submission(s) marked read" in env.plain(f"site forms submission mark read {first['id']} {second['id']}")
    assert env.json("site forms submissions Demo:Contact --json --status read")["total"] == 2
    assert "status must be one of" in env.plain(f"site forms submission mark bogus {first['id']}")
    assert "usage: site forms submission mark" in env.plain("site forms submission mark read")
    csv = env.run("site forms export Demo:Contact")
    assert csv.text.startswith("id,createdAt,status,pagePath,email,message") and "a@x.io" in csv.text
    guard = env.run(f"site forms submission rm {first['id']}")
    assert guard.exit_code == 1 and "Would delete 1 submission" in guard.plain
    assert "Deleted 1 submission" in env.plain(f"site forms submission rm {first['id']} --yes")
    assert "submission not found" in env.plain(f"site forms submission rm {first['id']} --yes")
    t = env.tokens
    for line in ["site forms submissions Demo:Contact", "site forms export Demo:Contact", f"site forms submission mark read {second['id']}", f"site forms submission rm {second['id']} --yes"]:
        env.refused(line, t["reader"], "site:forms")
    assert env.run("site forms export Demo:Contact", t["forms"]).exit_code == 0
    env.refused("site forms rm Demo:Contact --yes", t["reader"], "site:edit")
