"""The shared vectors of the tasks plugin (``fixtures/2026-12-26-tasks-vectors.json``, a copy of the Node file) that only need pure functions:
ranks, refs and keys, who sees what, the place of a moved card, statuses and categories, limits, mentions, dates, due days, the reminder days,
and how a command line is read.  Ports of Node's tasks-vectors and tasks-vectors-part2 tests.

Sections that need other modules run in this file too once the module exists (``importorskip``): ``myWorkOrder`` (service.compare_items),
``notifyPlan`` (notifications.plan_notifications), ``listQuery`` and ``statusTargets`` (actions).  Left for the API tests, which need a running
plugin: ``permissionMatrix``."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from qodalis_cli_tasks import model, ranks
from qodalis_cli_tasks.line import parse_line, signed
from qodalis_cli_tasks.when import day_bounds, parse_due_text, reminder_kind, reminder_windows

VECTORS = json.loads((Path(__file__).parent / "fixtures" / "2026-12-26-tasks-vectors.json").read_text(encoding="utf-8"))


def at(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def ids(cases, key="name"):
    return [str(c.get(key, i)) for i, c in enumerate(cases)]


# ------------------------------------------------------------------------------------------------------------ ranks

BETWEEN = VECTORS["ranks"]["between"]


@pytest.mark.parametrize("c", BETWEEN, ids=[f"{c['a']}-{c['b']}" for c in BETWEEN])
def test_ranks_between(c):
    got = ranks.rank_between(c["a"], c["b"])
    assert got == c["expect"]
    assert ranks.is_rank(got)
    if c["a"] is not None:
        assert got > c["a"]
    if c["b"] is not None:
        assert got < c["b"]


INVALID = VECTORS["ranks"]["invalid"]


@pytest.mark.parametrize("c", INVALID, ids=[f"{c['a']}-{c['b']}" for c in INVALID])
def test_ranks_refuses_between(c):
    with pytest.raises(ranks.RankError):
        ranks.rank_between(c["a"], c["b"])


def test_ranks_sequences_of_inserts():
    for s in VECTORS["ranks"]["sequences"]:
        got: list[str] = []
        if s["name"].startswith("append"):
            last = None
            for _ in range(s["times"]):
                last = ranks.rank_between(last, None)
                got.append(last)
            assert all(i == 0 or got[i - 1] < r for i, r in enumerate(got))
        elif s["name"].startswith("prepend"):
            first = None
            for _ in range(s["times"]):
                first = ranks.rank_between(None, first)
                got.append(first)
            assert all(i == 0 or got[i - 1] > r for i, r in enumerate(got))
        else:
            upper = s["start"][1]
            for _ in range(s["times"]):
                upper = ranks.rank_between(s["start"][0], upper)
                got.append(upper)
            assert all(i == 0 or got[i - 1] > r for i, r in enumerate(got))
        assert got == s["expect"], s["name"]


@pytest.mark.parametrize("c", VECTORS["ranks"]["spread"], ids=lambda c: f"spread-{c['count']}")
def test_ranks_spread(c):
    assert ranks.spread_ranks(c["count"]) == c["expect"]


@pytest.mark.parametrize("c", VECTORS["ranks"]["afterBefore"], ids=lambda c: c["a"])
def test_ranks_after_and_before(c):
    assert ranks.rank_after(c["a"]) == c["after"]
    assert ranks.rank_before(c["a"]) == c["before"]


def test_ranks_renumbering_starts_past_64_characters():
    for c in VECTORS["ranks"]["renumber"]:
        assert ranks.needs_renumbering("x" * c["length"]) is c["expect"]


@pytest.mark.parametrize("c", VECTORS["ranks"]["compare"], ids=lambda c: f"{c['a']}-{c['b']}")
def test_ranks_compare_by_code_unit(c):
    assert ranks.compare_ranks(c["a"], c["b"]) == c["expect"]
    assert ranks.compare_ranks(c["b"], c["a"]) == (0 if c["expect"] == 0 else -c["expect"])


def test_ranks_ties_break_by_id():
    import functools

    for c in VECTORS["ranks"]["order"]:
        got = sorted(c["items"], key=functools.cmp_to_key(ranks.compare_by_rank_then_id))
        assert [i["id"] for i in got] == c["expect"], c["name"]


# ------------------------------------------------------------------------------------------------------------ refs, keys, access


@pytest.mark.parametrize("c", VECTORS["refs"]["parse"], ids=lambda c: repr(c["input"]))
def test_refs_parse(c):
    assert model.parse_task_ref(c["input"]) == c["expect"]


def test_project_keys():
    for key in VECTORS["refs"]["projectKeys"]["valid"]:
        assert model.is_project_key(key) is True, key
    for key in VECTORS["refs"]["projectKeys"]["invalid"]:
        assert model.is_project_key(key) is False, repr(key)
    assert model.is_project_key(5) is False


@pytest.mark.parametrize("c", VECTORS["access"]["roleIn"], ids=lambda c: c["name"])
def test_who_sees_what(c):
    assert model.role_in(c["project"], c["members"], c["subject"]) == c["expect"]


# ------------------------------------------------------------------------------------------------------------ moves


@pytest.mark.parametrize("c", VECTORS["moves"], ids=lambda c: c["name"])
def test_the_place_of_a_moved_card(c):
    assert model.plan_move(c["window"]) == c["expect"]


@pytest.mark.parametrize("c", VECTORS["mentionsAdded"], ids=lambda c: c["name"])
def test_mentions_added(c):
    assert model.added_mention_names(c["before"], c["after"]) == c["expect"]


@pytest.mark.parametrize("c", VECTORS["placement"], ids=lambda c: c["name"])
def test_placement_in_the_write(c):
    windows = c["windows"]
    renumbered = [0]

    def read():
        return windows[min(renumbered[0], len(windows) - 1)]

    def renumber():
        renumbered[0] += 1

    plan = model.plan_placement(read, renumber)
    assert {**plan, "renumbered": renumbered[0]} == c["expect"]


@pytest.mark.parametrize("c", VECTORS["statusMove"], ids=lambda c: c["name"])
def test_the_data_of_a_move(c):
    assert model.status_move_data(c["from"], c["to"]) == c["expect"]


# ------------------------------------------------------------------------------------------------------------ statuses and categories


@pytest.mark.parametrize("c", VECTORS["statusRules"]["completedAt"], ids=lambda c: c["name"])
def test_completed_at(c):
    assert model.completed_at_after(c["from"], c["to"], c["current"], c["now"]) == c["expect"]


@pytest.mark.parametrize("c", VECTORS["statusRules"]["deleteStatus"], ids=lambda c: c["name"])
def test_delete_status(c):
    assert model.delete_status_problem(c["statuses"], c["id"], c["moveTo"]) == c["expect"]


@pytest.mark.parametrize("c", VECTORS["statusRules"]["changeCategory"], ids=lambda c: c["name"])
def test_change_category(c):
    assert model.change_category_problem(c["statuses"], c["id"], c["category"]) == c["expect"]


@pytest.mark.parametrize("c", VECTORS["statusRules"]["workflow"], ids=lambda c: c["name"])
def test_workflow(c):
    assert model.workflow_problems(c["statuses"]) == c["expect"]


@pytest.mark.parametrize("c", VECTORS["statusRules"]["defaultStatus"], ids=lambda c: c["name"])
def test_the_status_of_a_new_task(c):
    got = model.default_status_of(c["statuses"])
    assert (got["id"] if got else None) == c["expect"]


# ------------------------------------------------------------------------------------------------------------ limits, mentions, dates


def test_limits_are_inclusive():
    for c in VECTORS["limits"]["cases"]:
        assert model.within_limit(c["limit"], c["n"]) is c["ok"], f"{c['limit']} {c['n']}"
    assert model.LIMITS["title"] == 300
    assert model.LIMITS["statusesPerProject"] == 20


def test_a_length_is_counted_in_code_points():
    for c in VECTORS["limits"]["textLength"]:
        assert model.text_length(c["text"]) == c["expect"]


@pytest.mark.parametrize("c", VECTORS["mentions"], ids=lambda c: c["text"])
def test_mentions(c):
    assert model.parse_mentions(c["text"]) == c["expect"]


@pytest.mark.parametrize("c", VECTORS["dates"], ids=lambda c: c["input"])
def test_dates(c):
    assert model.parse_date_text(c["input"]) == c["expect"]


def test_the_shape_of_lists():
    lists = VECTORS["lists"]
    assert lists["sortFields"] == ["created", "updated", "due", "priority", "title", "number"]
    assert lists["pageSize"] == {"default": 20, "min": 1, "max": 100}
    assert model.LIMITS["maxPageSize"] == 100
    assert model.LIMITS["boardPageSize"] == lists["boardPageSize"]
    assert model.LIMITS["bulkRefs"] == lists["bulkMax"]


# ------------------------------------------------------------------------------------------------------------ part 2: dates and lines


@pytest.mark.parametrize("c", VECTORS["dueText"]["cases"], ids=lambda c: repr(c["input"]))
def test_due_dates_as_typed(c):
    got = parse_due_text(c["input"], at(c.get("now", VECTORS["dueText"]["now"])), time_zone=c.get("timeZone", "UTC"), allow_clear=bool(c.get("allowClear")))
    if c["expect"].get("error"):
        assert got["ok"] is False, f"{c['input']} is not a date"
    else:
        assert got == {"ok": True, "value": c["expect"]["value"]}


@pytest.mark.parametrize("c", VECTORS["dueDay"]["inputs"], ids=lambda c: repr(c["input"]))
def test_a_due_date_is_a_calendar_day(c):
    assert model.parse_due_day(c["input"]) == c["expect"]


@pytest.mark.parametrize("c", VECTORS["reminders"]["cases"], ids=lambda c: c["name"])
def test_the_days_of_the_filters_my_work_and_the_daily_reminders(c):
    now = at(c["now"])
    b = day_bounds(now, c["timeZone"])
    w = reminder_windows(now, c["timeZone"])
    got = {"today": b["today"], "startOfToday": b["startOfToday"], "endOfToday": b["endOfToday"], "endOfWeek": b["endOfWeek"], "dueBefore": b["dueBefore"],
           "startOfTomorrow": w["startOfTomorrow"], "startOfDayAfter": w["startOfDayAfter"], "overdueFrom": w["overdueFrom"]}
    assert got == c["expect"]
    assert w["today"] == c["expect"]["today"]
    for due_at, want in c["classify"]:
        what = f"{due_at} (today {b['today']}, {c['timeZone']})"
        assert reminder_kind(due_at, w) == want["reminder"], what
        # the filters of the lists compare stored days as text
        assert (due_at < b["startOfToday"]) is want["overdue"], f"overdue {what}"
        assert (b["startOfToday"] <= due_at < b["endOfToday"]) is want["dueToday"], f"today {what}"
        assert (b["startOfToday"] <= due_at < b["endOfWeek"]) is want["dueThisWeek"], f"week {what}"
        assert (due_at < b["dueBefore"]) is want["myWorkDue"], f"My work {what}"


EDIT_SPEC = {"values": ["due", "priority", "status", "description"], "lists": ["assignee", "label"], "bools": ["json"], "short": {"p": "project", "a": "assignee", "l": "label", "d": "due"}}


@pytest.mark.parametrize("c", VECTORS["commandLine"]["edit"], ids=lambda c: c["line"])
def test_the_words_of_an_edit_line(c):
    import re

    # the words as the shell splits them: the vectors keep them as one line
    words = [w[1:-1] if w.startswith('"') and w.endswith('"') and len(w) >= 2 else w for w in re.findall(r'"[^"]*"|\S+', c["line"])]
    got = parse_line(words, EDIT_SPEC)
    assert {"positionals": got["positionals"], "lists": got["lists"], "values": got["values"], "bools": sorted(got["bools"])} == {**c["expect"], "bools": sorted(c["expect"]["bools"])}


@pytest.mark.parametrize("c", VECTORS["commandLine"]["signed"], ids=lambda c: json.dumps(c["input"]))
def test_signed_values(c):
    assert signed(c["input"], c["person"]) == c["expect"]


# ------------------------------------------------------------------------------------------------------------ sections that wait for their module


@pytest.mark.parametrize("c", VECTORS["myWorkOrder"], ids=lambda c: c["name"])
def test_my_work_order(c):
    import functools

    service = pytest.importorskip("qodalis_cli_tasks.service")
    items = [{**i, "title": "", "subtitle": "", "url": "", "dueAt": None, "state": "", "source": "tasks"} for i in c["items"]]
    got = sorted(items, key=functools.cmp_to_key(service.compare_items))
    assert [i["id"] for i in got] == c["expect"]


@pytest.mark.parametrize("c", VECTORS["notifyPlan"]["cases"], ids=lambda c: c["name"])
def test_who_is_told_what(c):
    notifications = pytest.importorskip("qodalis_cli_tasks.notifications")
    cannot_see = c.get("cannotSee", [])
    disabled = c.get("disabled", [])
    args = {k: v for k, v in c.items() if k not in ("name", "expect", "cannotSee", "disabled")}
    got = notifications.plan_notifications(**{**{_snake(k): v for k, v in args.items()}, "can_see": lambda uid: uid not in cannot_see, "enabled": lambda kind: kind not in disabled})
    assert [[t["userId"], t["kind"]] for t in got] == c["expect"]


def test_the_notification_kinds_are_the_six_of_the_spec_in_order_of_precedence():
    notifications = pytest.importorskip("qodalis_cli_tasks.notifications")
    assert list(notifications.NOTIFY_KINDS) == ["assigned", "mentioned", "comment", "status", "due", "overdue"]


@pytest.mark.parametrize("c", VECTORS["listQuery"]["cases"], ids=lambda c: json.dumps(c["options"]))
def test_the_query_of_todo_ls(c):
    actions = pytest.importorskip("qodalis_cli_tasks.actions")
    if c.get("error"):
        with pytest.raises(Exception):
            actions.list_query_of(c["options"])
    else:
        assert actions.list_query_of(c["options"]) == c["expect"]


def test_the_statuses_todo_done_toggle_and_move_reach():
    actions = pytest.importorskip("qodalis_cli_tasks.actions")
    targets = VECTORS["statusTargets"]
    wf = targets["statuses"]
    assert actions.first_of_category(wf, "done")["id"] == targets["done"]
    for c in targets["toggle"]:
        assert actions.toggle_target(wf, c["current"])["id"] == c["expect"], c["current"]
    for c in targets["pick"]:
        got = actions.pick_status(wf, c["text"])
        assert (got["id"] if got else None) == c["expect"], c["text"]


def _snake(name: str) -> str:
    import re

    return re.sub(r"([A-Z])", lambda m: "_" + m.group(1).lower(), name)
