"""The expression engine beyond the shared vectors: cache, clock, own keys, long chains, the language's number, string and key
rules in Python, and config rendering (Node: flows-expression.test.ts)."""

from __future__ import annotations

import sys
from datetime import datetime, timezone

import pytest

from qodalis_cli_server_abstractions.expressions import (
    FlowExpressionError,
    check_expression,
    check_template,
    evaluate,
    parse_expression,
    render_config,
    render_template,
)


def test_check_expression_and_check_template_answer_the_parse_error_or_none():
    assert check_expression("a + 1") is None
    err = check_expression("a +")
    assert (err.code, err.position) == ("expression_syntax", 4)
    assert check_template("x {{ a }} y") is None
    err = check_template("x {{ a")
    assert (err.code, err.position) == ("expression_syntax", 3)


def test_parses_once_the_cache_answers_the_same_tree():
    assert parse_expression("a.b + 1") is parse_expression("a.b + 1")


def test_reads_own_keys_only():
    assert evaluate("__proto__", {}) is None
    assert evaluate("a.constructor", {"a": {}}) is None
    assert evaluate("a.toString", {"a": {}}) is None
    assert evaluate("a.__class__", {"a": {}}) is None
    assert evaluate("a.__proto__", {"a": {"__proto__": 5}}) == 5


def test_now_reads_the_injected_clock():
    assert evaluate("now()", {}, lambda: datetime(2030, 1, 2, 3, 4, 5, 6000, tzinfo=timezone.utc)) == "2030-01-02T03:04:05.006Z"


def test_a_long_left_associative_chain_does_not_recurse():
    source = "+".join(["1"] * 990)
    assert len(source) < 2000
    assert evaluate(source, {}) == 990


def test_the_nesting_limit_is_the_contracts_and_never_pythons_recursion_limit():
    old = sys.getrecursionlimit()
    # 32 levels need about 10 frames each; the parser recurses for nesting only, so 450 frames above this test are plenty (a
    # parser that recursed per operator would need hundreds more for the 990-term chain above)
    sys.setrecursionlimit(len(__import__("inspect").stack()) + 450)
    try:
        assert evaluate("(" * 32 + "1" + ")" * 32, {}) == 1
        assert evaluate("-" * 32 + "1", {}) == 1
        assert evaluate("1" + "+1" * 900, {}) == 901
        assert evaluate("a" + ".b" * 600, {"a": {}}) is None
        with pytest.raises(FlowExpressionError) as info:
            parse_expression("(" * 33 + "1" + ")" * 33)
        assert (info.value.code, info.value.position) == ("expression_limit", 1)
    finally:
        sys.setrecursionlimit(old)


def test_render_config_renders_strings_anywhere_except_expression_fields_and_not_keys():
    schema = {"type": "object", "properties": {"condition": {"type": "string", "format": "expression"}, "values": {"type": "object"}}}
    out = render_config({"condition": "a > 1", "values": {"{{ k }}": "v {{ a }}", "list": ["{{ a }}", 5, True, None]}, "n": 3}, schema, {"a": 2, "k": "key"})
    assert out == {"condition": True, "values": {"{{ k }}": "v 2", "list": [2, 5, True, None]}, "n": 3}


# -- Python decisions: numbers, bools, UTF-16, key order -----------------------------------------------------------------

def test_a_bool_is_never_a_number():
    assert evaluate("a == 1", {"a": True}) is False
    assert evaluate("a + 1", {"a": True}) is None
    assert evaluate("a < 2", {"a": True}) is False
    assert evaluate("-a", {"a": True}) is None
    assert evaluate("len(a)", {"a": True}) is None
    assert evaluate("a[0]", {"a": [7]}) == 7
    assert evaluate("a[b]", {"a": [7, 8]}.copy() | {"b": True}) is None
    assert evaluate("contains(a, 1)", {"a": [True]}) is False
    assert evaluate("number(a)", {"a": True}) == 1  # number() converts, as the contract says


def test_one_equals_one_point_zero_and_results_are_doubles_printed_like_javascript():
    assert evaluate("a == b", {"a": 1, "b": 1.0}) is True
    assert evaluate("string(a)", {"a": 1.0}) == "1"
    assert evaluate("0.1 + 0.2", {}) == 0.1 + 0.2
    assert evaluate("string(0.1 + 0.2)", {}) == "0.30000000000000004"
    assert evaluate("string(1000000 * 1000000 * 1000000 * 1000000)", {}) == "1e+24"
    assert evaluate("string(0 - 0)", {}) == "0"
    assert evaluate("string(-0)", {}) == "0"
    assert evaluate("2 * 4503599627370496 * 2", {}) == 18014398509481984  # beyond 2^53: a double, no big-int arithmetic
    assert evaluate("9007199254740993 == 9007199254740992", {}) is True
    assert evaluate("1 / 0", {}) is None and evaluate("0 % 0", {}) is None


def test_lengths_indexes_and_comparison_of_strings_are_utf16():
    assert evaluate('len("a😀b")', {}) == 3  # the contract counts a character, not a code unit
    assert evaluate('"😀" < "￿"', {}) is True  # by code unit: U+D83D < U+FFFF
    assert evaluate('"\U0001f600" < ""', {}) is True
    assert evaluate("a < b", {"a": "￿", "b": "😀"}) is False
    err = check_expression('"😀😀" + $')
    assert err.position == 10  # two emoji are four code units: the $ is the 10th unit
    long_emoji = "😀" * 1000
    assert check_expression(f"'{long_emoji}'") is not None  # 2002 code units: over the length limit
    assert check_expression(f"'{'😀' * 998}'") is None  # 1996 + 2 quotes = 1998


def test_object_keys_list_in_ecmascript_order():
    assert evaluate('json(parseJson(s))', {"s": '{"b":1,"2":2,"a":3,"1":4}'}) == '{"1":4,"2":2,"b":1,"a":3}'
    assert evaluate('string(parseJson(s))', {"s": '{"b":1,"10":2,"9":3}'}) == '{"9":3,"10":2,"b":1}'


def test_no_dynamic_code_is_ever_run_on_user_text():
    import qodalis_cli_server_abstractions.expressions as module

    source = open(module.__file__, encoding="utf-8").read()
    import re

    assert not re.search(r"(?<![.\w])(eval|exec|compile|literal_eval|__import__)\(", source)
    assert "ast" not in re.findall(r"^\s*(?:import|from)\s+(\w+)", source, re.M)
    with pytest.raises(FlowExpressionError):
        evaluate('__import__("os")', {})


def test_template_errors_inside_a_placeholder_carry_the_position_in_the_whole_string():
    with pytest.raises(FlowExpressionError) as info:
        render_template("ab {{ a + }}", {})
    assert info.value.position == 11
