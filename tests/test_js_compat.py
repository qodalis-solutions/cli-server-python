"""JavaScript's number printing, key order and UTF-16 semantics (``qodalis_cli_server_abstractions.js_compat``)."""

from __future__ import annotations

import math

import pytest

from qodalis_cli_server_abstractions import (
    is_number,
    js_number_to_string,
    ordered_keys,
    to_double,
    utf16_compare,
    utf16_length,
    utf16_offset,
)


@pytest.mark.parametrize("value,text", [
    (0, "0"), (0.0, "0"), (-0.0, "0"), (1, "1"), (1.0, "1"), (-1, "-1"), (42, "42"), (100, "100"), (1e3, "1000"),
    (0.5, "0.5"), (-1.5, "-1.5"), (0.1, "0.1"), (0.1 + 0.2, "0.30000000000000004"), (123.456, "123.456"),
    (1e20, "100000000000000000000"), (1e21, "1e+21"), (1.5e21, "1.5e+21"), (123456789012345678901, "123456789012345680000"),
    (2 ** 53, "9007199254740992"), (2 ** 70, "1.1805916207174113e+21"),
    (0.000001, "0.000001"), (1e-6, "0.000001"), (1e-7, "1e-7"), (1.234e-7, "1.234e-7"), (0.0000012, "0.0000012"),
    (5e-324, "5e-324"), (1.7976931348623157e308, "1.7976931348623157e+308"), (1e100, "1e+100"), (-1e21, "-1e+21"), (-1e-7, "-1e-7"),
    (float("nan"), "NaN"), (float("inf"), "Infinity"), (float("-inf"), "-Infinity"),
    (10 ** 400, "Infinity"), (-(10 ** 400), "-Infinity"),
])
def test_js_number_to_string_prints_as_javascript(value, text):
    assert js_number_to_string(value) == text


def test_an_int_and_a_float_of_the_same_value_print_the_same():
    for n in (0, 1, 7, 100, 12345, 2 ** 40):
        assert js_number_to_string(n) == js_number_to_string(float(n))
    assert 1 == 1.0


def test_a_bool_is_not_a_number():
    assert is_number(1) and is_number(1.5) and is_number(float("nan"))
    assert not is_number(True) and not is_number(False)
    assert not is_number("1") and not is_number(None)
    with pytest.raises(TypeError):
        js_number_to_string(True)


def test_to_double_turns_a_huge_int_into_infinity():
    assert to_double(3) == 3.0 and isinstance(to_double(3), float)
    assert math.isinf(to_double(10 ** 400)) and to_double(-(10 ** 400)) < 0


def test_ordered_keys_puts_canonical_indexes_first_ascending_then_insertion_order():
    obj = {"b": 1, "10": 1, "a": 1, "2": 1, "07": 1, "-1": 1, "0": 1, "4294967294": 1, "4294967295": 1, "1.5": 1}
    assert ordered_keys(obj) == ["0", "2", "10", "4294967294", "b", "a", "07", "-1", "4294967295", "1.5"]
    assert ordered_keys({}) == []
    assert ordered_keys({"x": 1, "y": 2}) == ["x", "y"]


def test_utf16_length_and_offset_count_code_units():
    assert utf16_length("abc") == 3
    assert utf16_length("a😀b") == 4  # the emoji is two code units
    assert len("a😀b") == 3
    assert utf16_offset("a😀b", 2) == 3
    assert utf16_offset("abc", 2) == 2


def test_utf16_compare_is_by_code_units_not_code_points():
    # U+FFFF is above U+D83D (the first unit of an astral character) in UTF-16, below U+10000 as a code point
    assert utf16_compare("\U0001f600", "￿") < 0
    assert "\U0001f600" > "￿"
    assert utf16_compare("￿", "\U0001f600") > 0
    assert utf16_compare("a", "b") < 0 and utf16_compare("b", "a") > 0 and utf16_compare("x", "x") == 0
    assert utf16_compare("Z", "a") < 0
    assert utf16_compare("", "a") < 0
