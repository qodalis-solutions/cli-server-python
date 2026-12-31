"""The world of the site actions tests (port of ``world()`` of the Node ``site-actions.test.ts``): the site, tasks and flows plugins mounted on one server, a site
``Shop`` with a published home page and a page ``Pricing``, helpers to press a button, to read the runs of a flow and to wait for one."""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any, Callable, Optional

from qodalis_server_flows import QdFlowsBuilder, SYSTEM_CALLER as FLOWS_SYSTEM
from qodalis_server_tasks import QdTasksBuilder, SYSTEM_CALLER as TASKS_SYSTEM

from .site_helpers import PUBLIC, Api, publish, start_site

HOST = "shop.example.com"
FLOWS = "/api/v1/qd/flows"


class FakeScheduler:
    """What the flows plugin needs of the jobs scheduler to offer schedule triggers."""

    def __init__(self) -> None:
        self.registrations: dict[str, Any] = {}

    def register(self, job: Any, options: Any) -> str:
        self.registrations[options.id] = job
        return options.id

    async def unregister(self, job_id: str) -> bool:
        return self.registrations.pop(job_id, None) is not None

    async def update_options(self, *_a: Any, **_k: Any) -> None:
        return None


class World:
    def __init__(self, kind: str = "memory") -> None:
        self.notified: list[Any] = []
        notes = SimpleNamespace(notify=lambda n: self.notified.append(n), resolve=lambda *a, **k: True, resolve_missing=lambda *a, **k: 0, get=lambda *a, **k: None)
        self.flows = QdFlowsBuilder().use_memory().set_console_dir(False).set_notifications(lambda: notes).set_scheduler(FakeScheduler()).build()
        self.tasks = QdTasksBuilder().use_memory().background(False).set_console_dir(False).build()
        self.h = start_site(kind, server={"allowed_hosts": [HOST]}, base_url=f"http://{HOST}", also=[self.tasks, self.flows])
        self.a = Api(self.h)
        self.client = self.h.client
        self.service = self.h.plugin.service
        self.call(lambda: self.tasks.ready())
        self.call(lambda: self.tasks.service.create_project(TASKS_SYSTEM, {"key": "DEMO", "name": "Demo project"}))
        self.make_admin("DEMO")
        self.site = self.a.site(name="Shop", pathPrefix="/shop")
        self.page = self.a.page(self.site["id"], title="Pricing", slug="pricing")
        publish(self.a, self.site["id"], [self.site["homePageId"]])

    def dispose(self) -> None:
        self.h.dispose()

    # -- the loop of the app
    def call(self, fn: Callable[[], Any]) -> Any:
        return self.client.portal.call(fn)

    def make_admin(self, key: str) -> None:
        async def go() -> None:
            from datetime import datetime, timezone

            project = await self.tasks.store.get_project({"key": key})
            await self.tasks.store.replace_members(project["id"], [{"projectId": project["id"], "kind": "user", "subjectId": "owner", "role": "admin"}], datetime.now(timezone.utc).isoformat())

        self.call(go)

    def members(self, key: str) -> list[dict]:
        return self.call(lambda: self.tasks.service.get_members(TASKS_SYSTEM, key))["items"]

    # -- the admin API
    def recipe(self, **extra: Any) -> Any:
        body = {"recipe": "notify-me", "params": {"message": "Someone wants a callback"}, "target": {"kind": "button", "pageId": self.page["id"], "blockId": "cta", "field": "primaryLink"},
                "name": "Request a callback", **extra}
        return self.a.post(f"/sites/{self.site['id']}/actions/from-recipe", body)

    def made(self, **extra: Any) -> dict:
        res = self.recipe(**extra)
        assert res.status_code == 201, res.text
        return res.json()

    def set_blocks(self, blocks: list) -> None:
        current = self.a.get(f"/pages/{self.page['id']}").json()
        res = self.a.put(f"/pages/{self.page['id']}", {"revision": current["revision"], "document": {"version": 1, "blocks": blocks}})
        assert res.status_code == 200, res.text

    def action_url(self, action_id: str) -> str:
        return f"{PUBLIC}/sites/{self.site['id']}/actions/{action_id}"

    def sid(self) -> str:
        return self.site["id"]

    # -- the public press
    def press(self, action_id: str, body: Optional[dict] = None, headers: Optional[dict] = None, site_id: Optional[str] = None) -> Any:
        sent = {"Origin": f"https://{HOST}", "Accept": "application/json", **(headers or {})}
        url = f"{PUBLIC}/sites/{site_id or self.site['id']}/actions/{action_id}"
        return self.client.post(url, data=body or {}, headers=sent, follow_redirects=False)

    # -- the flows plugin
    def flow(self, flow_id: str) -> dict:
        return self.client.get(f"{FLOWS}/{flow_id}").json()

    def runs_of(self, flow_id: str) -> list[dict]:
        return self.client.get(f"{FLOWS}/runs?flow={flow_id}&size=50").json().get("items", [])

    def run(self, run_id: str) -> dict:
        return self.client.get(f"{FLOWS}/runs/{run_id}").json()

    def until(self, read: Callable[[], Any], seconds: float = 8) -> Any:
        end = time.time() + seconds
        while time.time() < end:
            value = read()
            if value:
                return value
            time.sleep(0.03)
        return None

    def completed_run(self, flow_id: str) -> Optional[dict]:
        return self.until(lambda: next((r for r in self.runs_of(flow_id) if r["status"] == "completed"), None))

    def system_flow(self, name: str, definition: dict, enable: bool = True) -> dict:
        async def go() -> dict:
            flow = await self.flows.service.create(FLOWS_SYSTEM, {"name": name, "definition": definition})
            try:
                await self.flows.service.publish(FLOWS_SYSTEM, flow["id"], {})
            except Exception as err:  # noqa: BLE001
                raise AssertionError(f"{err} {getattr(err, 'details', None)}") from None
            if enable:
                await self.flows.service.set_enabled(FLOWS_SYSTEM, flow["id"], True)
            return flow

        return self.call(go)

    def event_definition(self, event: str, filter_: str, steps: Optional[list] = None, permissions: Optional[list] = None) -> dict:
        nodes = [{"id": "trigger", "type": "trigger.event", "config": {"event": event, "filter": filter_}}, *(steps or []), {"id": "done", "type": "control.end", "config": {}}]
        return {"schema": 1, "permissions": permissions or ["site:read", "site:edit"], "scope": {"plugin": "site", "id": self.site["id"]}, "nodes": nodes,
                "edges": [{"id": f"e{i}", "from": n["id"], "to": nodes[i + 1]["id"], "port": "out"} for i, n in enumerate(nodes[:-1])]}


def caller(permissions: Optional[Callable[[str], bool]] = None, name: str = "p") -> Any:
    """A caller of the service (a person who holds what ``permissions`` says; all when none)."""
    from qodalis_server_site.service_base import SiteCaller

    return SiteCaller(name=name, user_id=name, signed_in=True, can=permissions or (lambda _p: True))
