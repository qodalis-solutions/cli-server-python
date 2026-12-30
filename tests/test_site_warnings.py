"""clean_warnings: the stored form of the warnings of a build (CHOICES.md P4-11)."""
from qodalis_server_site.warnings import clean_warnings


def test_control_characters_are_removed():
    assert clean_warnings(["a\u0000b\u0085c\u001f<b>x</b>"]) == ["abc<b>x</b>"]
    assert clean_warnings(["x\ny\r\tz\u007f\u009fw"]) == ["xyzw"]
    assert clean_warnings(["\u00a0ok\u00a0", "é\u2028"]) == ["\u00a0ok\u00a0", "é\u2028"]


def test_cut_at_500_code_points():
    out = clean_warnings(["😀" * 501, "a" * 500, "b" * 499])
    assert [len(w) for w in out] == [500, 500, 499]
    assert out[0] == "😀" * 500


def test_up_to_100_lines_are_kept():
    items = [f"w{i}" for i in range(100)]
    assert clean_warnings(items) == items
    assert clean_warnings([]) == []


def test_more_than_100_keeps_99_and_a_count():
    out = clean_warnings([f"w{i}" for i in range(103)])
    assert len(out) == 100
    assert out[98] == "w98"
    assert out[99] == "… and 4 more"
    assert clean_warnings([f"w{i}" for i in range(101)])[99] == "… and 2 more"


def test_cleaning_happens_before_counting_and_input_is_untouched():
    items = ["a\u0000"] * 101
    out = clean_warnings(items)
    assert out[0] == "a" and out[99] == "… and 2 more"
    assert items[0] == "a\u0000"
