"""What a step of the tasks plugin costs: the statements of the SQL store per step are the same on the second step as on the tenth and the same with 3
accounts as with 60, and the user directory is not read once per step (Node: tasks-flows-performance.test.ts)."""

from __future__ import annotations

from typing import Any, Callable

from .tasks_flows_helpers import Both, both, run_step


def world(extra: int) -> tuple[Any, Any, str]:
    users = {"ann": ["tasks:use"], **{f"user{i}": ["tasks:use"] for i in range(extra)}}
    cm = both(store="sql", users=users)
    w = cm.__enter__()
    w.new_project("ann", "RB")
    flow_id = w.publish_flow("perf", {"type": "trigger.manual", "config": {}}, [{"id": "noop", "type": "control.set", "config": {"values": {}}}])
    w.add_flow_member("RB", flow_id)
    for i in range(12):
        w.new_task("ann", "RB", title=f"task {i}")
    return cm, w, flow_id


def cost(w: Both, flow_id: str, type_: str, config: dict) -> list[str]:
    w.run(w.tasks.when_notified())
    before = len(w.statements)
    run_step(w, type_, flow_id, config)
    w.run(w.tasks.when_notified())
    return w.statements[before:]


def kind(sql: str) -> str:
    return sql.strip().split()[0].upper()


def test_the_statements_of_a_step_are_the_same_from_the_second_to_the_tenth_and_with_3_accounts_as_with_60():
    small_cm, small, small_flow = world(2)
    big_cm, big, big_flow = world(60)
    try:
        reads = {"n": 0}
        original = big.users.user_store.get_users

        async def counted(*a: Any, **k: Any) -> Any:
            reads["n"] += 1
            return await original(*a, **k)

        big.users.user_store.get_users = counted
        steps: list[tuple[str, Callable[[int], dict]]] = [
            ("tasks.move", lambda n: {"ref": f"RB-{n}", "status": "Done" if n % 2 else "In progress"}),
            ("tasks.comment", lambda n: {"ref": f"RB-{n}", "body": f"note {n}"}),
            ("tasks.update", lambda n: {"ref": f"RB-{n}", "title": f"renamed {n}", "priority": "high"}),
            ("tasks.create", lambda n: {"project": "RB", "title": f"new {n}"}),
        ]
        for type_, config in steps:
            small_counts: list[int] = []
            big_counts: list[int] = []
            texts: list[list[str]] = []
            for n in range(1, 11):
                small_counts.append(len(cost(small, small_flow, type_, config(n))))
                statements = cost(big, big_flow, type_, config(n))
                big_counts.append(len(statements))
                texts.append([kind(s) for s in statements])
            assert len(set(small_counts[1:])) == 1, f"{type_} on 3 accounts: {small_counts}"
            assert len(set(big_counts[1:])) == 1, f"{type_} on 60 accounts: {big_counts}"
            assert big_counts[5] == small_counts[5], f"{type_} does not read more with more accounts"
            assert big_counts[5] <= 40, f"{type_} statements: {' '.join(texts[5])}"
        assert reads["n"] <= 3
    finally:
        big_cm.__exit__(None, None, None)
        small_cm.__exit__(None, None, None)
