"""The flows of the demo site (the Node demo's ``demo-site-interactions.ts``): the four form flows, the page-published and site-published flows, the weekly
rebuild and the callback email.  Scoped to the site (``{plugin: "site", id}``), made once as ordinary flows (the Console edits them; a flow that exists
is left alone)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional


def _edge(from_: str, to: str, port: str = "out") -> dict:
    return {"id": "".join(c if c.isalnum() or c == "-" else "-" for c in f"{from_}-{to}-{port}"), "from": from_, "to": to, "port": port}


def _definitions(site_id: str, forms: dict[str, str], callback: Optional[str]) -> list[dict]:
    q = lambda value: f"'{value}'"  # noqa: E731
    d = "{{ trigger.data.data."
    end = {"id": "done", "type": "control.end", "config": {}}

    def when(form: Optional[str] = None) -> str:
        return f"data.siteId == {q(site_id)}" + (f" && data.formId == {q(form)}" if form else "")

    def submitted(form: str) -> dict:
        return {"id": "trigger", "type": "trigger.event", "config": {"event": "site:form-submitted", "filter": when(form)}}

    flows: list[dict] = [
        {"name": "site-demo-contact", "title": "Contact form: route by topic",
         "description": "Sales: captured email and a task in DEMO. Support: an urgent task. Other: a Console notification. Break: fails on purpose.",
         "permissions": ["site:forms", "messaging:send", "tasks:use"], "tasks": True,
         "nodes": [
             submitted(forms["contact"]),
             {"id": "topic", "type": "control.switch", "config": {"value": "trigger.data.data.topic", "cases": ["sales", "support", "break"]}},
             {"id": "email_sales", "type": "messaging.send", "config": {"channel": "email", "to": "sales@harbor.example", "subject": f"New sales message from {d}name }}}}",
                                                                      "body": f"{d}name }}}} <{d}email }}}}> wrote:\n\n{d}message }}}}"}},
             {"id": "task_sales", "type": "tasks.create", "config": {"project": "DEMO", "title": f"Answer {d}name }}}} (sales)", "description": f"{d}message }}}}\n\nFrom {d}email }}}}", "priority": "medium"}},
             {"id": "task_support", "type": "tasks.create", "config": {"project": "DEMO", "title": f"Support: {d}name }}}}", "description": f"{d}message }}}}\n\nFrom {d}email }}}}", "priority": "high"}},
             {"id": "tell", "type": "action.notify", "config": {"severity": "info", "title": f"Contact message from {d}name }}}}", "message": f"{d}message }}}}", "requiredPermission": "admin:access"}},
             {"id": "boom", "type": "control.fail", "config": {"message": 'The topic "break" fails on purpose: this run is meant to show a failed run.'}},
             end],
         "edges": [_edge("trigger", "topic"), _edge("topic", "email_sales", "case:sales"), _edge("email_sales", "task_sales"), _edge("task_sales", "done"),
                   _edge("topic", "task_support", "case:support"), _edge("task_support", "done"), _edge("topic", "boom", "case:break"), _edge("topic", "tell", "default"),
                   _edge("tell", "done")]},
        {"name": "site-demo-newsletter", "title": "Newsletter: welcome email after a minute",
         "description": "Waits one minute, then sends a welcome email through the capture provider.", "permissions": ["site:forms", "messaging:send"],
         "nodes": [submitted(forms["newsletter"]), {"id": "wait", "type": "control.wait", "config": {"duration": "1m"}},
                   {"id": "welcome", "type": "messaging.send", "config": {"channel": "email", "to": f"{d}email }}}}", "subject": "Welcome to the Harbor newsletter",
                                                                         "body": "Thank you for subscribing. This is the welcome email of the demo flow."}}, end],
         "edges": [_edge("trigger", "wait"), _edge("wait", "welcome"), _edge("welcome", "done")]},
        {"name": "site-demo-guestbook", "title": "Guestbook: a person approves",
         "description": "Opens an approval task in DEMO and waits. Done approves the entry (it shows on the page); Cancelled rejects it.",
         "permissions": ["site:forms", "tasks:use"], "tasks": True,
         "nodes": [
             submitted(forms["guestbook"]),
             {"id": "ask", "type": "tasks.create", "config": {"project": "DEMO", "title": f"Approve guestbook entry from {d}who }}}}",
                                                              "description": f"{d}message }}}}\n\nMove to Done to show it, to Cancelled to hide it.", "priority": "low"}},
             {"id": "wait", "type": "tasks.wait", "config": {"ref": "{{ steps.ask.output.ref }}", "category": "done", "timeout": "7d"}},
             {"id": "verdict", "type": "control.if", "config": {"condition": "steps.wait.output.status.name == 'Done'"}},
             {"id": "show", "type": "site.submission.set_status", "config": {"submission": "{{ trigger.data.submissionId }}", "status": "approved"}},
             {"id": "hide", "type": "site.submission.set_status", "config": {"submission": "{{ trigger.data.submissionId }}", "status": "rejected"}},
             end],
         "edges": [_edge("trigger", "ask"), _edge("ask", "wait"), _edge("wait", "verdict"), _edge("wait", "hide", "timeout"), _edge("wait", "hide", "deleted"),
                   _edge("verdict", "show", "true"), _edge("verdict", "hide", "false"), _edge("show", "done"), _edge("hide", "done")]},
        {"name": "site-demo-quote", "title": "Quote request: compute an estimate",
         "description": "Price per seat by plan (9, 29, 79) times the seats; the estimate goes by email and into the request, which is approved so the page lists it.",
         "permissions": ["site:forms", "messaging:send"],
         "nodes": [
             submitted(forms["quote"]),
             {"id": "price", "type": "control.set", "config": {"values": {"estimate": "{{ (trigger.data.data.product == 'enterprise' ? 79 : trigger.data.data.product == 'pro' ? 29 : 9) * number(trigger.data.data.seats) }}"}}},
             {"id": "email", "type": "messaging.send", "config": {"channel": "email", "to": f"{d}email }}}}", "subject": "Your Harbor quote",
                                                                   "body": f"Hello {d}name }}}}, {d}seats }}}} seats on the {d}product }}}} plan: {{{{ vars.estimate }}}} EUR per month."}},
             {"id": "write", "type": "site.submission.update", "config": {"submission": "{{ trigger.data.submissionId }}", "values": {"estimate": "{{ vars.estimate }} EUR per month"}}},
             {"id": "list", "type": "site.submission.set_status", "config": {"submission": "{{ trigger.data.submissionId }}", "status": "approved"}},
             end],
         "edges": [_edge("trigger", "price"), _edge("price", "email"), _edge("email", "write"), _edge("write", "list"), _edge("list", "done")]},
        {"name": "site-demo-published", "title": "Page published: notify and announce",
         "description": "When a page is published, everyone with admin:access gets a notification, and the announcement bar of the home page (the site text `announcement`) names the page.",
         "permissions": ["site:read", "site:edit"],
         "nodes": [
             {"id": "trigger", "type": "trigger.event", "config": {"event": "site:page-published", "filter": when()}},
             {"id": "tell", "type": "action.notify", "config": {"severity": "info", "title": "Page published: {{ trigger.data.title }}",
                                                               "message": "{{ trigger.data.path }} is live (revision {{ trigger.data.revision }}).", "requiredPermission": "admin:access"}},
             {"id": "announce", "type": "site.setting.set", "config": {"site": site_id, "name": "announcement", "value": "New on the site: {{ trigger.data.title }}"}},
             end],
         "edges": [_edge("trigger", "tell"), _edge("tell", "announce"), _edge("announce", "done")]},
        {"name": "site-demo-site-published", "title": "Site published: call a web address",
         "description": "When the site is published, an HTTP request goes to an allowed demo host (Open-Meteo); the run shows the answer.",
         "permissions": ["site:read", "http:request"],
         "nodes": [{"id": "trigger", "type": "trigger.event", "config": {"event": "site:published", "filter": when()}},
                   {"id": "call", "type": "action.http", "config": {"url": "https://api.open-meteo.com/v1/forecast?latitude=44.43&longitude=26.1&current_weather=true", "method": "GET"}}, end],
         "edges": [_edge("trigger", "call"), _edge("call", "done")]},
        {"name": "site-demo-rebuild", "title": "Rebuild the site every Monday",
         "description": "Every Monday at 03:00 the site is published again, so data lists are fresh. Run it now from the flow.", "permissions": ["site:publish"],
         "nodes": [{"id": "trigger", "type": "trigger.schedule", "config": {"cron": "0 3 * * 1"}},
                   {"id": "publish", "type": "site.publish", "config": {"site": site_id, "note": "Weekly rebuild"}}, end],
         "edges": [_edge("trigger", "publish"), _edge("publish", "done")]},
    ]
    if callback:
        flows.append({
            "name": "site-demo-callback-email", "title": "Request a callback: a captured email",
            "description": "The same press as the callback task: mails the capture inbox that somebody asked for a call.", "permissions": ["site:edit", "messaging:send"],
            "nodes": [{"id": "trigger", "type": "trigger.event", "config": {"event": "site:action-pressed", "filter": f"data.siteId == {q(site_id)} && data.actionId == {q(callback)}"}},
                      {"id": "email", "type": "messaging.send", "config": {"channel": "email", "to": "calls@harbor.example", "subject": "Callback requested",
                                                                            "body": 'Somebody pressed "{{ trigger.data.actionName }}" on {{ trigger.data.pagePath }}.'}}, end],
            "edges": [_edge("trigger", "email"), _edge("email", "done")]})
    return flows


async def seed_site_flows(flows_plugin: Any, tasks_plugin: Any, caller: Any, site: dict, forms: dict[str, str], callback: Optional[str]) -> None:
    """Makes the site flows that do not exist yet; one that cannot be made does not stop the others (the issue list says why)."""
    await flows_plugin.store.ready()
    service = flows_plugin.service
    for flow_def in _definitions(site["id"], forms, callback):
        try:
            flow = await flows_plugin.store.get_flow(flow_def["name"])
            if flow is None:
                created = await service.create(caller, {"name": flow_def["name"], "title": flow_def["title"], "description": flow_def["description"], "definition": {
                    "schema": 1, "nodes": flow_def["nodes"], "edges": flow_def["edges"], "permissions": flow_def["permissions"], "scope": {"plugin": "site", "id": site["id"]}}})
                await service.publish(caller, created["id"], {})
                await service.set_enabled(caller, created["id"], True)
                flow = await flows_plugin.store.get_flow(flow_def["name"])
            # A flow that makes tasks is a member of the project (a project admin may remove it)
            project = await tasks_plugin.store.get_project({"key": "DEMO"}) if flow_def.get("tasks") else None
            if flow and project:
                members = await tasks_plugin.store.get_members(project["id"])
                if not any(m["kind"] == "flow" and m["subjectId"] == flow["id"] for m in members):
                    await tasks_plugin.store.replace_members(project["id"], [*members, {"projectId": project["id"], "kind": "flow", "subjectId": flow["id"], "role": "member"}],
                                                             datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z")
        except Exception as err:  # noqa: BLE001
            print(f"demo: the site flow {flow_def['name']} was not made: {getattr(err, 'message', None) or err} {getattr(err, 'details', None) or getattr(err, 'issues', None) or ''}")
