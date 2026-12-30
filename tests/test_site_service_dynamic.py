"""Service-level checks of the dynamic data parts (item pages, data collections, public fields, data sets); the HTTP port of the
Node ``site-dynamic.test.ts`` comes later."""

import asyncio

import pytest

from qodalis_server_site.media_files import MemoryMediaFiles
from qodalis_server_site.memory_store import MemorySiteStore
from qodalis_server_site.model import SiteError
from qodalis_server_site.service import SYSTEM_CALLER, SiteService, SiteServiceOptions, change_of, item_address, single_statement


class Source:
    id = "content"

    async def collections(self):
        return [{"id": "articles", "label": "Articles", "keyField": "slug",
                 "fields": [{"name": "slug", "label": "Slug", "type": "text"}, {"name": "title", "label": "Title", "type": "text"}]}]

    async def rows(self, collection, limit):
        return [{"slug": "a", "title": "A"}]


class Services:
    def __init__(self, **items):
        self.items = items

    def get(self, name):
        return self.items.get(name)

    def names(self, prefix=""):
        return [n for n in self.items if n.startswith(prefix)]


def make(services=None):
    events = []

    async def publish_event(kind, data):
        events.append((kind, data))

    service = SiteService(SiteServiceOptions(store=MemorySiteStore(), files=MemoryMediaFiles(), services=services, publish_event=publish_event))
    return service, events


def run(coro):
    return asyncio.run(coro)


def test_change_of_and_item_address_and_single_statement():
    assert change_of("site.page.update") == {"kind": "page", "action": "update"}
    assert change_of("site.publish") == {"kind": "site", "action": "publish"}
    assert change_of("other") == {"kind": "site", "action": "other"}
    assert item_address("/blog/post") == "/blog/[key]" and item_address("/post") == "/[key]"
    assert single_statement(" select 1 ; ") == "select 1 "
    with pytest.raises(SiteError):
        single_statement("select ';'")


def test_data_collections_and_item_pages():
    async def go():
        service, _ = make(Services(**{"site.sources:content": Source()}))
        site = await service.create_site({"name": "S", "pathPrefix": "/s"}, SYSTEM_CALLER)
        assert site["dataCollections"] == []
        updated = await service.update_site(site["id"], {"dataCollections": ["content/articles", "content/articles"]}, SYSTEM_CALLER)
        assert updated["dataCollections"] == ["content/articles"]
        with pytest.raises(SiteError) as bad:
            await service.update_site(site["id"], {"dataCollections": ["nope"]}, SYSTEM_CALLER)
        assert bad.value.field == "dataCollections"
        listed = await service.list_collections(site["id"], {}, SYSTEM_CALLER)
        assert [(c["id"], c["allowed"]) for c in listed["items"]] == [("content/articles", True)]
        blog = await service.create_page(site["id"], {"title": "Blog", "slug": "blog"}, SYSTEM_CALLER)
        post = await service.create_page(site["id"], {"title": "Post", "slug": "post", "parentId": blog["id"], "kind": "item", "itemCollection": "content/articles"}, SYSTEM_CALLER)
        assert post["path"] == "/blog/[key]" and post["kind"] == "item" and post["itemCollection"] == "content/articles"
        for call in (
            service.create_page(site["id"], {"title": "Post2", "slug": "post2", "parentId": blog["id"], "kind": "item", "itemCollection": "content/articles"}, SYSTEM_CALLER),
            service.duplicate_page(post["id"], SYSTEM_CALLER),
        ):
            with pytest.raises(SiteError) as err:
                await call
            assert err.value.code == "item_page_exists"
        with pytest.raises(SiteError) as err:
            await service.create_page(site["id"], {"title": "Child", "parentId": post["id"]}, SYSTEM_CALLER)
        assert err.value.code == "invalid_parent"
        with pytest.raises(SiteError) as err:
            await service.update_page(site["homePageId"], {"revision": 1, "kind": "item", "itemCollection": "content/articles"}, SYSTEM_CALLER)
        assert err.value.code == "home_page"
        bundle = await service.bundle(site["id"], {"draft": True}, SYSTEM_CALLER)
        assert list(bundle["bundle"]["collections"]) == ["content/articles"]
        assert {p["path"]: p["kind"] for p in bundle["bundle"]["pages"]}["/blog/post"] == "item"

    run(go())


def test_datasets_need_the_explorer_and_public_fields_publish_the_event():
    async def go():
        service, events = make()
        with pytest.raises(SiteError) as err:
            await service.list_datasets({}, SYSTEM_CALLER)
        assert err.value.code == "no_data_explorer"
        site = await service.create_site({"name": "S", "pathPrefix": "/s"}, SYSTEM_CALLER)
        fields = [{"name": "name", "label": "Name", "type": "text"}, {"name": "id", "label": "Id", "type": "text"}]
        with pytest.raises(SiteError) as err:
            await service.create_form(site["id"], {"name": "F", "fields": fields, "publicFields": ["id"]}, SYSTEM_CALLER)
        assert err.value.field == "publicFields"
        form = await service.create_form(site["id"], {"name": "F", "fields": fields, "publicFields": ["name"]}, SYSTEM_CALLER)
        assert form["publicFields"] == ["name"]
        assert ("site:data-changed", {"source": "forms"}) in events

    run(go())


class FakeSource:
    def __init__(self, name):
        self.name = name


class FakeExplorer:
    def __init__(self, allow=True):
        self.allow = allow

    def sources(self):
        return [FakeSource("db")]

    def can_query(self, caller, source):
        return self.allow


def test_dataset_rules():
    async def go():
        explorer = FakeExplorer()
        service, events = make(Services(**{"data-explorer": explorer}))
        body = {"id": "people", "name": "People", "source": "db", "query": "select name from t;",
                "fields": [{"name": "name", "type": "text"}], "keyField": "name"}
        for change, code in (({"id": "A_b"}, None), ({"source": "nope"}, "unknown_source"), ({"query": "select 1; select 2"}, None),
                             ({"keyField": "zzz"}, None), ({"fields": []}, None)):
            with pytest.raises(SiteError) as err:
                await service.create_dataset({**body, **change}, SYSTEM_CALLER)
            assert err.value.status == 400 and (code is None or err.value.code == code)
        created = await service.create_dataset(body, SYSTEM_CALLER)
        assert created["collection"] == "datasets/people" and created["query"] == "select name from t" and created["fields"][0]["label"] == "name"
        assert ("site:data-changed", {"source": "datasets", "collection": "people"}) in events
        with pytest.raises(SiteError) as err:
            await service.create_dataset(body, SYSTEM_CALLER)
        assert (err.value.status, err.value.code) == (409, "conflict")
        explorer.allow = False
        with pytest.raises(SiteError) as err:
            await service.update_dataset("people", {"name": "P"}, SYSTEM_CALLER)
        assert (err.value.status, err.value.code) == (403, "source_forbidden")
        explorer.allow = True
        assert (await service.update_dataset("people", {"name": "P"}, SYSTEM_CALLER))["name"] == "P"
        await service.delete_dataset("people", SYSTEM_CALLER)
        with pytest.raises(SiteError) as err:
            await service.get_dataset("people", SYSTEM_CALLER)
        assert err.value.status == 404

    run(go())
