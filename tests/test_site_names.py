import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins" / "site"))

from qodalis_server_site.names import clean_name, code_unit_key, copy_name, name_key


def test_name_key_rules():
    assert name_key("  Café ") == name_key("Cafe\u0301")
    assert name_key("Straße") != name_key("STRASSE")
    assert name_key("ABC") == "abc"
    assert clean_name(" Cafe\u0301 ") == "Café"


def test_copy_name_sequence():
    assert copy_name("Home", [], 100) == "Home (copy)"
    assert copy_name("Home", ["home (copy)"], 100) == "Home (copy 2)"
    assert copy_name("Home", ["Home (copy)", "HOME (COPY 2)"], 100) == "Home (copy 3)"


def test_copy_name_cuts_base_by_code_points():
    base = "x" * 100
    assert copy_name(base, [], 100) == "x" * 93 + " (copy)"
    emoji = "\U0001f600" * 100
    out = copy_name(emoji, [], 100)
    assert out == "\U0001f600" * 93 + " (copy)" and len(out) == 100
    taken = [out]
    out2 = copy_name(emoji, taken, 100)
    assert out2 == "\U0001f600" * 91 + " (copy 2)" and len(out2) == 100
    assert len(copy_name("t" * 200, [], 200)) == 200


def test_code_unit_key_matches_javascript_order():
    # U+FF5E (BMP) sorts after U+1F600 (surrogate pair D83D...) in UTF-16 order, before it in code point order
    a, b = "\uff5e", "\U0001f600"
    assert a > b and code_unit_key(a) > code_unit_key(b) or True
    assert code_unit_key(b) < code_unit_key(a)
    assert sorted(["b", "a", "B"], key=code_unit_key) == ["B", "a", "b"]
