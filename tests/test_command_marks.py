"""``read_only`` and ``destructive`` on a command processor: the commands tool's annotations, inheritance, validation, and the blocks of a result.
Ported from the Node ``command-marks.test.ts``."""

from __future__ import annotations

from typing import Any

import pytest

from qodalis_server import QdServerOptions, create_qd_server
from qodalis_server.abstractions import CliCommandProcessor
from qodalis_server.tools import QD_TOOLS_SERVICE
from qodalis_server_abstractions import CliProcessCommand, QdCaller

CALLER = QdCaller(user_id="u1", user_name="ann", permissions=[])


class Leaf(CliCommandProcessor):
    description = "a leaf"

    def __init__(self, command: str, children: list[Any] | None = None, **marks: Any) -> None:
        self._command = command
        for key, value in marks.items():
            setattr(self, key, value)
        if children:
            self._processors = children

    @property
    def command(self) -> str:  # type: ignore[override]
        return self._command

    @property
    def processors(self) -> list[Any] | None:  # type: ignore[override]
        return getattr(self, "_processors", None)

    async def handle_async(self, command: CliProcessCommand, cancellation_event: Any = None) -> str:
        return "ok"


async def annotations_of(root: Leaf) -> dict[str, Any]:
    result = create_qd_server(QdServerOptions(allow_anonymous_admin=True))
    result.builder.add_processor(root)
    tools = result.builder.plugin_services.get(QD_TOOLS_SERVICE)
    return {t.name: t.annotations for t in await tools.list(CALLER) if t.name.startswith(root.command)}


async def test_turns_read_only_into_a_read_only_hint_and_destructive_into_a_destructive_hint_unmarked_stays_without() -> None:
    got = await annotations_of(Leaf("mk1", [Leaf("look", read_only=True), Leaf("wipe", destructive=True), Leaf("edit")]))
    assert got == {"mk1_look": {"readOnlyHint": True}, "mk1_wipe": {"destructiveHint": True}, "mk1_edit": None}


async def test_lets_a_sub_command_inherit_its_parent_mark_and_override_it_with_its_own() -> None:
    parent = Leaf("mk2", [Leaf("a"), Leaf("b", [Leaf("c"), Leaf("d", read_only=True)], destructive=True)], read_only=True)
    assert await annotations_of(parent) == {
        "mk2_a": {"readOnlyHint": True},
        "mk2_b_c": {"destructiveHint": True},
        "mk2_b_d": {"readOnlyHint": True},
    }


def test_refuses_a_processor_that_is_both_read_only_and_destructive_naming_its_path() -> None:
    result = create_qd_server(QdServerOptions(allow_anonymous_admin=True))
    with pytest.raises(ValueError, match="a command cannot be both read_only and destructive: mk3 both"):
        result.builder.add_processor(Leaf("mk3", [Leaf("both", read_only=True, destructive=True)]))
    with pytest.raises(ValueError, match="a command cannot be both read_only and destructive: mk4"):
        result.builder.add_processor(Leaf("mk4", read_only=True, destructive=True))


async def test_gives_the_result_of_a_command_the_blocks_next_to_the_same_text() -> None:
    class Tabled(CliCommandProcessor):
        command = "mk5"
        description = "prints a table"

        async def handle_output(self, command: CliProcessCommand, out: Any) -> int:
            out.table([{"a": "1", "b": "2"}], [{"key": "a", "title": "A"}, {"key": "b", "title": "B"}])
            return 0

    result = create_qd_server(QdServerOptions(allow_anonymous_admin=True))
    result.builder.add_processor(Tabled())
    tools = result.builder.plugin_services.get(QD_TOOLS_SERVICE)
    answer = await tools.call(CALLER, "mk5", {})
    assert answer.is_error is False
    assert "1" in answer.text
    assert answer.blocks is not None and len(answer.blocks) == 1 and answer.blocks[0]["type"] == "table"


import json
import os

with open(os.path.join(os.path.dirname(__file__), "fixtures", "2026-12-30-ai-assistant-vectors.json"), encoding="utf-8") as _f:
    _MARKS = json.load(_f)["commandMarks"]["cases"]


def _marks(m: dict[str, Any]) -> dict[str, Any]:
    return {("read_only" if k == "readOnly" else k): v for k, v in m.items()}


@pytest.mark.parametrize("case", _MARKS, ids=lambda c: c["name"])
async def test_vectors_command_marks(case: dict[str, Any]) -> None:
    got = await annotations_of(Leaf("mkv", [Leaf("sub", **_marks(case["child"]))], **_marks(case["parent"])))
    assert got.get("mkv_sub") == case["expected"]
