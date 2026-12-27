"""What the demo adds to the flows plugin in code: the host step ``demo.roll_dice``, a code flow, two custom actions, and the people the example
flows' tasks go to."""

from __future__ import annotations

import random
from typing import Any

from qodalis_cli_server_abstractions import FlowStepPort, FlowStepType


async def _roll(ctx: Any) -> Any:
    sides = ctx.config.get("sides")
    sides = sides if isinstance(sides, int) and not isinstance(sides, bool) else 6
    return FlowStepPort(port="out", output={"value": random.randint(1, sides)})


#: ``demo.roll_dice``: rolls a die with ``sides`` sides (default 6) and answers ``{value}``.  Pure, so the engine runs it inline.
ROLL_DICE_STEP = FlowStepType(
    type="demo.roll_dice", title="Roll the dice", group="Demo", ports=["out"], inline=True,
    config_schema={"type": "object", "properties": {"sides": {"type": "integer", "title": "Sides", "description": "How many sides the die has (2 to 100)", "minimum": 2, "maximum": 100}}},
    output_schema={"type": "object", "properties": {"value": {"type": "integer"}}}, execute=_roll)

#: A flow written in code (``add_flow``): read-only in the Console, origin ``code``.
HELLO_FROM_CODE_FLOW = {
    "name": "hello-from-code", "title": "Hello from code", "description": 'A flow the demo host adds in code: it shows the origin "code".',
    "trigger": {"type": "manual"},
    "steps": [{"id": "say", "type": "notify", "title": "Hello from code", "message": "This flow lives in demo/demo_flows.py."}],
}

#: Custom actions added in code (``add_action``): the step types ``custom.greet`` and ``custom.create_account`` (the employee-onboarding flow uses it).
GREET_ACTION = {
    "name": "greet", "title": "Greet someone", "description": "Says hello with a terminal command.", "icon": "👋", "group": "Demo",
    "inputs": [{"name": "name", "title": "Name", "type": "string", "required": True, "default": "world"}],
    "permissions": ["commands:execute"],
    "run": {"type": "command", "commands": ["echo Hello, {{ input.name }}"]}, "output": {"greeting": "{{ result.text }}"},
}
CREATE_ACCOUNT_ACTION = {
    "name": "create_account", "title": "Create an account", "description": "Creates the account of a new employee (the demo only echoes it).", "icon": "🪪", "group": "Demo",
    "inputs": [{"name": "name", "title": "Name", "type": "string", "required": True}, {"name": "email", "title": "Email", "type": "string", "required": True},
               {"name": "team", "title": "Team", "type": "string", "default": "general"}],
    "permissions": ["commands:execute"],
    "run": {"type": "command", "commands": ["echo create-account {{ input.email }} team={{ input.team }}"]}, "output": {"account": "{{ input.email }}", "team": "{{ input.team }}"},
}


async def seed_demo_people(users_plugin: Any) -> None:
    """The example flows' tasks go to the groups finance and it: two demo users on every start (the users plugin keeps its data in memory here).  Demo-only
    passwords: ann and bob both use ``demo``.  ann is in finance, bob is in it, and root is in both next to admin."""
    # admin:access is the demo's server access permission: without it ann and bob could not sign in to try their tasks
    tasks = ["admin:access", "commands:execute", "flows:read", "flows:tasks", "tasks:use"]
    for name in ("finance", "it"):
        if await users_plugin.group_store.get_group(name) is None:
            await users_plugin.group_store.create_group(name, f"Demo group for the example flows' tasks ({name})", tasks)
    for name, group in (("ann", "finance"), ("bob", "it")):
        if await users_plugin.user_store.get_user(name) is not None:
            continue
        user = await users_plugin.user_store.create_user(name, f"{name}@demo.local", [group])
        await users_plugin.auth_service.set_password(user.id, "demo")
    root = await users_plugin.user_store.get_user("root")
    if root is not None:
        groups = list(dict.fromkeys([*root.groups, "finance", "it"]))
        if len(groups) != len(root.groups):
            await users_plugin.user_store.update_user(root.id, groups=groups)


async def seed_demo_tasks(tasks_plugin: Any, caller: Any) -> None:
    """The project DEMO with a few tasks, made when the tasks database holds no project yet (anyone with ``tasks:use`` sees it)."""
    from datetime import datetime, timedelta, timezone

    await tasks_plugin.ready()
    service = tasks_plugin.service
    if (await service.list_projects(caller, {"archived": "all", "size": 1}))["total"] > 0:
        return
    await service.create_project(caller, {"key": "DEMO", "name": "Demo project", "description": "A few tasks to try the board, the list and My work."})
    statuses = (await service.list_statuses(caller, "DEMO"))["items"]

    def status(name: str) -> str:
        return next(s["id"] for s in statuses if s["name"] == name)

    bug = await service.add_label(caller, "DEMO", {"name": "bug", "color": "#ef4444"})
    due = (datetime.now(timezone.utc) + timedelta(days=3)).strftime("%Y-%m-%d")
    seed = [
        {"title": "Write the welcome page", "priority": "high", "description": "Short and friendly."},
        {"title": "Fix the sign-in redirect", "priority": "urgent", "labels": [bug["id"]], "statusId": status("In progress")},
        {"title": "Review the pricing copy", "priority": "medium", "statusId": status("Review"), "dueAt": due},
        {"title": "Set up the staging server", "priority": "low", "statusId": status("Done")},
        {"title": "Plan the next release", "priority": "none", "statusId": status("To do")},
    ]
    for task in seed:
        await service.create_task(caller, {"project": "DEMO", **task})
