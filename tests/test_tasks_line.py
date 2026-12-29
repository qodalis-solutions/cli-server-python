"""How the words of a ``todo`` command are read (shell words, flags by name or short form, list flags with signs, ``--``) and how signed values
split into what to add and what to remove.  Ports of the line-reading cases of Node's tasks-commands tests and of the shared vectors."""

from __future__ import annotations

from qodalis_server_tasks.line import parse_line, signed, split_list, words_after

SPEC = {"values": ["due", "priority", "status", "description"], "lists": ["assignee", "label"], "bools": ["json"], "short": {"p": "project", "a": "assignee", "l": "label", "d": "due"}}


def read(*words):
    got = parse_line(list(words), SPEC)
    return {"positionals": got["positionals"], "lists": got["lists"], "values": got["values"], "bools": sorted(got["bools"]), "unknown": got["unknown"]}


def test_a_list_flag_takes_one_value_then_signed_ones():
    got = read("RB-1", "New title", "-l", "+ui", "-bug", "-a", "+@ann", "-@bob", "--due", "+3d")
    assert got["positionals"] == ["RB-1", "New title"]
    assert got["lists"] == {"label": ["+ui", "-bug"], "assignee": ["+@ann", "-@bob"]}
    assert got["values"] == {"due": "+3d"}


def test_a_plain_word_after_a_list_value_is_a_positional():
    got = read("RB-1", "-l", "bug", "Title")
    assert got["positionals"] == ["RB-1", "Title"] and got["lists"] == {"label": ["bug"]}
    # unsigned second value: it is not part of the list
    got = read("RB-1", "-l", "a", "b")
    assert got["positionals"] == ["RB-1", "b"] and got["lists"] == {"label": ["a"]}


def test_a_list_flag_repeats_and_takes_comma_values():
    assert read("RB-1", "-l", "a", "-l", "b")["lists"] == {"label": ["a", "b"]}
    assert read("RB-1", "-l", "ui,ux", "--priority", "high") == {"positionals": ["RB-1"], "lists": {"label": ["ui,ux"]}, "values": {"priority": "high"}, "bools": [], "unknown": []}
    assert read("RB-1", "--label=a,b")["lists"] == {"label": ["a,b"]}


def test_a_value_may_look_like_a_negative_offset_or_start_with_a_dash():
    assert read("rb-1", "--due", "-1d", "x") == {"positionals": ["rb-1", "x"], "lists": {}, "values": {"due": "-1d"}, "bools": [], "unknown": []}
    assert read("RB-1", "--due=tomorrow")["values"] == {"due": "tomorrow"}
    assert read("RB-1", "-weird title")["positionals"] == ["RB-1", "-weird title"]


def test_a_short_flag_that_is_not_ours_is_a_positional_and_double_dash_ends_the_flags():
    assert read("RB-1", "-x")["positionals"] == ["RB-1", "-x"]
    got = read("--", "RB-1", "--due")
    assert got["positionals"] == ["RB-1", "--due"] and got["values"] == {}


def test_booleans_and_a_flag_without_its_value():
    assert read("RB-1", "-a", "-@bob", "-@cy", "--json") == {"positionals": ["RB-1"], "lists": {"assignee": ["-@bob", "-@cy"]}, "values": {}, "bools": ["json"], "unknown": []}
    # a value flag followed by another flag, or at the end, is the empty text; a list flag then holds an empty list
    got = read("RB-1", "--due", "--json")
    assert got["values"] == {"due": ""} and got["bools"] == ["json"]
    assert read("RB-1", "--priority")["values"] == {"priority": ""}
    assert read("RB-1", "-l")["lists"] == {"label": []}


def test_an_unknown_long_flag_is_reported_by_its_name():
    got = read("RB-1", "--asignee", "ann", "--Bogus=1")
    assert got["unknown"] == ["--asignee", "--bogus"]
    assert got["positionals"] == ["RB-1", "ann"]


def test_signed_values_split_into_add_and_remove():
    assert signed(["+ui", "-bug", "x"]) == {"add": ["ui", "x"], "remove": ["bug"]}
    assert signed(["+@ann,-@bob", "@cy"], True) == {"add": ["ann", "cy"], "remove": ["bob"]}
    assert signed(["ui, ux"]) == {"add": ["ui", "ux"], "remove": []}
    assert signed(["+", "-", ",,"]) == {"add": [], "remove": []}
    assert signed(None) == {"add": [], "remove": []}
    # the @ stays on a label, goes off a person
    assert signed(["@x"]) == {"add": ["@x"], "remove": []}


def test_split_list_cleans_the_values():
    assert split_list(["a, b", " ", "c,,d"]) == ["a", "b", "c", "d"]
    assert split_list(None) == []


def test_the_words_after_the_sub_command_come_from_the_raw_line():
    assert words_after('todo edit RB-1 "New title" -l +ui', ["edit"]) == ["RB-1", "New title", "-l", "+ui"]
    assert words_after("todo EDIT RB-1", ["edit", "e"]) == ["RB-1"]
    assert words_after("todo e RB-1 x", ["edit", "e"]) == ["RB-1", "x"]
    # the command word itself (the first word) never counts as the sub-command
    assert words_after("edit RB-1", ["edit"]) == []
    assert words_after("todo add x", ["edit"]) == []
    assert words_after(None, ["edit"]) == [] and words_after("", ["edit"]) == []
