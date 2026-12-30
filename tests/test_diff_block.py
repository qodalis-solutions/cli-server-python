"""``diff_block``: the diff output block of a preview.  Ported from the Node ``diffBlock`` cases of ``tool-previews.test.ts``, with the ones the Node
implementation's rules add (three lines of context, ``@@`` between far-apart changes, CRLF, the cap on very long texts)."""

from __future__ import annotations

from qodalis_server_abstractions import diff_block, register_secret_redaction


def test_is_a_diff_block_of_unified_lines_removed_with_minus_added_with_plus_context_kept_short():
    block = diff_block("a: 1\nb: 2\nc: 3\n", "a: 1\nb: 5\nc: 3\n", "yaml")
    assert block["type"] == "diff"
    assert block["title"] == "yaml"
    assert block["value"] == " a: 1\n-b: 2\n+b: 5\n c: 3"


def test_against_empty_text_every_line_is_added_and_equal_texts_say_so():
    assert "+x: 1" in diff_block("", "x: 1\ny: 2", "yaml")["value"]
    assert diff_block("", "x: 1\ny: 2", "yaml")["value"] == "+x: 1\n+y: 2"
    assert diff_block("same", "same", "yaml") == {"type": "diff", "value": "(no changes)", "title": "yaml"}


def test_masks_a_registered_secret_value_on_both_sides():
    register_secret_redaction("hunter2-hunter2")
    value = diff_block("token: hunter2-hunter2", "token: other-other-other\npass: hunter2-hunter2", "yaml")["value"]
    assert "hunter2-hunter2" not in value
    assert "\u2022\u2022\u2022\u2022" in value


def test_keeps_three_lines_of_context_and_separates_far_apart_changes_with_a_hunk_mark():
    before = "\n".join(f"l{i}" for i in range(1, 21))
    after = before.replace("l2\n", "L2\n").replace("l19", "L19")
    value = diff_block(before, after, "text")["value"].split("\n")
    assert value == [" l1", "-l2", "+L2", " l3", " l4", " l5", "@@", " l16", " l17", " l18", "-l19", "+L19", " l20"]


def test_crlf_text_diffs_like_lf_text():
    assert diff_block("a\r\nb\r\n", "a\nc\n", "text")["value"] == " a\n-b\n+c"


def test_texts_over_two_thousand_lines_are_shown_as_replaced_as_a_whole():
    before = "\n".join(str(i) for i in range(2001))
    value = diff_block(before, before + "\nextra", "text")["value"].split("\n")
    assert value[0] == "-0" and value[-1] == "+extra"
    assert len([line for line in value if line.startswith("-")]) == 2001
