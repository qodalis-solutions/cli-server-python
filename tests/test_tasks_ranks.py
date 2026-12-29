"""The fractional-index ranks of the tasks plugin: between two ranks, before the first, after the last, many inserts in one place, the
64-character renumbering, ties by id."""

from __future__ import annotations

import functools

import pytest

from qodalis_server_tasks.ranks import (
    MAX_RANK_LENGTH,
    RANK_DIGITS,
    RankError,
    compare_by_rank_then_id,
    is_rank,
    needs_renumbering,
    rank_after,
    rank_before,
    rank_between,
    spread_ranks,
)


def strictly_increasing(items: list[str]) -> bool:
    return all(items[i - 1] < items[i] for i in range(1, len(items)))


def test_is_rank_accepts_base62_text_that_does_not_end_in_zero():
    for ok in ["V", "1", "z", "zV", "a0b", "10001", "0V"]:
        assert is_rank(ok), ok


def test_is_rank_refuses_the_empty_text_a_trailing_zero_other_characters_and_other_types():
    for bad in ["", "0", "a0", "a b", "a-b", "é", "_"]:
        assert not is_rank(bad), bad
    for bad in [None, 5, {}, []]:
        assert not is_rank(bad)


def test_the_digits_are_in_ascii_order_so_text_comparison_orders_ranks():
    assert "".join(sorted(RANK_DIGITS)) == RANK_DIGITS
    assert len(RANK_DIGITS) == 62


def test_rank_between_without_neighbours_is_the_middle_digit():
    assert rank_between(None, None) == "V"


def test_rank_between_two_ranks_is_strictly_between_them_for_every_pair_of_the_first_400_ranks():
    everything: list[str] = []
    for a in RANK_DIGITS:
        if a != "0":
            everything.append(a)
        for b in RANK_DIGITS:
            if b != "0":
                everything.append(a + b)
    ranks = sorted(r for r in everything if is_rank(r))[:400]
    for i in range(len(ranks)):
        for j in range(i + 1, len(ranks)):
            mid = rank_between(ranks[i], ranks[j])
            assert is_rank(mid)
            assert ranks[i] < mid < ranks[j], f"{ranks[i]} < {mid} < {ranks[j]}"


def test_adjacent_digits_make_a_longer_rank():
    assert rank_between("1", "2") == "1V"
    assert rank_between("a", "b") == "aV"
    assert rank_between("1", "1V") == "1G"
    assert rank_between("V", "W") == "VV"


def test_known_results_the_vectors_file_repeats_them_for_the_ports():
    assert rank_between("5", "505") == "503"
    assert rank_between("a", "z") == "n"
    assert rank_between("0V", "1") == "0l"


def test_before_the_first_rank_and_after_the_last():
    assert rank_between(None, "V") == "U"
    assert rank_between(None, "1") == "0V"
    assert rank_between("V", None) == "W"
    assert rank_between("z", None) == "zV"


def test_refuses_a_rank_that_is_not_below_the_other_equal_ranks_and_malformed_ranks():
    for a, b in [("b", "a"), ("a", "a"), ("a0", "b"), ("a", ""), ("a", "b!")]:
        with pytest.raises(RankError):
            rank_between(a, b)


def test_appending_500_times_keeps_a_strictly_increasing_order_and_short_ranks():
    items: list[str] = []
    last = None
    for _ in range(500):
        last = rank_between(last, None)
        items.append(last)
    assert strictly_increasing(items)
    assert all(is_rank(r) for r in items)
    # Growth is by one place every 31 appends once the digit is z: 500 appends stay far below the limit
    assert max(len(r) for r in items) <= 20


def test_prepending_500_times_keeps_a_strictly_decreasing_order():
    items: list[str] = []
    first = None
    for _ in range(500):
        first = rank_between(None, first)
        items.append(first)
    assert all(items[i - 1] > items[i] for i in range(1, len(items)))
    assert all(is_rank(r) for r in items)


def test_many_inserts_at_the_same_place_stay_between_and_distinct():
    first, upper = "V", "W"
    made: list[str] = []
    for _ in range(300):
        mid = rank_between(first, upper)
        assert first < mid < upper
        made.append(mid)
        upper = mid
    assert len(set(made)) == len(made)
    assert strictly_increasing(list(reversed(made)))


def test_many_inserts_just_before_the_second_grow_until_the_rank_passes_64_characters_which_asks_for_the_renumbering():
    lower, rank, steps = "V", "", 0
    while not needs_renumbering(rank) and steps < 2000:
        rank = rank_between(lower, "W")
        lower = rank
        steps += 1
    assert len(rank) == MAX_RANK_LENGTH + 1
    assert needs_renumbering(rank)
    assert not needs_renumbering("x" * MAX_RANK_LENGTH)
    # after the renumbering of a column of that size the ranks are short again and ordered
    renumbered = spread_ranks(steps + 2)
    assert strictly_increasing(renumbered)
    assert max(len(r) for r in renumbered) <= 3


def test_rank_after_and_rank_before_go_to_the_next_digit_and_past_z_to_a_longer_rank():
    assert rank_after(None) == "V"
    assert rank_after("V") == "W"
    assert rank_after("y") == "z"
    assert rank_after("z") == "zV"
    assert rank_after("zz") == "zzV"
    assert rank_after("zV") == "zW"
    assert rank_before("V") == "U"
    assert rank_before("2") == "1"
    assert rank_before("1") == "0V"
    assert rank_before("0V") == "0U"
    assert rank_before("01") == "00V"


def test_rank_after_and_rank_before_always_give_a_valid_rank_on_the_right_side():
    for r in ["1", "a", "z", "zz", "0V", "01", "Vz", "1z0z1"]:
        assert rank_after(r) > r, r
        assert is_rank(rank_after(r))
        assert rank_before(r) < r, r
        assert is_rank(rank_before(r))


def test_spread_ranks_makes_the_count_of_valid_ranks_in_increasing_order_with_room_between_them():
    for n in [0, 1, 2, 3, 10, 61, 62, 63, 100, 300, 3000]:
        ranks = spread_ranks(n)
        assert len(ranks) == n
        assert strictly_increasing(ranks), n
        assert all(is_rank(r) for r in ranks)
        for i in range(len(ranks)):
            mid = rank_between(ranks[i - 1] if i else None, ranks[i])
            assert mid < ranks[i] and (i == 0 or mid > ranks[i - 1])


def test_spread_ranks_is_deterministic_and_small_ranks_for_small_columns():
    assert spread_ranks(3) == ["F", "U", "j"]
    assert spread_ranks(1) == ["V"]
    assert spread_ranks(2) == ["K", "e"]


def test_spread_ranks_refuses_a_count_that_is_not_a_whole_number():
    for bad in [-1, 1.5]:
        with pytest.raises(RankError):
            spread_ranks(bad)


def test_equal_ranks_order_by_id_text_comparison():
    items = [{"id": "b", "rank": "V"}, {"id": "a", "rank": "V"}, {"id": "c", "rank": "U"}, {"id": "A", "rank": "V"}]
    assert [t["id"] for t in sorted(items, key=functools.cmp_to_key(compare_by_rank_then_id))] == ["c", "A", "a", "b"]
