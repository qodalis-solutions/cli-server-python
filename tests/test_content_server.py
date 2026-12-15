"""Content plugin on a real server: mounting (admin API, public API, module, permissions, MCP), jobs (scheduled publishing, one
import job per source, sources given in code), terminal commands, MCP tools, and a server protected by the users plugin
(anonymous public reads, signed-in comments)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from typing import Any

import pytest
from fastapi.testclient import TestClient

from qodalis_cli import CliMcpOptions, CliServerOptions, create_cli_server
from qodalis_cli_content import CliContentBuilder
from qodalis_cli_databases import CliDatabasesBuilder, CliMigrationDatabaseOptions, sqlite_connection
from qodalis_cli_jobs import CliJobsBuilder

from .command_helpers import add_users, protect, run_command, sub_permissions
from .content_helpers import ADMIN, PUBLIC, Clock, Feeds

RSS = "https://ecb.example/feed.xml"
MCP = "/api/qcli/mcp"


def server(*, jobs: bool = True, jobs_first: bool = True, protected: bool = False, mcp: Any = True, sources: bool = True, db: bool = False, clock: Clock | None = None):
    result = create_cli_server(CliServerOptions(mcp=mcp))
    users = protect(result) if protected else None
    feeds = Feeds({RSS: "rss.xml"})
    builder = CliContentBuilder().set_fetcher(feeds).set_clock((clock or Clock()).now)
    if db:
        databases = CliDatabasesBuilder().add_database("main", CliMigrationDatabaseOptions(
            sqlite_connection(sqlite3.connect(":memory:", check_same_thread=False)))).build()
        result.mount_plugin(databases)
        builder.use_database(databases, "main")
    if sources:
        builder.add_source(id="ecb", name="ECB", feed_url=RSS, interval_minutes=15, require_approval=True, terms={"currencies": ["EUR"]})
    plugin = builder.build()
    if jobs and jobs_first:
        result.mount_plugin(CliJobsBuilder().build())
    result.mount_plugin(plugin)
    if jobs and not jobs_first:
        result.mount_plugin(CliJobsBuilder().build())
    return result, plugin, users, feeds


def test_mounting_registers_routes_module_permissions_and_the_capabilities_filters():
    result, plugin, _, _ = server()
    with TestClient(result.app) as client:
        assert client.get(f"{ADMIN}/stats").status_code == 200
        assert client.get(f"{PUBLIC}/articles").json() == {"items": [], "total": 0}
        assert client.get("/api/qcli/capabilities").json()["jobs"]["filters"] == ["search", "status", "tag", "group", "runStatus", "jobState"]
    assert result.registry.find_processor("content") is not None
    names = {p.name for p in result.builder.permissions.all()}
    assert {"content:read", "content:write", "content:publish", "content:sources", "comments:moderate", "content:admin"} <= names
    assert PUBLIC in result.cli_route_prefixes and f"{PUBLIC}/*" in result.public_cli_routes
    assert [p.path for p in result.route_permissions if p.path.startswith(ADMIN)][0] == ADMIN


def test_jobs_scheduled_publishing_and_one_import_job_per_source():
    clock = Clock()
    result, plugin, _, feeds = server(clock=clock)
    with TestClient(result.app) as client:
        jobs = {j["id"]: j for j in client.get("/api/v1/qcli/jobs").json()}
        # The first request prepared the plugin: code sources are upserted and their jobs registered
        client.get(f"{ADMIN}/stats")
        jobs = {j["id"]: j for j in client.get("/api/v1/qcli/jobs").json()}
        assert {"content-publish-scheduled", "content-import:ecb"} <= set(jobs)
        assert jobs["content-publish-scheduled"]["interval"] == "1m" and jobs["content-import:ecb"]["interval"] == "15m"
        assert jobs["content-import:ecb"]["group"] == "content" and "import" in jobs["content-import:ecb"]["tags"]
        source = client.get(f"{ADMIN}/sources/ecb").json()
        assert source["intervalMinutes"] == 15 and source["requireApproval"] is True and source["terms"] == {"currencies": ["EUR"]}
        # Triggering the job imports, with the counts as the run's properties
        assert client.post("/api/v1/qcli/jobs/content-import:ecb/trigger").status_code == 200
        for _ in range(50):
            runs = client.get("/api/v1/qcli/jobs/executions", params={"job": "content-import:ecb"}).json()["items"]
            if runs and runs[0]["status"] != "running":
                break
            client.portal.call(asyncio.sleep, 0.05)
        assert runs[0]["status"] == "completed" and runs[0]["properties"] == {"fetched": 4, "added": 2, "skipped": 2}
        assert client.get(f"{ADMIN}/articles", params={"status": "draft"}).json()["total"] == 2
        # Scheduled publishing is a job too
        a = client.post(f"{ADMIN}/articles", json={"kind": "article", "title": "Soon", "status": "scheduled", "publishAt": "2026-12-14T10:30:00Z"}).json()
        clock.advance(hours=1)
        assert client.post("/api/v1/qcli/jobs/content-publish-scheduled/trigger").status_code == 200
        for _ in range(50):
            if client.get(f"{ADMIN}/articles/{a['id']}").json()["status"] == "published":
                break
            client.portal.call(asyncio.sleep, 0.05)
        assert client.get(f"{ADMIN}/articles/{a['id']}").json()["status"] == "published"
        # A source made later gets its job, a deleted one is removed
        client.post(f"{ADMIN}/sources", json={"id": "late", "name": "Late", "feedUrl": RSS, "intervalMinutes": 30})
        ids = {j["id"]: j for j in client.get("/api/v1/qcli/jobs").json()}
        assert ids["content-import:late"]["interval"] == "30m"
        client.put(f"{ADMIN}/sources/late", json={"intervalMinutes": 45})
        assert {j["id"]: j for j in client.get("/api/v1/qcli/jobs").json()}["content-import:late"]["interval"] == "45m"
        client.delete(f"{ADMIN}/sources/late")
        assert "content-import:late" not in {j["id"] for j in client.get("/api/v1/qcli/jobs").json()}


def test_the_jobs_plugin_mounted_after_the_content_plugin_gets_the_jobs_too():
    result, _, _, _ = server(jobs_first=False)
    with TestClient(result.app) as client:
        client.get(f"{ADMIN}/stats")
        ids = {j["id"] for j in client.get("/api/v1/qcli/jobs").json()}
        assert {"content-publish-scheduled", "content-import:ecb"} <= ids


def test_sources_in_code_win_for_the_fields_they_set_and_keep_the_last_fetch():
    result, plugin, _, _ = server(sources=False)
    with TestClient(result.app) as client:
        client.post(f"{ADMIN}/sources", json={"id": "ecb", "name": "Made in the Console", "feedUrl": RSS, "summaryLength": 100})
        client.post(f"{ADMIN}/sources/ecb/fetch")
        fetched_at = client.get(f"{ADMIN}/sources/ecb").json()["lastFetchedAt"]
        assert fetched_at
    # A new server on the same store, the host now has the source in code
    store = plugin.service.store
    result2 = create_cli_server()
    again = CliContentBuilder().use_store(store).set_fetcher(Feeds({RSS: "rss.xml"})).add_source(id="ecb", name="From code", feed_url=RSS, allow_images=True).build()
    result2.mount_plugin(again)
    with TestClient(result2.app) as client:
        source = client.get(f"{ADMIN}/sources/ecb").json()
    assert source["name"] == "From code" and source["allowImages"] is True and source["summaryLength"] == 100
    assert source["lastFetchedAt"] == fetched_at


def test_without_the_jobs_plugin_everything_still_works_inline():
    result, plugin, _, _ = server(jobs=False)
    with TestClient(result.app) as client:
        assert client.post(f"{ADMIN}/sources/ecb/fetch").json() == {"fetched": 4, "added": 2, "skipped": 2}
        assert client.post(f"{ADMIN}/articles", json={"kind": "article", "title": "x"}).status_code == 201


def test_database_store_through_the_databases_plugin_on_a_server():
    result, plugin, _, _ = server(db=True)
    with TestClient(result.app) as client:
        assert client.post(f"{ADMIN}/sources/ecb/fetch").json()["added"] == 2
        listing = client.get("/api/v1/qcli/databases/main/migrations").json()
        states = [(m["source"], m["status"]) for m in (listing if isinstance(listing, list) else listing["migrations"])]
        assert ("qcli-content", "applied") in states


# -- commands ---------------------------------------------------------------------------------------------------------


def test_command_permissions_per_subcommand():
    result, _, _, _ = server()
    root = result.registry.find_processor("content")
    perms = {p.command: {c.command: c.required_permissions for c in (p.processors or [])} for p in root.processors if p.processors}
    assert perms["articles"] == {"list": ["content:read"], "show": ["content:read"], "publish": ["content:publish"],
                                 "hide": ["content:write"], "rm": ["content:admin"]}
    assert perms["sources"] == {"list": ["content:sources"], "fetch": ["content:sources"]}
    assert perms["comments"] == {"queue": ["comments:moderate"], "approve": ["comments:moderate"], "spam": ["comments:moderate"],
                                 "rm": ["comments:moderate"]}
    assert next(p for p in root.processors if p.command == "stats").required_permissions == ["content:read"]


def test_commands_list_show_publish_hide_rm_sources_comments_and_stats():
    result, plugin, _, _ = server()
    with TestClient(result.app) as client:
        client.put(f"{ADMIN}/settings", json={"allowGuests": True})
        assert run_command(client, result, "content sources list").plain.count("ecb") >= 1
        fetched = run_command(client, result, "content sources fetch ecb")
        assert "ecb: fetched 4, added 2, skipped 2" in fetched.plain
        listed = run_command(client, result, "content articles list --status draft --source ecb")
        assert listed.status == 200 and "ECB keeps rates unchanged" in listed.plain
        data = json.loads(run_command(client, result, "content articles list --source ecb --json --take 1").text)
        assert data["total"] == 2 and len(data["items"]) == 1
        second = json.loads(run_command(client, result, "content articles list --source ecb --json --skip 1 --take 1").text)
        assert second["items"][0]["id"] != data["items"][0]["id"]
        assert "needle" not in run_command(client, result, "content articles list --q rates").plain.lower() and \
            "rates" in run_command(client, result, "content articles list --q rates").plain.lower()
        ids = [i["id"] for i in data["items"]] + [second["items"][0]["id"]]
        shown = run_command(client, result, f"content articles show {ids[0]}")
        assert "ECB keeps rates unchanged" in shown.plain or "Țara" in shown.plain
        assert "Published" in run_command(client, result, f"content articles publish {ids[0]} {ids[1]}").plain
        assert client.get(f"{PUBLIC}/articles").json()["total"] == 2
        assert "Hid" in run_command(client, result, f"content articles hide {ids[0]}").plain
        assert client.get(f"{ADMIN}/articles/{ids[0]}").json()["status"] == "hidden"
        missing = run_command(client, result, "content articles publish nope")
        assert missing.exit_code == 1 and "article not found" in missing.plain
        deleted = run_command(client, result, f"content articles rm {ids[1]} --yes")
        assert "Deleted" in deleted.plain and client.get(f"{ADMIN}/articles/{ids[1]}").status_code == 404
        # Comments
        slug = client.post(f"{ADMIN}/articles", json={"kind": "article", "title": "Talk", "status": "published"}).json()["slug"]
        comment = client.post(f"{PUBLIC}/articles/{slug}/comments", json={"body": "please moderate me", "authorName": "Gus"}).json()
        # (the terminal user is anonymous on this server, so the guest comment is pending)
        assert comment["status"] == "pending"
        queue = run_command(client, result, "content comments queue")
        assert "please moderate me" in queue.plain and "Gus" in queue.plain
        assert comment["id"] in json.loads(run_command(client, result, "content comments queue --json").text)["items"][0]["id"]
        assert "Approved 1" in run_command(client, result, f"content comments approve {comment['id']}").plain
        assert "No comments to moderate" in run_command(client, result, "content comments queue").plain
        assert "Marked as spam 1" in run_command(client, result, f"content comments spam {comment['id']}").plain
        assert "Deleted 1" in run_command(client, result, f"content comments rm {comment['id']}").plain
        stats = run_command(client, result, "content stats")
        assert "pending comments" in stats.plain and "last import" in stats.plain
        assert json.loads(run_command(client, result, "content stats --json").text)["articles"]["published"] == 1


def test_commands_on_a_protected_server_need_the_subcommand_permission():
    result, plugin, users, _ = server()
    users = protect(result)
    with TestClient(result.app) as client:
        tokens = add_users(client, {"reader": ["content:read", "commands:execute"], "mod": ["comments:moderate", "commands:execute"],
                                            "pub": ["content:read", "content:publish", "commands:execute"]})
        a = client.post(f"{ADMIN}/articles", headers={"Authorization": f"Bearer {tokens['root']}"}, json={"kind": "article", "title": "Perm"}).json()
        assert run_command(client, result, "content articles list", tokens["reader"]).status == 200
        assert "Perm" in run_command(client, result, "content articles list", tokens["reader"]).plain
        denied = run_command(client, result, f"content articles publish {a['id']}", tokens["reader"])
        assert denied.status == 403 or "permission" in denied.plain.lower()
        assert client.get(f"{ADMIN}/articles/{a['id']}", headers={"Authorization": f"Bearer {tokens['root']}"}).json()["status"] == "draft"
        run_command(client, result, f"content articles publish {a['id']}", tokens["pub"])
        assert client.get(f"{ADMIN}/articles/{a['id']}", headers={"Authorization": f"Bearer {tokens['root']}"}).json()["status"] == "published"
        refused = run_command(client, result, "content comments queue", tokens["reader"])
        assert refused.status == 403 or "permission" in refused.plain.lower()
        assert run_command(client, result, "content comments queue", tokens["mod"]).status == 200


# -- MCP --------------------------------------------------------------------------------------------------------------


class Rpc:
    def __init__(self, client: TestClient, token: str | None = None) -> None:
        self.client, self.token, self.n = client, token, 0

    def rpc(self, method: str, params: Any = None) -> dict:
        self.n += 1
        headers = {"Accept": "application/json, text/event-stream"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        body = {"jsonrpc": "2.0", "id": self.n, "method": method, **({"params": params} if params is not None else {})}
        return self.client.post(MCP, headers=headers, json=body).json()

    def tools(self) -> dict[str, Any]:
        return {t["name"]: t for t in self.rpc("tools/list", {})["result"]["tools"] if t["name"].startswith("content_")}

    def call(self, name: str, args: Any = None) -> dict:
        reply = self.rpc("tools/call", {"name": name, "arguments": args or {}})
        # A tool the caller's permissions do not allow is unknown to them
        return reply["result"] if "result" in reply else {"isError": True, "error": reply["error"]}


MUTATING = ["content_articles_update_status", "content_comments_moderate", "content_sources_fetch"]
READING = ["content_articles_list", "content_article_get", "content_comments_queue"]


def test_mcp_tools_listed_with_read_only_hints_and_permissions():
    result, _, _, _ = server()
    with TestClient(result.app) as client:
        tools = Rpc(client).tools()
    # (the commands are MCP tools too, under names such as content_articles_show; the structured tools win a name clash)
    assert set(MUTATING + READING) <= set(tools)
    for name in READING:
        assert tools[name]["annotations"] == {"readOnlyHint": True}
    for name in MUTATING:
        assert not (tools[name].get("annotations") or {}).get("readOnlyHint")


def test_mcp_read_only_mode_leaves_the_changing_tools_out():
    result, _, _, _ = server(mcp=CliMcpOptions(read_only=True))
    with TestClient(result.app) as client:
        tools = Rpc(client).tools()
        assert set(READING) <= set(tools) and not set(MUTATING) & set(tools)


def test_mcp_tools_work():
    result, plugin, _, _ = server()
    with TestClient(result.app) as client:
        c = Rpc(client)
        assert c.call("content_sources_fetch", {"id": "ecb"})["structuredContent"] == {"fetched": 4, "added": 2, "skipped": 2}
        listing = c.call("content_articles_list", {"status": "draft", "source": "ecb", "size": 1})["structuredContent"]
        assert listing["total"] == 2 and len(listing["items"]) == 1
        article_id = listing["items"][0]["id"]
        got = c.call("content_article_get", {"id": article_id})["structuredContent"]
        assert got["id"] == article_id and got["kind"] == "link" and "body" in got
        assert c.call("content_article_get", {"id": got["slug"]})["structuredContent"]["id"] == article_id
        missing = c.call("content_article_get", {"id": "nope"})
        assert missing["isError"] is True and "not found" in missing["content"][0]["text"]
        updated = c.call("content_articles_update_status", {"id": article_id, "status": "published"})["structuredContent"]
        assert updated["status"] == "published"
        assert c.call("content_articles_update_status", {"id": article_id, "status": "bogus"})["isError"] is True
        scheduled = c.call("content_articles_update_status", {"id": article_id, "status": "scheduled", "publishAt": "2027-01-01T00:00:00Z"})
        assert scheduled["structuredContent"]["status"] == "scheduled"
        slug = client.post(f"{ADMIN}/articles", json={"kind": "article", "title": "MCP talk", "status": "published"}).json()["slug"]
        client.put(f"{ADMIN}/settings", json={"allowGuests": True})
        comment = client.post(f"{PUBLIC}/articles/{slug}/comments", json={"body": "hello", "authorName": "Guest"}).json()
        queue = c.call("content_comments_queue")["structuredContent"]
        assert queue["total"] == 1 and queue["items"][0]["id"] == comment["id"]
        assert c.call("content_comments_moderate", {"ids": [comment["id"]], "action": "approve"})["structuredContent"] == {"updated": 1}
        assert c.call("content_comments_moderate", {"ids": [comment["id"]], "action": "x"})["isError"] is True
        assert c.call("content_comments_queue", {"status": "approved"})["structuredContent"]["total"] == 1


def test_mcp_tools_check_permissions_on_a_protected_server():
    result, plugin, _, _ = server()
    protect(result)
    with TestClient(result.app) as client:
        tokens = add_users(client, {"reader": ["content:read", "commands:execute"], "mod": ["comments:moderate", "commands:execute"]})
        c = Rpc(client, tokens["reader"])
        assert c.call("content_articles_list")["isError"] is False
        denied = c.call("content_comments_queue")
        assert denied["isError"] is True
        assert c.call("content_articles_update_status", {"id": "x", "status": "published"})["isError"] is True
        assert Rpc(client, tokens["mod"]).call("content_comments_queue")["isError"] is False


# -- a server protected by the users plugin ---------------------------------------------------------------------------


def test_protected_server_public_api_is_anonymous_admin_is_not_and_signed_in_readers_are_recognized():
    result, plugin, users, _ = server()
    protect(result)
    with TestClient(result.app) as client:
        tokens = add_users(client, {"mod": ["comments:moderate", "content:read", "content:write", "content:publish"], "reader": ["profile:read"]})
        root = {"Authorization": f"Bearer {tokens['root']}"}
        # Admin: signed in only, and by permission
        assert client.get(f"{ADMIN}/stats").status_code == 401
        assert client.get(f"{ADMIN}/stats", headers={"Authorization": f"Bearer {tokens['reader']}"}).status_code == 403
        assert client.get(f"{ADMIN}/stats", headers=root).status_code == 200
        art = client.post(f"{ADMIN}/articles", headers=root, json={"kind": "article", "title": "Open", "status": "published"}).json()
        # Public: no sign-in, every method that is public
        assert client.get(f"{PUBLIC}/articles").status_code == 200
        assert client.get(f"{PUBLIC}/feed.xml").status_code == 200
        assert client.get(f"{PUBLIC}/articles/open").json()["title"] == "Open"
        # A guest cannot comment (setting off), a signed-in reader can and is held for moderation, a moderator is approved
        assert client.post(f"{PUBLIC}/articles/open/comments", json={"body": "hi", "authorName": "G"}).status_code == 401
        as_reader = client.post(f"{PUBLIC}/articles/open/comments", headers={"Authorization": f"Bearer {tokens['reader']}"}, json={"body": "hi"})
        assert as_reader.status_code == 201 and as_reader.json()["status"] == "pending" and as_reader.json()["authorName"] == "reader"
        as_mod = client.post(f"{PUBLIC}/articles/open/comments", headers={"Authorization": f"Bearer {tokens['mod']}"}, json={"body": "ok"})
        assert as_mod.json()["status"] == "approved"
        # The reader sees their own pending comment; anonymous sees the approved one only
        own = client.get(f"{PUBLIC}/articles/open/comments", headers={"Authorization": f"Bearer {tokens['reader']}"}).json()
        assert own["total"] == 2
        assert client.get(f"{PUBLIC}/articles/open/comments").json()["total"] == 1
        # A bad token on a public route is simply anonymous
        assert client.get(f"{PUBLIC}/articles/open", headers={"Authorization": "Bearer nonsense"}).status_code == 200
        # The author edits their own comment
        edit = client.patch(f"{PUBLIC}/comments/{as_reader.json()['id']}", headers={"Authorization": f"Bearer {tokens['reader']}"}, json={"body": "edited"})
        assert edit.status_code == 200 and edit.json()["body"] == "edited"
        assert art["id"]
