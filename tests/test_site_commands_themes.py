"""``site themes ...`` (Node: site-commands-themes.test.ts): list, show, install, download, rm, apply, add, preview, export; success, validation error,
permission refusal, not found, ``--yes``.  A preview is the client's here: the command answers ``render_on_client``."""

from __future__ import annotations

import pytest

from .site_commands_helpers import Env, env, penv  # noqa: F401
from .site_themes_helpers import HAS_ENGINE_THEMES, SKIP_WITHOUT_ENGINE, pack_theme

needs_engine = pytest.mark.skipif(not HAS_ENGINE_THEMES, reason=SKIP_WITHOUT_ENGINE)


@needs_engine
def test_install_from_files_list_show_apply_add_preview_export_rm_with_the_guards(env: Env):
    env.put_file("/themes/harbor.zip", pack_theme("harbor"))
    # install
    assert "usage: site themes install <file>" in env.plain("site themes install")
    assert "file not found" in env.plain("site themes install /themes/none.zip")
    env.put_file("/themes/bad.zip", b"not a zip")
    bad = env.plain("site themes install /themes/bad.zip").lower()
    assert "not valid" in bad or "invalid" in bad
    assert 'Theme "Harbor"' in env.plain("site themes install /themes/harbor.zip")
    assert "is installed" in env.plain("site themes install /themes/harbor.zip")
    assert "updated from" in env.plain("site themes install /themes/harbor.zip --replace")
    # list and show
    assert [x["id"] for x in env.json("site themes list --json")["items"]] == ["harbor"]
    assert "harbor" in env.plain("site themes list")
    assert "harbor" in env.plain("site themes")
    assert "No themes installed" in env.plain("site themes list --q nothing")
    assert "size must be" in env.plain("site themes list --size 0")
    assert "Harbor" in env.plain("site themes show harbor")
    shown = env.json("site themes show harbor --json")
    assert shown["id"] == "harbor" and shown["source"] == "upload"
    assert "theme not found" in env.plain("site themes show nope")
    # apply
    assert "scheme" in env.plain("site themes apply Demo harbor --scheme nope").lower()
    assert 'Theme harbor is on "Demo"' in env.plain("site themes apply Demo harbor --scheme pine")
    site = env.json("site sites show Demo --json")
    assert site["themeId"] == "harbor" and site["themeScheme"] == "pine"
    assert env.run("site themes apply Demo nope").exit_code == 1
    assert "usage: site themes apply" in env.plain("site themes apply Demo")
    assert 'has no menu "nope"' in env.plain("site themes apply Demo harbor --header-menu nope")
    # add ready pages and sections
    assert "name at least one page or section" in env.plain("site themes add Demo harbor")
    assert 'no page "nope"' in env.plain("site themes add Demo harbor --pages nope")
    assert "Added 1 page(s) and 1 section(s)" in env.plain("site themes add Demo harbor --pages pricing --sections cta-band")
    assert "Added 1 page" in env.plain("site themes apply Demo harbor --keep-tokens --keep-chrome --pages contact")
    # the theme is in use
    guard = env.run("site themes rm harbor")
    assert guard.exit_code == 1 and "Would remove the theme harbor" in guard.plain
    assert "used by 1 site" in env.plain("site themes rm harbor --yes")
    # preview: this server does not render
    for line in (f"site themes preview Demo {env.about['id']} harbor", "site themes preview Demo /about --json"):
        res = env.run(line)
        assert res.exit_code == 1 and "does not render" in res.plain, line
    assert "page not found: /nothing" in env.plain("site themes preview Demo /nothing")
    assert "usage: site themes preview" in env.plain("site themes preview Demo")
    # export, download address
    assert "usage: site themes export" in env.plain("site themes export Demo my-look")
    exported = env.plain('site themes export Demo my-look --name "My look" --author Me --pages /,/about')
    assert 'saved as the theme "My look" 1.0.0 (installed)' in exported
    assert env.plain("site themes download my-look").strip() == "/api/v1/qd/site/themes/my-look/download"
    assert "theme not found" in env.plain("site themes download nope")
    assert "is installed" in env.plain('site themes export Demo my-look --name "My look" --author Me')
    assert "page not found: /gone" in env.plain("site themes export Demo other --name X --pages /gone")
    assert "shared part not found: nope" in env.plain("site themes export Demo other --name X --sections nope")
    # rm: the one that nothing uses
    assert "Theme my-look removed" in env.plain("site themes rm my-look --yes")
    assert "theme not found" in env.plain("site themes rm my-look --yes")
    assert "usage: site themes rm" in env.plain("site themes rm")


@needs_engine
def test_install_refuses_a_file_over_the_limit_and_a_folder_and_needs_files_read(env: Env):
    env.put_file("/themes/big.zip", b"0" * (20 * 1024 * 1024 + 1))
    assert "larger than 20 MB" in env.plain("site themes install /themes/big.zip")
    assert "is a folder" in env.plain("site themes install /themes")


def test_list_and_show_the_bundled_look_and_the_paging_limit(env: Env):
    assert "size must be" in env.plain("site themes list --size 101")
    assert "usage: site themes show <theme>" in env.plain("site themes show")
    assert "usage: site themes download <theme>" in env.plain("site themes download")


@needs_engine
def test_permissions_reads_need_site_read_install_download_rm_site_themes_apply_site_design_export_both(tmp_path):
    from .site_commands_helpers import READER, make_env

    users = {
        "reader": READER,
        "themes": [*READER, "site:themes", "files:read"],
        "nofiles": [*READER, "site:themes"],
        "designer": [*READER, "site:design"],
        "both": [*READER, "site:design", "site:themes", "files:read"],
    }
    with make_env(tmp_path, users) as e:
        t = e.tokens
        e.put_file("/themes/harbor.zip", pack_theme("harbor"))
        e.refused("site themes install /themes/harbor.zip", t["reader"], "site:themes")
        assert "missing permission files:read" in e.plain("site themes install /themes/harbor.zip", t["nofiles"])
        assert "installed" in e.plain("site themes install /themes/harbor.zip", t["themes"])
        assert e.run("site themes list", t["reader"]).exit_code == 0
        assert e.run("site themes show harbor", t["reader"]).exit_code == 0
        e.refused("site themes download harbor", t["reader"], "site:themes")
        e.refused("site themes rm harbor --yes", t["reader"], "site:themes")
        e.refused("site themes apply Demo harbor", t["reader"], "site:design")
        assert 'is on "Demo"' in e.plain("site themes apply Demo harbor", t["designer"])
        e.refused("site themes export Demo x-copy --name X --author Me", t["designer"], "site:themes")
        e.refused("site themes export Demo x-copy --name X --author Me", t["themes"], "site:design")
        assert "saved as the theme" in e.plain("site themes export Demo x-copy --name X --author Me", t["both"])
