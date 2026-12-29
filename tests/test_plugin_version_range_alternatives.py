"""``||`` in a plugin version range: alternatives, any one of which may hold; an empty alternative is not a range."""

import pytest

from qodalis_cli_server_abstractions import is_valid_plugin_version_range, satisfies_plugin_version_range

RANGE = "^1.0.0-beta.30 || ^3.0.0"


@pytest.mark.parametrize("version", ["1.0.0-beta.35", "3.0.0", "3.4.1", "1.0.0b35"])
def test_a_version_in_any_alternative_satisfies(version):
    assert satisfies_plugin_version_range(version, RANGE) is True


@pytest.mark.parametrize("version", ["1.0.0-beta.29", "2.0.0", "4.0.0", None])
def test_a_version_in_none_does_not(version):
    assert satisfies_plugin_version_range(version, RANGE) is False


def test_comparators_inside_an_alternative_all_must_hold_and_alternatives_may_be_glued_or_spaced():
    assert satisfies_plugin_version_range("1.5.0", ">=1.2 <1.4 || >=1.5 <1.6") is True
    assert satisfies_plugin_version_range("1.4.0", ">=1.2 <1.4 || >=1.5 <1.6") is False
    assert satisfies_plugin_version_range("2.0.0", "1||2") is True


def test_an_alternative_of_star_accepts_everything():
    assert satisfies_plugin_version_range("9.9.9", "^1 || *") is True


@pytest.mark.parametrize("range_", [">=1.0 ||", "|| ^1", "^1 || || ^2", "^1 || abc", "||"])
def test_an_empty_or_unreadable_alternative_makes_the_range_invalid(range_):
    assert is_valid_plugin_version_range(range_) is False
    assert satisfies_plugin_version_range("1.0.0", range_) is False


def test_a_range_with_alternatives_is_valid():
    assert is_valid_plugin_version_range(RANGE) is True
