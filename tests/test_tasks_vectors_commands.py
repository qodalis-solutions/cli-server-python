"""The sections of the shared vectors (``fixtures/2026-12-26-tasks-vectors.json``) that need the modules of the commands and notifications:
who is told what (``notifyPlan``), the query of ``todo ls`` (``listQuery``), how a command line is read (``commandLine``) and which status
``done``, ``toggle`` and ``move`` reach (``statusTargets``).  Port of the second half of Node's tasks-vectors-part2 test."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from qodalis_server_tasks.actions import first_of_category, list_query_of, pick_status, toggle_target
from qodalis_server_tasks.errors import TasksError
from qodalis_server_tasks.line import parse_line, signed
from qodalis_server_tasks.notifications import NOTIFY_KINDS, plan_notifications

VECTORS = json.loads((Path(__file__).parent / "fixtures" / "2026-12-26-tasks-vectors.json").read_text(encoding="utf-8"))


def _ids(cases, key="name"):
    return [str(c.get(key, i)) for i, c in enumerate(cases)]


@pytest.mark.parametrize("case", VECTORS["notifyPlan"]["cases"], ids=_ids(VECTORS["notifyPlan"]["cases"]))
def test_who_is_told_what(case):
    cannot = case.get("cannotSee", [])
    disabled = case.get("disabled", [])
    got = plan_notifications({**case, "canSee": lambda uid: uid not in cannot, "enabled": lambda kind: kind not in disabled})
    assert [[t["userId"], t["kind"]] for t in got] == case["expect"]


def test_the_kinds_are_the_six_of_the_spec_in_the_order_of_precedence():
    assert list(NOTIFY_KINDS) == ["assigned", "mentioned", "comment", "status", "due", "overdue"]


@pytest.mark.parametrize("case", VECTORS["listQuery"]["cases"], ids=[json.dumps(c["options"]) for c in VECTORS["listQuery"]["cases"]])
def test_the_query_of_ls(case):
    if case.get("error"):
        with pytest.raises(TasksError):
            list_query_of(case["options"])
    else:
        assert list_query_of(case["options"]) == case["expect"]


EDIT_SPEC = {"values": ["due", "priority", "status", "description"], "lists": ["assignee", "label"], "bools": ["json"], "short": {"p": "project", "a": "assignee", "l": "label", "d": "due"}}


@pytest.mark.parametrize("case", VECTORS["commandLine"]["edit"], ids=[c["line"] for c in VECTORS["commandLine"]["edit"]])
def test_edit_lines_are_read_as_the_vectors_say(case):
    # the words as the shell splits them: the vectors keep them as one line
    words = [re.sub(r'^"|"$', "", w) for w in re.findall(r'"[^"]*"|\S+', case["line"])]
    got = parse_line(words, EDIT_SPEC)
    assert {"positionals": got["positionals"], "lists": got["lists"], "values": got["values"], "bools": sorted(got["bools"])} == case["expect"]


@pytest.mark.parametrize("case", VECTORS["commandLine"]["signed"], ids=[json.dumps(c["input"]) for c in VECTORS["commandLine"]["signed"]])
def test_signed_values(case):
    assert signed(case["input"], case["person"]) == case["expect"]


WORKFLOW = VECTORS["statusTargets"]["statuses"]


def test_done_is_the_first_done_status_of_the_workflow_whatever_the_order_of_the_list():
    assert first_of_category(WORKFLOW, "done")["id"] == VECTORS["statusTargets"]["done"]


@pytest.mark.parametrize("case", VECTORS["statusTargets"]["toggle"], ids=[c["current"] for c in VECTORS["statusTargets"]["toggle"]])
def test_toggle_from(case):
    assert toggle_target(WORKFLOW, case["current"])["id"] == case["expect"]


@pytest.mark.parametrize("case", VECTORS["statusTargets"]["pick"], ids=[repr(c["text"]) for c in VECTORS["statusTargets"]["pick"]])
def test_a_status_named(case):
    found = pick_status(WORKFLOW, case["text"])
    assert (found["id"] if found else None) == case["expect"]
