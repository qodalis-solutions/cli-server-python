"""The pure rules of the AI assistant (approval decision, argument hash, own-settings guard, tool selection, truncation, budget, instructions), each against
its key of the shared vectors file.  Ported from Node ``ai-rules.test.ts`` (the capabilities key needs the completion service, a later task)."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from typing import Any

import pytest

from qodalis_server_ai.approvals import SHELL_ASK_TOOLS, args_hash, canonical_json, decide_approval
from qodalis_server_ai.budget import billable_tokens, iso, utc_day_range, utc_month_range
from qodalis_server_ai.guard import OWN_SETTINGS_MESSAGE, targets_own_settings
from qodalis_server_ai.builtin_tools import pick_guide_topic, preload_names, run_builtin
from qodalis_server_ai.instructions import build_instructions, server_info_of
from qodalis_server_ai.tool_list import filter_visible, matches_list, select_tools, tool_areas
from qodalis_server_ai.truncate import truncate_middle

with open(os.path.join(os.path.dirname(__file__), "fixtures", "2026-12-30-ai-assistant-vectors.json"), encoding="utf-8") as f:
    VECTORS = json.load(f)


def info(name: str, provider: str, description: str | None = None) -> dict[str, Any]:
    return {"name": name, "description": description if description is not None else f"tool {name}", "inputSchema": {"type": "object", "properties": {}}, "requiredPermissions": [], "provider": provider, "hasPreview": False}


def when(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)


def test_the_shell_tools_that_ask_are_shell_run_shell_start_and_shell_stop() -> None:
    assert sorted(SHELL_ASK_TOOLS) == ["shell_run", "shell_start", "shell_stop"]


@pytest.mark.parametrize("case", VECTORS["approvalDecisions"]["cases"], ids=lambda c: c["name"])
def test_approval_decision(case: dict[str, Any]) -> None:
    assert decide_approval(tool=case["tool"], cls=case["class"], always_ask=case["alwaysAsk"], grants=case["grants"]) == case["expected"]


@pytest.mark.parametrize("case", VECTORS["argsHash"]["cases"], ids=lambda c: c["args"])
def test_args_hash_is_the_sha256_of_the_canonical_json(case: dict[str, Any]) -> None:
    assert hashlib.sha256(case["canonical"].encode("utf-8")).hexdigest() == case["sha256"]
    assert canonical_json(json.loads(case["args"])) == case["canonical"]
    assert args_hash(json.loads(case["args"])) == case["sha256"]


@pytest.mark.parametrize("pair", VECTORS["argsHash"]["same"], ids=lambda p: " = ".join(p))
def test_args_hash_same(pair: list[str]) -> None:
    assert args_hash(json.loads(pair[0])) == args_hash(json.loads(pair[1]))


@pytest.mark.parametrize("pair", VECTORS["argsHash"]["different"], ids=lambda p: " != ".join(p))
def test_args_hash_different(pair: list[str]) -> None:
    assert args_hash(json.loads(pair[0])) != args_hash(json.loads(pair[1]))


def test_args_hash_numbers_print_as_json_does_in_javascript() -> None:
    # a whole float is "1", as JSON.stringify(1.0) gives; the Node server and this one must hash the same arguments the same way
    assert canonical_json({"a": 1.0, "b": 2.5, "c": True, "d": None}) == '{"a":1,"b":2.5,"c":true,"d":null}'
    assert args_hash({"a": 1.0}) == args_hash({"a": 1})


def test_the_refusal_sentence_is_the_one_of_the_vectors() -> None:
    assert OWN_SETTINGS_MESSAGE == VECTORS["ownSettingsGuard"]["message"]


@pytest.mark.parametrize("case", VECTORS["ownSettingsGuard"]["cases"], ids=lambda c: c["name"])
def test_own_settings_guard(case: dict[str, Any]) -> None:
    assert targets_own_settings(case["tool"], case["args"]) is case["expected"]


BUILTIN = [info(name, "ai") for name in VECTORS["toolList"]["builtin"]]


@pytest.mark.parametrize("case", VECTORS["toolList"]["selection"], ids=lambda c: c["name"])
def test_tool_selection(case: dict[str, Any]) -> None:
    visible = [info(t["name"], t["provider"]) for t in case["visible"]]
    out = select_tools(visible=visible, builtin=BUILTIN, page_plugin=case.get("pagePlugin") or None, loaded=case["loaded"])
    assert [t["name"] for t in out] == case["expected"]


@pytest.mark.parametrize("case", VECTORS["toolList"]["matches"], ids=lambda c: f"{c['name']} {c['list']}")
def test_matches_list(case: dict[str, Any]) -> None:
    assert matches_list(case["name"], case["list"]) is case["expected"]


@pytest.mark.parametrize("case", VECTORS["toolList"]["filter"], ids=lambda c: c["name"])
def test_filter_visible(case: dict[str, Any]) -> None:
    out = filter_visible([info(name, "x") for name in case["visible"]], {"tools": case["tools"], "exclude": case["exclude"], "shell": case["shell"]})
    assert [t["name"] for t in out] == case["expected"]


@pytest.mark.parametrize("case", VECTORS["truncation"]["cases"], ids=lambda c: c["name"])
def test_truncation(case: dict[str, Any]) -> None:
    pattern, length = case["input"]["pattern"], case["input"]["length"]
    text = (pattern * -(-length // len(pattern)))[:length]
    out_text, truncated = truncate_middle(text, case["limit"])
    expected = case["expected"]
    assert truncated is expected["truncated"]
    assert len(out_text) == expected["length"]
    if not expected["truncated"]:
        assert out_text == text
        return
    marker = f"\n[... {expected['cut']} characters cut ...]\n"
    assert out_text == text[:expected["headLength"]] + marker + text[len(text) - expected["tailLength"]:]
    assert len(out_text) <= case["limit"]


@pytest.mark.parametrize("case", VECTORS["budget"]["billable"], ids=lambda c: c["name"])
def test_billable_tokens(case: dict[str, Any]) -> None:
    assert billable_tokens(case["usage"]) == case["expected"]


@pytest.mark.parametrize("case", VECTORS["budget"]["dayRange"], ids=lambda c: c["now"])
def test_the_utc_day(case: dict[str, Any]) -> None:
    start, end = utc_day_range(when(case["now"]))
    assert [iso(start), iso(end)] == [case["from"], case["to"]]


@pytest.mark.parametrize("case", VECTORS["budget"]["monthRange"], ids=lambda c: c["now"])
def test_the_utc_month(case: dict[str, Any]) -> None:
    start, end = utc_month_range(when(case["now"]))
    assert [iso(start), iso(end)] == [case["from"], case["to"]]


def test_the_last_second_of_a_year_and_the_first_of_the_next_are_in_different_days() -> None:
    assert utc_day_range(when("2026-12-31T23:59:59Z"))[0] != utc_day_range(when("2027-01-01T00:00:00Z"))[0]


@pytest.mark.parametrize("case", VECTORS["instructions"]["cases"], ids=lambda c: c["name"])
def test_instructions(case: dict[str, Any]) -> None:
    assert build_instructions(case["input"]) == case["text"]


def test_the_three_stable_paragraphs_do_not_depend_on_the_person_or_the_page() -> None:
    a, b = VECTORS["instructions"]["cases"][:2]
    assert a["text"].split("\n\n")[:3] == b["text"].split("\n\n")[:3]


@pytest.mark.parametrize("case", VECTORS["toolList"]["areas"]["cases"], ids=lambda c: c["name"])
def test_tool_areas(case: dict[str, Any]) -> None:
    assert tool_areas([info(name, "x") for name in case["visible"]]) == case["expected"]


@pytest.mark.parametrize("case", VECTORS["toolList"]["search"]["cases"], ids=lambda c: c["name"])
def test_tools_search(case: dict[str, Any]) -> None:
    visible = [info(t["name"], t["provider"], t["description"]) for t in VECTORS["toolList"]["search"]["tools"]]
    out = run_builtin("tools_search", {"query": case["query"], **({"limit": case["limit"]} if case.get("limit") else {})}, visible=visible, guide=[])
    assert {"text": out["text"], "loaded": out["loaded"]} == case["expected"]
    assert out["isError"] is False


@pytest.mark.parametrize("case", VECTORS["toolList"]["preload"]["cases"], ids=lambda c: c["name"])
def test_preload(case: dict[str, Any]) -> None:
    pre = VECTORS["toolList"]["preload"]
    visible = [{**info(t["name"], t["provider"], t["description"]), **({"annotations": {"readOnlyHint": True}} if t.get("readOnly") else {})} for t in pre["tools"]]
    assert preload_names(case["message"], visible, pre["guide"]) == case["expected"]


@pytest.mark.parametrize("case", VECTORS["guidePick"]["cases"], ids=lambda c: f"{c['message']} -> {c['expected']}")
def test_guide_pick(case: dict[str, Any]) -> None:
    picked = pick_guide_topic(case["message"], VECTORS["guidePick"]["guide"])
    assert (picked["topic"] if picked else None) == case["expected"]


def test_the_server_line_takes_the_plugins_from_plugins_never_from_features() -> None:
    assert server_info_of({"name": "S", "version": "1", "features": ["mcp"], "plugins": ["ai", "users"]})["plugins"] == ["ai", "users"]
    assert server_info_of({"name": "S", "version": "1", "features": ["mcp"]})["plugins"] == []
