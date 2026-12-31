"""``site maintenance <site> [on|off] [--message] [--retry-after]``: show, turn on and off, validation, permissions."""

from __future__ import annotations

from .site_commands_helpers import Env, env, penv  # noqa: F401


def test_show_on_off_with_message_and_retry_after_and_the_guards(env: Env):
    env.run("site sites create Demo path=/demo")
    assert "is not in maintenance" in env.plain("site maintenance Demo")
    assert env.json("site maintenance Demo --json") == {"siteId": env.json("site sites show Demo --json")["id"], "maintenance": False, "message": "", "retryAfter": None}
    assert "usage: site maintenance" in env.plain("site maintenance")
    assert "usage: site maintenance" in env.plain("site maintenance Demo maybe")
    assert "--retry-after is a whole number" in env.plain("site maintenance Demo on --retry-after abc")
    assert "retryAfter must be" in env.plain("site maintenance Demo on --retry-after 0")
    done = env.plain('site maintenance Demo on --message "Back at noon" --retry-after 3600')
    assert "is in maintenance (503, Retry-After 3600)" in done
    assert "Retry-After 3600): Back at noon" in env.plain("site maintenance Demo")
    assert env.json("site maintenance Demo --json")["retryAfter"] == 3600
    assert "is out of maintenance" in env.plain("site maintenance Demo off")
    assert "Retry-After 300" in env.plain("site maintenance Demo on")


def test_a_reader_can_look_but_turning_it_needs_site_admin(penv: Env):
    t = penv.tokens
    assert "is not in maintenance" in penv.plain("site maintenance Demo", t["reader"])
    penv.refused("site maintenance Demo on", t["reader"], "site:admin")
    penv.refused("site maintenance Demo off", t["designer"], "site:admin")
    assert "is in maintenance" in penv.plain("site maintenance Demo on", t["root"])
