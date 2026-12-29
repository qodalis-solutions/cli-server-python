"""Content plugin: import options (exclude patterns, max age, display fields, group), importer clamps, image fallback, the
import hook, ``background=False``, and the public API's source block, multi-value taxonomies, ``match`` and ``languageFallback``."""

from __future__ import annotations

import pytest

from qodalis_server_content import ContentImportContext

from .content_helpers import ADMIN, EDITOR, PUBLIC, STORE_KINDS, Clock, Feeds, build_plugin, client_of

URL = "https://f.example/feed.xml"


def rss(*items: str) -> bytes:
    return f'<?xml version="1.0"?><rss version="2.0"><channel>{"".join(items)}</channel></rss>'.encode()


def item(title: str, link: str, date: str = "Sun, 13 Dec 2026 10:00:00 +0000", desc: str = "d", extra: str = "") -> str:
    return f"<item><title>{title}</title><link>{link}</link><pubDate>{date}</pubDate><description>{desc}</description>{extra}</item>"


def make_env(kind, **options):
    clock, feeds = Clock(), Feeds()
    return clock, feeds, build_plugin(kind, clock, feeds, **options)


@pytest.fixture(params=STORE_KINDS)
async def env(request):
    clock, feeds, plugin = make_env(request.param)
    async with client_of(plugin, headers=EDITOR) as client:
        yield type("Env", (), {"plugin": plugin, "clock": clock, "feeds": feeds, "c": client})


async def add_source(env, **fields):
    res = await env.c.post(f"{ADMIN}/sources", json={"name": "F", "feedUrl": URL, "requireApproval": False, **fields})
    assert res.status_code == 201, res.text
    return res.json()


async def fetch(env, source):
    res = await env.c.post(f"{ADMIN}/sources/{source['id']}/fetch")
    assert res.status_code == 200, res.text
    return res.json()


async def titles(env):
    return sorted(i["title"] for i in (await env.c.get(f"{ADMIN}/articles", params={"size": 100})).json()["items"])


# -- source fields ----------------------------------------------------------------------------------------------------

async def test_source_fields_round_trip_and_defaults(env):
    plain = await add_source(env)
    assert (plain["excludeUrlPatterns"], plain["maxAgeDays"], plain["shortName"], plain["color"], plain["website"], plain["group"]) == ([], None, None, None, None, None)
    full = await add_source(env, excludeUrlPatterns=["/ads/", "Sponsored"], maxAgeDays=30, shortName="ECB", color="#1a2b3c",
                            website="https://ecb.example", group="ecb")
    got = (await env.c.get(f"{ADMIN}/sources/{full['id']}")).json()
    assert got["excludeUrlPatterns"] == ["/ads/", "Sponsored"] and got["maxAgeDays"] == 30 and got["shortName"] == "ECB"
    assert got["color"] == "#1a2b3c" and got["website"] == "https://ecb.example" and got["group"] == "ecb"
    res = await env.c.put(f"{ADMIN}/sources/{full['id']}", json={"maxAgeDays": None, "shortName": None, "excludeUrlPatterns": []})
    assert res.status_code == 200
    got = (await env.c.get(f"{ADMIN}/sources/{full['id']}")).json()
    assert got["maxAgeDays"] is None and got["shortName"] is None and got["excludeUrlPatterns"] == [] and got["group"] == "ecb"


@pytest.mark.parametrize("field,value", [
    ("excludeUrlPatterns", "x"), ("excludeUrlPatterns", [""]), ("excludeUrlPatterns", ["a" * 201]), ("excludeUrlPatterns", ["a"] * 21),
    ("excludeUrlPatterns", [1]), ("maxAgeDays", 0), ("maxAgeDays", 3651), ("maxAgeDays", "5"), ("maxAgeDays", True),
    ("shortName", "x" * 33), ("color", "red"), ("color", "#12345"), ("color", "#12345g"), ("website", "ftp://x"), ("website", "/relative"),
    ("website", "https://x.com/" + "a" * 300), ("group", "bad group"), ("group", "x" * 65), ("group", "-a"),
])
async def test_source_field_validation(env, field, value):
    res = await env.c.post(f"{ADMIN}/sources", json={"name": "F", "feedUrl": URL, field: value})
    assert res.status_code == 400 and res.json()["field"] == field, res.text


async def test_code_sources_accept_the_new_fields():
    plugin = build_plugin("memory", sources=[dict(id="ecb", feed_url=URL, exclude_url_patterns=["/x/"], max_age_days=7, short_name="E",
                                                  color="#ffffff", website="https://e.com", group="g")])
    await plugin.start()
    s = await plugin.service.store.get_source("ecb")
    assert s["excludeUrlPatterns"] == ["/x/"] and s["maxAgeDays"] == 7 and s["shortName"] == "E" and s["group"] == "g"
    bad = build_plugin("memory", sources=[dict(id="b", feed_url=URL, color="nope")])
    with pytest.raises(Exception, match="color"):
        await bad.start()


# -- importer ---------------------------------------------------------------------------------------------------------

async def test_future_dates_are_clamped_to_now(env):
    env.feeds.inline[URL] = rss(item("Future", "https://f.example/a", date="Mon, 01 Jan 2029 00:00:00 +0000"))
    await fetch(env, await add_source(env))
    a = (await env.c.get(f"{ADMIN}/articles")).json()["items"][0]
    assert a["publishedAt"] == "2026-12-14T10:00:00.000Z"


async def test_max_age_days_skips_old_items_before_storing(env):
    env.feeds.inline[URL] = rss(item("Old", "https://f.example/old", date="Mon, 01 Nov 2026 00:00:00 +0000"),
                                item("New", "https://f.example/new", date="Sat, 12 Dec 2026 00:00:00 +0000"))
    result = await fetch(env, await add_source(env, maxAgeDays=30))
    assert result["added"] == 1 and await titles(env) == ["New"]


async def test_exclude_patterns_skip_case_insensitively(env):
    env.feeds.inline[URL] = rss(item("Ad", "https://f.example/SPONSORED/1"), item("Keep", "https://f.example/news/1"))
    result = await fetch(env, await add_source(env, excludeUrlPatterns=["/sponsored/"]))
    assert result["added"] == 1 and result["skipped"] == 1 and await titles(env) == ["Keep"]


async def test_image_fallback_from_img_in_description(env):
    long = "https://f.example/" + "a" * 700
    env.feeds.inline[URL] = rss(
        item("Abs", "https://f.example/1", desc='&lt;p&gt;x&lt;/p&gt;&lt;img src="https://f.example/i.jpg?a=1&amp;amp;b=2"&gt;'),
        item("Rel", "https://f.example/2", desc='&lt;img src="/i.jpg"&gt;'),
        item("Long", "https://f.example/3", desc=f'&lt;img src="{long}"&gt;'),
        item("Enc", "https://f.example/4", desc="plain", extra='<content:encoded xmlns:content="http://purl.org/rss/1.0/modules/content/">'
             '&lt;img src=\'https://f.example/enc.png\'&gt;</content:encoded>'),
        item("Enclosure", "https://f.example/5", desc='&lt;img src="https://f.example/other.jpg"&gt;',
             extra='<enclosure url="https://f.example/enc.jpg" type="image/jpeg"/>'))
    await fetch(env, await add_source(env, allowImages=True))
    covers = {i["title"]: i["coverUrl"] for i in (await env.c.get(f"{ADMIN}/articles", params={"size": 100})).json()["items"]}
    assert covers == {"Abs": "https://f.example/i.jpg?a=1&b=2", "Rel": None, "Long": None, "Enc": "https://f.example/enc.png",
                      "Enclosure": "https://f.example/enc.jpg"}


async def test_image_fallback_needs_allow_images(env):
    env.feeds.inline[URL] = rss(item("A", "https://f.example/1", desc='&lt;img src="https://f.example/i.jpg"&gt;'))
    await fetch(env, await add_source(env, allowImages=False))
    assert (await env.c.get(f"{ADMIN}/articles")).json()["items"][0]["coverUrl"] is None


@pytest.mark.parametrize("kind", STORE_KINDS)
async def test_import_hook_adds_terms_skips_and_fails_one_item_only(kind):
    seen: list[ContentImportContext] = []

    async def hook(ctx: ContentImportContext) -> None:
        seen.append(ctx)
        if "boom" in ctx.title:
            raise RuntimeError("hook exploded")
        if "skip" in ctx.title:
            ctx.skip = True
        else:
            ctx.terms.setdefault("currencies", []).append("USD")

    clock, feeds, plugin = make_env(kind, on_import=hook)
    feeds.inline[URL] = rss(item("good", "https://f.example/1"), item("skip me", "https://f.example/2"), item("boom", "https://f.example/3"),
                            item("also good", "https://f.example/4"))
    async with client_of(plugin, headers=EDITOR) as c:
        src = (await c.post(f"{ADMIN}/sources", json={"name": "F", "feedUrl": URL, "requireApproval": False, "terms": {"currencies": ["EUR"]}, "language": "ro"})).json()
        result = (await c.post(f"{ADMIN}/sources/{src['id']}/fetch")).json()
        items = (await c.get(f"{ADMIN}/articles", params={"size": 100})).json()["items"]
        assert sorted(i["title"] for i in items) == ["also good", "good"]
        assert all(i["terms"] == {"currencies": ["EUR", "USD"]} for i in items)
        assert result["added"] == 2 and result["skipped"] == 2 and "error" not in result
        assert (await c.get(f"{ADMIN}/sources/{src['id']}")).json()["lastError"] == "1 item(s) failed in the import hook: hook exploded"
    first = seen[0]
    assert first.source["id"] == src["id"] and first.language == "ro" and first.source_url == "https://f.example/1"
    assert first.excerpt == "d" and first.categories == []


async def test_sync_hook(env):
    def hook(ctx):
        ctx.terms["t"] = {"b", "a"}  # sets are accepted
    env.plugin.importer.on_import = hook
    env.feeds.inline[URL] = rss(item("A", "https://f.example/1"))
    await fetch(env, await add_source(env))
    assert (await env.c.get(f"{ADMIN}/articles")).json()["items"][0]["terms"] == {"t": ["a", "b"]}


# -- background -------------------------------------------------------------------------------------------------------

class FakeScheduler:
    def __init__(self):
        self.registrations: dict = {}
        self.registered: list = []
        self.options: dict = {}

    def register(self, job, options):
        self.options[options.id] = options
        self.registrations[options.id] = type("R", (), {"status": "scheduled"})()
        self.registered.append(options.id)


@pytest.mark.parametrize("background", [True, False])
async def test_background_false_registers_no_jobs_but_fetch_now_works(background):
    scheduler = FakeScheduler()
    clock, feeds, plugin = make_env("memory", scheduler=scheduler, background=background,
                                    sources=[dict(id="code", feed_url=URL)])
    feeds.inline[URL] = rss(item("A", "https://f.example/1"))
    await plugin.start()
    assert await plugin.service.store.get_source("code") is not None  # code sources are upserted either way
    async with client_of(plugin, headers=EDITOR) as c:
        src = (await c.post(f"{ADMIN}/sources", json={"name": "F", "feedUrl": URL, "requireApproval": False})).json()
        res = await c.post(f"{ADMIN}/sources/{src['id']}/fetch")
        assert res.status_code == 200 and res.json()["added"] == 1
    if background:
        assert "content-publish-scheduled" in scheduler.registered and f"content-import:{src['id']}" in scheduler.registered
    else:
        assert scheduler.registered == []


@pytest.mark.parametrize("import_on_start", [True, False])
async def test_import_on_start_registers_import_jobs_with_run_on_start(import_on_start):
    scheduler = FakeScheduler()
    clock, feeds, plugin = make_env("memory", scheduler=scheduler, sources=[dict(id="code", feed_url=URL)])
    if import_on_start:
        plugin.importer.import_on_start = True
    await plugin.start()
    await plugin.importer.sync_all()
    assert scheduler.options["content-import:code"].run_on_start is import_on_start
    assert scheduler.options["content-publish-scheduled"].run_on_start is False


async def test_import_on_start_builder_and_background_false():
    from qodalis_server_content import QdContentBuilder

    assert QdContentBuilder().import_on_start().build().importer.import_on_start is True
    assert QdContentBuilder().build().importer.import_on_start is False
    scheduler = FakeScheduler()
    plugin = QdContentBuilder().set_scheduler(scheduler).import_on_start().background(False).add_source(id="c", feed_url=URL).build()
    await plugin.start()
    assert scheduler.registered == []


# -- public API -------------------------------------------------------------------------------------------------------

async def make_article(env, title, **extra):
    res = await env.c.post(f"{ADMIN}/articles", json={"kind": "article", "title": title, "status": "published", **extra})
    assert res.status_code == 201, res.text
    return res.json()


async def public(env, **params):
    res = await env.c.get(f"{PUBLIC}/articles", params=params)
    return res


async def public_titles(env, **params):
    res = await public(env, **params)
    assert res.status_code == 200, res.text
    return sorted(i["title"] for i in res.json()["items"])


async def test_public_source_block(env):
    src = await add_source(env, shortName="ECB", color="#112233", website="https://ecb.example")
    env.feeds.inline[URL] = rss(item("Imported", "https://f.example/1"))
    await fetch(env, src)
    await make_article(env, "Own")
    items = {i["title"]: i for i in (await public(env)).json()["items"]}
    assert items["Own"]["source"] is None
    adm = {i["title"]: i for i in (await env.c.get(f"{ADMIN}/articles", params={"size": 100})).json()["items"]}
    assert adm["Imported"]["source"]["shortName"] == "ECB" and adm["Own"]["source"] is None
    one = (await env.c.get(f"{ADMIN}/articles/{adm['Imported']['id']}")).json()
    assert one["source"]["id"] == src["id"]
    assert items["Imported"]["source"] == {"id": src["id"], "name": "F", "shortName": "ECB", "color": "#112233", "website": "https://ecb.example"}
    detail = (await env.c.get(f"{PUBLIC}/articles/{items['Imported']['slug']}")).json()
    assert detail["source"]["shortName"] == "ECB"
    await env.c.delete(f"{ADMIN}/sources/{src['id']}")
    assert (await env.c.get(f"{PUBLIC}/articles/{items['Imported']['slug']}")).json()["source"] is None


async def test_multi_value_taxonomy_and_match(env):
    await make_article(env, "Eur", terms={"currency": ["EUR"], "country": ["MD"]})
    await make_article(env, "Usd", terms={"currency": ["USD"], "country": ["RO"]})
    await make_article(env, "Gbp", terms={"currency": ["GBP"], "country": ["MD"]})
    assert await public_titles(env, **{"taxonomy.currency": "EUR,usd"}) == ["Eur", "Usd"]
    assert await public_titles(env, **{"taxonomy.currency": "EUR,USD", "taxonomy.country": "MD"}) == ["Eur"]
    assert await public_titles(env, **{"taxonomy.currency": "EUR,USD", "taxonomy.country": "MD", "match": "all"}) == ["Eur"]
    assert await public_titles(env, **{"taxonomy.currency": "USD", "taxonomy.country": "MD", "match": "any"}) == ["Eur", "Gbp", "Usd"]
    assert await public_titles(env, **{"taxonomy.currency": "XXX", "taxonomy.country": "RO", "match": "any"}) == ["Usd"]
    res = await public(env, match="bad")
    assert res.status_code == 400 and res.json()["field"] == "match"


async def test_language_fallback_over_groups(env):
    srcs = {}
    for sid, lang, group in (("ecb-en", "en", "ecb"), ("ecb-ro", "ro", "ecb"), ("ecb-de", "de", "ecb"), ("solo-en", "en", None)):
        fields = {"id": sid, "language": lang, "feedUrl": f"https://f.example/{sid}.xml"}
        if group:
            fields["group"] = group
        srcs[sid] = await add_source(env, name=sid, **fields)
        env.feeds.inline[fields["feedUrl"]] = rss(item(sid, f"https://f.example/{sid}/1"))
        await fetch(env, srcs[sid])
    await make_article(env, "own-ro", language="ro")
    await make_article(env, "own-en", language="en")
    # ro: the group's ro source, the English ungrouped source via fallback, own ro article
    assert await public_titles(env, language="ro", languageFallback="en") == ["ecb-ro", "own-ro", "solo-en"]
    # de: the de source of the group; the ungrouped source has no de, falls back to en
    assert await public_titles(env, language="de", languageFallback="en") == ["ecb-de", "solo-en"]
    # fr: group falls back to en
    assert await public_titles(env, language="fr", languageFallback="en") == ["ecb-en", "solo-en"]
    # no fallback: plain language filter
    assert await public_titles(env, language="ro") == ["ecb-ro", "own-ro"]
    # no language in group and no fallback match: the group's first source by id (ecb-de)
    assert await public_titles(env, language="fr", languageFallback="es") == ["ecb-de", "solo-en"]
    # languageFallback alone does nothing
    assert len(await public_titles(env, languageFallback="en")) == 6



@pytest.mark.parametrize("headers", [{}, {"X-User": "ann", "X-Perms": ""}])
async def test_comment_list_varies_by_caller(env, headers):
    await env.c.post(f"{ADMIN}/articles", json={"kind": "article", "title": "V", "body": "x", "status": "published"})
    res = await env.c.get(f"{PUBLIC}/articles/v/comments", headers=headers)
    assert res.status_code == 200
    assert res.headers["vary"] == "Authorization, Cookie"
    if headers:
        assert res.headers["cache-control"] == "private, no-store"
