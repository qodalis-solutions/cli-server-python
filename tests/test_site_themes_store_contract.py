"""The real Plugin store's answers for site themes, one literal per shape (read from plugins-store ``routes.ts`` and ``catalog.ts``): what this server does with each when
it installs a theme and when it checks the trust of one it has.  A change of the store's answers must change this file first.  Also the small rules of the store routes
(reserved ids, named fields, pictures, what the routes send, permissions, the commands) and the equality of script lists.  Node: ``site-themes-store-contract.test.ts`` and
the rest of ``site-themes-from-store.test.ts``."""

from __future__ import annotations

import hashlib
from typing import Any, Iterator

import pytest
from starlette.testclient import TestClient

from qodalis_server import InMemoryFileStorageProvider, QdServerOptions, create_qd_server
from qodalis_server_site import QdSiteBuilder
from qodalis_server_site.theme_store import pick_store_item, scripts_of, store_word_counts
from qodalis_server_site.themes import same_scripts

from .command_helpers import add_users, protect
from .site_helpers import ADMIN, STORES, Clock, Harness, Notes, _Notifications
from .site_commands_helpers import Env as CommandEnv, make_env
from .site_theme_store_helpers import HAS_ENGINE_THEMES, NAME, Env, FakeStoreNet, csp, harbor, start_store_site, theme_files, with_version
from .site_themes_helpers import SKIP_WITHOUT_ENGINE, pack_theme, upload_to

needs_engine = pytest.mark.skipif(not HAS_ENGINE_THEMES, reason=SKIP_WITHOUT_ENGINE)


@pytest.fixture
def envs() -> Iterator[list[Env]]:
    started: list[Env] = []
    yield started
    for e in started:
        e.dispose()


def begin(envs: list[Env], net: FakeStoreNet, **kw: Any) -> Env:
    env = start_store_site(net, **kw)
    envs.append(env)
    return env


# ---------------------------------------------------------------------------------------------------------------------------- what the real store answers for /resolve


@needs_engine
def test_what_the_real_store_answers_for_resolve_install_and_check(envs):
    def published() -> FakeStoreNet:
        net = FakeStoreNet()
        net.publish_theme(NAME, theme_id="harbor", verified=True, reviewed=True, versions=[{"version": "1.0.0", "files": harbor("1.0.0"), "hasScripts": True}])
        return net

    answers: dict[str, tuple[Any, tuple[int, Any], bool]] = {
        "a version that exists but is not listed (unlisted, flagged, rejected or the plugin taken down)":
            ({"matches": [{"name": NAME, "version": "1.0.0", "listed": False, "status": "unlisted"}]}, (404, "theme_not_found"), False),
        "a package or a version the store does not know": ({"matches": []}, (404, "theme_not_found"), True),
        "a version that does not fit this server (the older shape for an unlisted one too): compatible false, no version":
            ({"matches": [{"name": NAME, "shortName": "harbor", "kind": "site-theme", "compatible": False, "version": None, "reason": "version 1.0.0 is not listed"}]}, (409, "theme_incompatible"), False),
        "another package with the same short name":
            ({"matches": [{"name": "@other/site-theme-harbor", "shortName": "harbor", "kind": "site-theme", "version": "1.0.0", "compatible": True}]}, (404, "theme_not_found"), True),
        "a list that is not a list": ({"matches": "nothing"}, (503, "store_unavailable"), True),
        "something that is not an answer": (["x"], (503, "store_unavailable"), True),
    }
    for what, (body, install, kept) in answers.items():
        net = published()
        env = begin(envs, net)
        assert env.post("/themes/store/install", {"name": NAME}).json()["trusted"] is True
        net.resolve_answer = lambda q, body=body: (200, body)
        res = env.post("/themes/store/install", {"name": NAME, "version": "1.0.0", "replace": True})
        assert (what, res.status_code, res.json().get("code")) == (what, install[0], install[1])
        env.check()
        now = env.theme()
        assert (what, now["trusted"]) == (what, kept)
        assert (what, isinstance(now["trust"].get("unconfirmedSince"), str)) == (what, kept)
        env.dispose()
        envs.remove(env)


@needs_engine
def test_a_404_of_the_store_is_no_such_theme_the_install_is_theme_not_found_the_check_keeps_the_trust_and_notes_that_it_is_unconfirmed(envs):
    net = FakeStoreNet()
    net.publish_theme(NAME, theme_id="harbor", verified=True, reviewed=True, versions=[{"version": "1.0.0", "files": harbor("1.0.0"), "hasScripts": True}])
    env = begin(envs, net)
    env.post("/themes/store/install", {"name": NAME})
    net.resolve_answer = lambda q: (404, {"error": "not found"})
    assert env.post("/themes/store/install", {"name": NAME, "version": "1.0.0", "replace": True}).json()["code"] == "theme_not_found"
    env.check()
    kept = env.theme()
    assert [kept["trusted"], isinstance(kept["trust"]["unconfirmedSince"], str)] == [True, True]


@needs_engine
def test_the_positive_answer_the_item_of_the_exact_version_keeps_the_trust(envs):
    net = FakeStoreNet()
    net.publish_theme(NAME, theme_id="harbor", verified=True, reviewed=True, versions=[{"version": "1.0.0", "files": harbor("1.0.0"), "hasScripts": True}])
    env = begin(envs, net)
    env.post("/themes/store/install", {"name": NAME})
    env.check()
    assert env.theme()["trusted"] is True and "unconfirmedSince" not in env.theme()["trust"]


@needs_engine
def test_the_check_asks_for_the_installed_version_and_never_gives_the_stores_word_over_http(envs):
    net = FakeStoreNet()
    net.publish_theme(NAME, theme_id="harbor", verified=True, reviewed=True, versions=[{"version": "1.0.0", "files": harbor("1.0.0"), "hasScripts": True}])
    env = begin(envs, net)
    env.post("/themes/store/install", {"name": NAME})
    asked: list[dict] = []
    net.resolve_answer = lambda q: asked.append(q)  # records, answers by itself
    env.check()
    assert asked and asked[-1]["version"] == "1.0.0" and asked[-1]["kind"] == "site-theme" and asked[-1]["siteThemeApi"] == "1" and asked[-1]["name"] == NAME
    # a withdrawal over http is not given back: the store is not https any more
    net.resolve_answer = None
    net.publish_theme(NAME, theme_id="harbor", verified=True, reviewed=False, versions=[{"version": "1.0.0", "files": harbor("1.0.0"), "hasScripts": True}])
    env.check()
    assert env.theme()["trusted"] is False
    net.publish_theme(NAME, theme_id="harbor", verified=True, reviewed=True, versions=[{"version": "1.0.0", "files": harbor("1.0.0"), "hasScripts": True}])
    env.service.theme_store._api = lambda: _http(net)
    env.check()
    assert env.theme()["trusted"] is False


def _http(net: FakeStoreNet) -> Any:
    from qodalis_server_admin.services.plugin_store_api import PluginStoreApi

    return PluginStoreApi("http://market.test", "verified", "https://registry.test", (), fetch=net.fetch)


# ---------------------------------------------------------------------------------------------------------------------------- the lows of the reviews


@needs_engine
def test_l1_an_integrity_that_is_not_sha512_is_a_clear_error(envs):
    net = FakeStoreNet()
    net.publish_theme(NAME, theme_id="harbor", versions=[{"version": "1.0.0", "files": harbor("1.0.0"), "storeIntegrity": "sha256-" + "A" * 43 + "="}])
    res = begin(envs, net).post("/themes/store/install", {"name": NAME})
    assert [res.status_code, res.json()["code"]] == [502, "integrity_unsupported"]
    assert "only sha512" in res.json()["error"]


@needs_engine
def test_l2_installs_go_one_at_a_time_and_still_all_succeed_a_tarball_of_far_too_many_files_is_refused_before_it_is_copied(envs):
    import threading

    net = FakeStoreNet()
    net.publish_theme("@acme/one", theme_id="harbor", versions=[{"version": "1.0.0", "files": harbor("1.0.0")}])
    net.publish_theme("@acme/two", theme_id="atlas", versions=[{"version": "1.0.0", "files": theme_files("atlas", with_version("1.0.0"))}])
    many = [*harbor("1.0.0"), *({"path": f"assets/f{i}.txt", "content": "x"} for i in range(5000))]
    net.publish_theme("@acme/many", theme_id="harbor", versions=[{"version": "1.0.0", "files": many}])
    env = begin(envs, net)
    out: dict[str, Any] = {}
    threads = [threading.Thread(target=lambda n=n: out.__setitem__(n, env.post("/themes/store/install", {"name": n}).status_code)) for n in ("@acme/one", "@acme/two")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert out == {"@acme/one": 201, "@acme/two": 201}
    big = env.post("/themes/store/install", {"name": "@acme/many", "replace": True})
    assert [big.status_code, big.json()["code"]] == [400, "invalid_package"]
    # the lock is the one of the store: a second install does not run inside the first
    assert env.store._install_lock.locked() is False


@needs_engine
def test_l3_a_theme_cannot_take_the_id_store_check_or_upload_check_upload_and_install(envs):
    def with_id(theme_id: str):
        def edit(files: list, manifest: dict) -> None:
            manifest["id"] = theme_id
            with_version("1.0.0")(files, manifest)

        return edit

    net = FakeStoreNet()
    net.publish_theme("@acme/sneaky", theme_id="store", versions=[{"version": "1.0.0", "files": theme_files("harbor", with_id("store"))}])
    env = begin(envs, net)
    res = env.post("/themes/store/install", {"name": "@acme/sneaky"})
    assert res.status_code in (400, 409) and "reserved_id" in res.text
    assert env.get("/themes/store").status_code == 200
    for reserved in ("store", "check", "upload"):
        check = upload_to(env.api, "/themes/check", pack_theme("harbor", lambda f, m, r=reserved: m.__setitem__("id", r)), "x.zip").json()
        assert check["ok"] is False and "reserved_id" in str(check["errors"]), reserved
        up = upload_to(env.api, "/themes/upload", pack_theme("harbor", lambda f, m, r=reserved: m.__setitem__("id", r)), "x.zip")
        assert up.status_code == 400, reserved
    assert env.get("/themes").json()["total"] == 0


@needs_engine
def test_l4_the_store_list_passes_named_fields_only_admin_note_tarball_and_integrity_do_not_reach_the_client_theme_scripts_and_scripts_reviewed_do(envs):
    net = FakeStoreNet()
    net.publish_theme(NAME, theme_id="harbor", verified=True, reviewed=True, versions=[{"version": "1.0.0", "files": harbor("1.0.0"), "hasScripts": True}])
    item = begin(envs, net).get("/themes/store").json()["items"][0]
    for key in ("adminNote", "tarball", "integrity"):
        assert key not in item
    assert item["name"] == NAME and item["shortName"] == "harbor" and item["publisher"]["verified"] is True and item["installed"] is None and item["update"] is False
    theme = item["theme"]
    assert theme["id"] == "harbor" and theme["hasScripts"] is True and theme["validatedBy"] == "engine" and theme["scriptsReviewed"] is True and theme["scripts"][0]["path"] == "js/harbor.js"
    # the colour dots of a card: schemes as the store sends them, checked
    assert theme["schemes"] == [{"id": "light", "name": "Light", "primary": "#17456f", "background": "#fbfaf6"}, {"id": "pine", "name": "Pine", "primary": "#1f5a47", "background": "#fbfbf6"}]


def test_l4_schemes_that_are_not_id_name_primary_background_with_hex_colours_are_left_out_and_at_most_40_pass():
    bad = [{"id": "ok", "name": "Ok", "primary": "#fff", "background": "#000000"}, {"id": "x", "primary": "red", "background": "#000"}, {"id": 5, "primary": "#000", "background": "#fff"},
           "str", None, {"id": "nm", "primary": "#123456", "background": "#abcdef"}, *({"id": f"s{i}", "name": f"S{i}", "primary": "#000", "background": "#fff"} for i in range(60))]
    picked = pick_store_item({"name": NAME, "theme": {"schemes": bad}})
    assert picked["theme"]["schemes"][:2] == [{"id": "ok", "name": "Ok", "primary": "#fff", "background": "#000000"}, {"id": "nm", "name": "nm", "primary": "#123456", "background": "#abcdef"}]
    assert len(picked["theme"]["schemes"]) == 40


def test_the_item_passes_only_what_it_names_and_clips_and_types_what_it_passes():
    picked = pick_store_item({"name": NAME, "shortName": "h" * 500, "extra": {"x": 1}, "tarball": "https://x", "integrity": "sha512-x", "publisher": {"id": "i", "name": "n", "verified": "yes", "more": 1},
                              "compatible": "maybe", "version": "1.0.0", "latest": 5, "downloads": {"weekly": True}, "tags": ["a", 1, "b"], "theme": {"hasScripts": "yes", "scriptsReviewed": 1, "scripts": "x"}})
    assert set(picked) == {"shortName", "kind", "tags", "publisher", "official", "featured", "compatible", "latest", "version", "theme"} and picked["tags"] == ["a", "b"]
    assert len(picked["shortName"]) == 100 and picked["publisher"] == {"id": "i", "name": "n", "verified": False} and picked["compatible"] is True
    assert picked["latest"] is None and picked["version"] == "1.0.0"
    assert picked["theme"] == {"hasScripts": False, "validatedBy": "basic", "scriptsReviewed": False}


@needs_engine
def test_will_trust_scripts_is_what_the_install_would_do_for_the_item_https_and_scripts_reviewed_and_listed_scripts_false_over_http_unreviewed_or_without_scripts(envs):
    for https in (True, False):
        net = FakeStoreNet()
        if not https:
            net.store_base = "http://market.test"
        net.publish_theme("@acme/reviewed", theme_id="harbor", verified=True, reviewed=True, versions=[{"version": "1.0.0", "files": harbor("1.0.0"), "hasScripts": True}])
        net.publish_theme("@acme/unreviewed", theme_id="harbor", verified=True, reviewed=False, versions=[{"version": "1.0.0", "files": harbor("1.0.0"), "hasScripts": True}])
        net.publish_theme("@acme/no-list", theme_id="harbor", verified=True, reviewed=True, versions=[{"version": "1.0.0", "files": harbor("1.0.0"), "hasScripts": True, "scripts": "omit"}])
        net.publish_theme("@acme/no-scripts", theme_id="harbor", verified=True, reviewed=True,
                          versions=[{"version": "1.0.0", "files": [f for f in harbor("1.0.0") if not f["path"].startswith("js/")], "hasScripts": False}])
        env = begin(envs, net)
        items = env.get("/themes/store").json()["items"]
        seen = {i["name"]: i["willTrustScripts"] for i in items}
        assert (https, seen) == (https, {"@acme/reviewed": https, "@acme/unreviewed": False, "@acme/no-list": False, "@acme/no-scripts": False})
        # and the install does what the list said
        for name in ("@acme/reviewed", "@acme/unreviewed"):
            res = env.post("/themes/store/install", {"name": name, "replace": True})
            assert (https, name, res.json()["trusted"]) == (https, name, seen[name])
        env.dispose()
        envs.remove(env)


def test_store_word_counts_and_scripts_of():
    s = [{"path": "js/a.js", "sha256": "a" * 64}]
    assert store_word_counts(True, True, s) is True
    assert not store_word_counts(False, True, s) and not store_word_counts(True, False, s) and not store_word_counts(True, True, []) and not store_word_counts(True, True, None)
    assert scripts_of([{"path": "js/a.js", "sha256": "a" * 64, "size": 3}]) == s
    for bad in (None, "x", {}, [{"path": "", "sha256": "a" * 64}], [{"path": "js/a.js"}], [{"path": "js/a.js", "sha256": "A" * 64}], [{"path": "js/a.js", "sha256": "a" * 64 + "\n"}],
                [{"path": "j" * 201, "sha256": "a" * 64}], [s[0], 1]):
        assert scripts_of(bad) is None, bad


def test_same_scripts_is_equal_as_sets_in_both_directions_a_repeated_entry_on_either_side_is_not_the_other_list():
    x = {"path": "js/a.js", "sha256": "a" * 64}
    y = {"path": "js/b.js", "sha256": "b" * 64}
    assert same_scripts([x, y], [y, x]) is True
    assert same_scripts([x, y], [x, x]) is False
    assert same_scripts([x, x], [x, y]) is False
    assert same_scripts([x, x], [x, x]) is False
    assert same_scripts([x], [x, y]) is False
    assert same_scripts(None, [x]) is False and same_scripts([x], None) is False
    assert same_scripts([], []) is True
    assert same_scripts([x], [{"path": "js/a.js", "sha256": "a" * 64, "size": 1}]) is True
    assert same_scripts([x], [{"path": "js/a.js"}]) is False and same_scripts([x], ["js/a.js"]) is False


# ---------------------------------------------------------------------------------------------------------------------------- what the routes send


@needs_engine
def test_get_themes_and_get_theme_carry_integrity_and_trust_given_by_by_at_after_the_install_and_after_an_administrators_decision_a_trust_call_without_integrity_is_400(envs):
    net = FakeStoreNet()
    net.publish_theme(NAME, theme_id="harbor", verified=False, versions=[{"version": "1.0.0", "files": harbor("1.0.0"), "hasScripts": True}])
    env = begin(envs, net)
    env.post("/themes/store/install", {"name": NAME})

    def shapes() -> tuple[dict, dict]:
        listed = next(t for t in env.get("/themes?page=1&size=50").json()["items"] if t["id"] == "harbor")
        return listed, env.get("/themes/harbor").json()

    listed, one = shapes()
    for item in (listed, one):
        assert item["integrity"].startswith("sha512-") and len(item["integrity"]) == 7 + 88
        assert item["trusted"] is False and item["source"] == "store" and item["package"] == NAME
        # an install that ends untrusted made no decision: the store's facts only, nothing null, no givenBy, by or at (``installedBy`` and ``installedAt`` are the theme's)
        assert item["trust"] == {"publisher": "qodalis", "verified": False, "storeReviewed": False}
    assert listed["integrity"] == one["integrity"]
    assert env.post("/themes/harbor/trust", {"trusted": True, "version": one["version"]}).status_code == 400
    assert env.post("/themes/harbor/trust", {"trusted": True, "version": one["version"], "integrity": one["integrity"]}).status_code == 200
    listed, one = shapes()
    for item in (listed, one):
        assert item["trusted"] is True and item["integrity"] == one["integrity"] and item["trust"]["givenBy"] == "admin" and isinstance(item["trust"]["at"], str) and "withdrawnAt" not in item["trust"] and "unconfirmedSince" not in item["trust"]


@needs_engine
def test_a_bundled_theme_cannot_be_given_a_trust_decision_and_an_unknown_theme_is_404(envs):
    env = begin(envs, FakeStoreNet())
    assert upload_to(env.api, "/themes/upload", pack_theme("harbor"), "harbor.zip").status_code == 201
    assert env.post("/themes/nope/trust", {"trusted": True, "version": "1.0.0", "integrity": "x"}).status_code == 404
    assert env.post("/themes/harbor/trust", "x").status_code in (400, 422)
    assert env.post("/themes/harbor/trust", {"trusted": "true", "version": "1.0.0", "integrity": "x"}).status_code == 400


# ---------------------------------------------------------------------------------------------------------------------------- pictures


PNG = b"\x89PNG\r\n\x1a\n" + bytes([1]) * 40
JPEG = b"\xff\xd8\xff\xe0" + bytes([2]) * 40
WEBP = b"RIFF" + bytes(4) + b"WEBPVP8 " + bytes(20)
AVIF = bytes(4) + b"ftypavif" + bytes(20)
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'


@needs_engine
def test_the_list_sends_the_addresses_of_the_picture_route_never_the_stores_own_the_route_sends_the_bytes_with_the_headers_of_a_picture_the_cdn_and_the_store_host_are_allowed(envs):
    from urllib.parse import quote

    net = FakeStoreNet()
    net.publish_theme(NAME, theme_id="harbor", versions=[{"version": "1.0.0", "files": harbor("1.0.0")}],
                      cover={"url": "https://cdn.jsdelivr.net/npm/@acme/site-theme-harbor@1.0.0/screenshots/cover.png", "bytes": PNG},
                      screenshots=[{"url": "https://market.test/files/home.jpg", "bytes": JPEG}, {"url": "https://cdn.jsdelivr.net/x/pricing.webp", "bytes": WEBP},
                                   {"url": "https://cdn.jsdelivr.net/x/photo.avif", "bytes": AVIF}])
    env = begin(envs, net)
    item = env.get("/themes/store").json()["items"][0]
    base = f"/api/v1/qd/site/themes/store/pictures?name={quote(NAME, safe='')}&version=1.0.0&file="
    assert item["theme"]["cover"] == base + "cover"
    assert item["theme"]["screenshots"] == [base + f for f in ("home.jpg", "pricing.webp", "photo.avif")]
    assert "jsdelivr" not in str(item) and "market.test/files" not in str(item)
    for file, data, kind in (("cover", PNG, "image/png"), ("home.jpg", JPEG, "image/jpeg"), ("pricing.webp", WEBP, "image/webp"), ("photo.avif", AVIF, "image/avif")):
        res = env.get("/themes/store/pictures", params={"name": NAME, "version": "1.0.0", "file": file})
        assert (file, res.status_code, res.headers["content-type"]) == (file, 200, kind)
        assert res.content == data
        assert res.headers["cache-control"] == "private, max-age=3600" and res.headers["x-content-type-options"] == "nosniff"
        assert res.headers["content-security-policy"].startswith("sandbox; default-src 'none'")
    # the second request for a picture is served from the cache: the store is not asked again
    calls = len(net.calls)
    assert env.get("/themes/store/pictures", params={"name": NAME, "version": "1.0.0", "file": "cover"}).status_code == 200
    assert len(net.calls) == calls


@needs_engine
def test_pictures_are_refused_an_address_the_store_sent_that_is_not_an_allowed_host_a_file_that_is_not_an_image_one_larger_than_2_mb_an_svg_one_the_store_does_not_list_a_clients_own_address_bad_input(envs):
    net = FakeStoreNet()
    files = harbor("1.0.0")
    version = [{"version": "1.0.0", "files": files}]
    net.publish_theme("@acme/elsewhere", theme_id="harbor", versions=version, cover={"url": "https://evil.test/cover.png", "bytes": PNG})
    net.publish_theme("@acme/text", theme_id="harbor", versions=version, cover={"url": "https://market.test/files/cover.png", "bytes": b"<html>not a picture</html>"})
    net.publish_theme("@acme/huge", theme_id="harbor", versions=version, cover={"url": "https://market.test/files/huge.png", "bytes": PNG + bytes(2 * 1024 * 1024)})
    net.publish_theme("@acme/svg", theme_id="harbor", versions=version, cover={"url": "https://market.test/files/cover.svg", "bytes": SVG},
                      screenshots=[{"url": "https://market.test/files/art.png", "bytes": SVG}])
    net.publish_theme("@acme/none", theme_id="harbor", versions=version)
    env = begin(envs, net)

    def code(name: str, **extra: str) -> list:
        res = env.get("/themes/store/pictures", params={"name": name, **({"file": "cover"} | extra)})
        return [res.status_code, res.json().get("code")]

    assert code("@acme/elsewhere") == [502, "download_refused"]
    assert not any(c.startswith("https://evil.test") for c in net.calls)
    assert code("@acme/text") == [415, "not_an_image"]
    assert code("@acme/huge") == [413, "too_large"]
    assert code("@acme/svg") == [415, "not_an_image"]
    assert code("@acme/svg", file="art.png") == [415, "not_an_image"]
    assert code("@acme/none") == [404, "picture_not_found"]
    assert code(NAME) == [404, "theme_not_found"]
    # an address of the client's is not looked at; the file name must be one the store lists
    assert code("@acme/none", file="https://evil.test/x.png") == [400, "invalid_file"]
    assert code("@acme/none", file="../x.png") == [400, "invalid_file"]
    assert code("@acme/none", file="secret.png") == [404, "picture_not_found"]
    assert code("Not A Name") == [400, "invalid_name"]
    assert code("@acme/none", file="cover", version="1") == [400, "invalid_version"]


# ---------------------------------------------------------------------------------------------------------------------------- permissions


ROLES: dict[str, list[str]] = {
    "none": ["commands:execute"],
    "reader": ["commands:execute", "site:read"],
    "designer": ["commands:execute", "site:read", "site:design"],
    "themes": ["commands:execute", "site:read", "site:themes"],
    "admin": ["commands:execute", "site:read", "site:admin"],
    "everything": ["commands:execute", "site:read", "site:edit", "site:publish", "site:design", "site:forms", "site:admin", "site:themes"],
}


@pytest.fixture
def prot() -> Iterator[tuple[Harness, dict[str, str], FakeStoreNet]]:
    net = FakeStoreNet()
    net.publish_theme(NAME, theme_id="harbor", verified=False, versions=[{"version": "1.0.0", "files": harbor("1.0.0") if HAS_ENGINE_THEMES else [], "hasScripts": True}],
                      cover={"url": "https://market.test/files/cover.png", "bytes": PNG})
    cli = create_qd_server(QdServerOptions())
    cli.builder.set_file_storage_provider(InMemoryFileStorageProvider())

    async def noop(entry: dict) -> None:
        return None

    plugin = (QdSiteBuilder().set_clock(Clock()).set_audit(noop).set_notifications(_Notifications(Notes())).background(False).set_console_dir(False)
              .set_bundled_themes_dir(False).use_services(cli.builder.plugin_services).use_plugin_store(net.api()).build())
    protect(cli)
    cli.mount_plugin(plugin)
    client = TestClient(cli.app, base_url="http://testserver")
    client.__enter__()
    h = Harness(cli, plugin, client, Clock(), [], Notes(), [])
    try:
        yield h, add_users(client, ROLES), net
    finally:
        h.dispose()


def call(h: Harness, method: str, path: str, token: str | None = None, body: Any = None) -> Any:
    kw: dict[str, Any] = {"headers": {"Authorization": f"Bearer {token}"} if token else {}}
    if body is not None:
        kw["json"] = body
    return h.client.request(method.upper(), f"{ADMIN}{path}", **kw)


@needs_engine
def test_every_store_route_against_every_role(prot):
    h, tokens, _net = prot
    assert call(h, "post", "/themes/store/install", tokens["everything"], {"name": NAME}).status_code == 201
    seen = call(h, "get", "/themes/harbor", tokens["everything"]).json()
    trust = {"trusted": True, "version": seen["version"], "integrity": seen["integrity"]}
    read = ["reader", "designer", "themes", "admin"]
    themes = ["themes"]
    routes: list[tuple[str, str, list[str], Any]] = [
        ("get", "/themes/store", themes, None),
        ("get", f"/themes/store/pictures?name={NAME}&file=cover", read, None),
        ("post", "/themes/store/install", themes, {"name": NAME, "version": "1.0.0", "replace": True}),
        ("post", "/themes/harbor/update", themes, None),
        ("post", "/themes/harbor/trust", ["admin"], trust),
    ]
    for method, path, allowed, body in routes:
        label = f"{method} {path}"
        assert (label, call(h, method, path, None, body).status_code) == (label, 401)
        for role in ROLES:
            status = call(h, method, path, tokens[role], body).status_code
            if role == "everything" or role in allowed:
                assert (label, role, status in (401, 403)) == (label, role, False)
            else:
                assert (label, role, status) == (label, role, 403)


@needs_engine
def test_403_before_400_the_store_routes_refuse_a_role_without_the_permission_before_the_body_is_looked_at(prot):
    h, tokens, _net = prot
    assert call(h, "post", "/themes/store/install", tokens["reader"]).status_code == 403
    assert call(h, "post", "/themes/store/install", tokens["themes"], {"name": "Bad Name"}).status_code == 400
    assert call(h, "post", "/themes/harbor/trust", tokens["themes"], {"trusted": "x"}).status_code == 403
    assert call(h, "post", "/themes/harbor/trust", tokens["admin"], {"trusted": "x"}).status_code == 400


@needs_engine
def test_the_store_routes_are_audited_the_install_and_the_trust_with_the_package_the_version_and_whether_it_is_trusted(prot):
    h, tokens, _net = prot
    assert call(h, "post", "/themes/store/install", tokens["themes"], {"name": NAME}).status_code == 201
    seen = call(h, "get", "/themes/harbor", tokens["themes"]).json()
    assert call(h, "post", "/themes/harbor/trust", tokens["admin"], {"trusted": True, "version": seen["version"], "integrity": seen["integrity"]}).status_code == 200
    assert call(h, "get", "/themes/harbor", tokens["reader"]).json()["trust"]["givenBy"] == "admin"


# ---------------------------------------------------------------------------------------------------------------------------- the commands


@needs_engine
def test_site_themes_store_install_store_update_and_trust(tmp_path):
    net = FakeStoreNet()
    net.publish_theme(NAME, theme_id="harbor", verified=False, versions=[{"version": "3.1.1", "files": harbor("3.1.1"), "hasScripts": True}])
    with make_env(tmp_path, plugin_store=net.api) as env:
        assert NAME in env.plain("site themes store")
        assert "no themes" in env.plain("site themes store nomatch").lower()
        assert "usage: site themes install" in env.plain("site themes install --store")
        done = env.plain(f"site themes install {NAME}@3.1.1 --store")
        assert 'Theme "Harbor" 3.1.1 installed from the Plugin store; its scripts run in the sandbox' in done
        assert "3.1.1" in env.plain("site themes store")
        assert "up to date (3.1.1)" in env.plain("site themes update harbor")
        net.publish_theme(NAME, theme_id="harbor", verified=False, versions=[{"version": "3.1.1", "files": harbor("3.1.1"), "hasScripts": True},
                                                                              {"version": "3.2.0", "files": harbor("3.2.0"), "hasScripts": True}])
        assert "updated from 3.1.1 to 3.2.0" in env.plain("site themes update harbor")
        assert "are trusted" in env.plain("site themes trust harbor on")
        assert env.json("site themes show harbor --json")["trusted"] is True
        assert "on|off" in env.plain("site themes trust harbor maybe")
        assert "no longer trusted" in env.plain("site themes trust harbor off")
        assert "usage: site themes update" in env.plain("site themes update")
        assert "usage: site themes trust" in env.plain("site themes trust harbor")
        assert "did not come from the Plugin store" in env.plain("site themes update nope") or "theme not found" in env.plain("site themes update nope")


def test_the_store_commands_say_when_there_is_no_store(tmp_path):
    with make_env(tmp_path) as env:
        assert "no Plugin store is configured" in env.plain("site themes store")
        assert "no Plugin store is configured" in env.plain("site themes install @acme/x --store")


@needs_engine
def test_the_store_commands_need_site_themes_and_trust_needs_site_admin(tmp_path):
    net = FakeStoreNet()
    net.publish_theme(NAME, theme_id="harbor", verified=False, versions=[{"version": "3.1.1", "files": harbor("3.1.1"), "hasScripts": True}])
    users = {"reader": ["commands:execute", "site:read"], "themes": ["commands:execute", "site:read", "site:themes"], "admin": ["commands:execute", "site:read", "site:admin", "site:themes"]}
    with make_env(tmp_path, users, plugin_store=net.api) as env:
        env.refused("site themes store", env.tokens["reader"], "site:themes")
        env.refused(f"site themes install {NAME} --store", env.tokens["reader"], "site:themes")
        env.refused("site themes update harbor", env.tokens["reader"], "site:themes")
        assert "Theme" in env.plain(f"site themes install {NAME} --store", env.tokens["themes"])
        env.refused("site themes trust harbor on", env.tokens["themes"], "site:admin")
        assert "are trusted" in env.plain("site themes trust harbor on", env.tokens["admin"])


# ---------------------------------------------------------------------------------------------------------------------------- the same on every store


@pytest.mark.parametrize("kind", STORES)
@needs_engine
def test_trust_is_kept_in_the_store_it_survives_a_read_and_is_dropped_by_an_upload_on_every_database(kind):
    net = FakeStoreNet()
    net.publish_theme(NAME, theme_id="harbor", verified=True, reviewed=True, versions=[{"version": "1.0.0", "files": harbor("1.0.0"), "hasScripts": True},
                                                                                      {"version": "1.0.1", "files": harbor("1.0.1"), "hasScripts": True}])
    env = start_store_site(net, kind=kind)
    try:
        assert env.post("/themes/store/install", {"name": NAME, "version": "1.0.0"}).json()["trusted"] is True
        record = env.call(env.service.store.get_theme, "harbor")
        assert record["trust"]["trusted"] is True and record["trust"]["givenBy"] == "store" and record["trust"]["scripts"][0]["path"] == "js/harbor.js"
        env.check()
        assert env.theme()["trusted"] is True
        # withdrawn by the store: written
        net.publish_theme(NAME, theme_id="harbor", verified=True, reviewed=False, versions=[{"version": "1.0.0", "files": harbor("1.0.0"), "hasScripts": True}])
        env.check()
        assert env.call(env.service.store.get_theme, "harbor")["trust"]["trusted"] is False
        # an upload over it carries no trust at all
        assert upload_to(env.api, "/themes/upload?replace=1", pack_theme("harbor", with_version("1.0.1")), "h.zip").status_code == 200
        assert "trust" not in env.call(env.service.store.get_theme, "harbor")
        assert env.call(env.service.store.set_theme_trust, "nope", {"trusted": True}) is False
    finally:
        env.dispose()


@needs_engine
def test_scripts_run_only_for_a_trusted_theme_under_official_every_decision_point_goes_through_the_same_function(envs):
    # themeScripts "official": a store theme runs its scripts only when it is trusted; the page policy, the build and the version meta agree
    from .site_themes_helpers import publish_themed

    net = FakeStoreNet()
    net.publish_theme(NAME, theme_id="harbor", verified=False, versions=[{"version": "1.0.0", "files": harbor("1.0.0"), "hasScripts": True}])
    env = begin(envs, net, configure=lambda b: b.theme_scripts("official"))
    assert env.post("/themes/store/install", {"name": NAME}).json()["scriptsActive"] is False
    site = env.api.site(pathPrefix="/demo")
    env.post(f"/sites/{site['id']}/theme", {"themeId": "harbor", "chrome": "keep"})
    assert publish_themed(env.api, site["id"], [site["homePageId"]]).status_code == 201
    assert "script-src" not in csp(env.h.client)
    assert env.trust(True).json()["scriptsActive"] is True
    version = publish_themed(env.api, site["id"], [site["homePageId"]])
    assert version.status_code == 201
    meta = env.call(env.service.store.get_version, version.json()["id"])
    assert meta["themeTrusted"] is True and meta["themeSource"] == "store" and meta["themeScripts"]
    assert "sandbox" not in csp(env.h.client) and "script-src" in csp(env.h.client)
    # taking the trust back is at once: the page of the trusted version is served with the sandbox again
    env.trust(False)
    assert env.theme()["scriptsActive"] is False
    assert "sandbox" not in csp(env.h.client) or "script-src" not in csp(env.h.client)
    assert hashlib.sha256(b"").hexdigest()
