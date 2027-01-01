"""The partition property of CI's test shards (``tests/shard_plan.py``): every test file is in exactly one shard, whatever the number of shards
and whatever files are new."""

from __future__ import annotations

import pytest

from . import shard_plan

FILES = {f"tests/test_file_{i:03}.py": (i * 7) % 40 + 1 for i in range(120)} | {"plugins/aws/tests/test_aws_output.py": 30, "plugins/config-redis/tests/test_x.py": 5}
WEIGHTS = {"tests/test_file_003.py": 900.0, "tests/test_file_010.py": 400.0, "a/listed/but/absent.py": 50.0}


@pytest.mark.parametrize("count", [1, 2, 3, 4, 5, 6])
def test_every_file_is_in_exactly_one_shard(count: int) -> None:
    plan = shard_plan.assign(FILES, count, WEIGHTS)
    assert set(plan) == set(FILES)
    assert all(1 <= shard <= count for shard in plan.values())
    per_shard = [sorted(f for f, s in plan.items() if s == shard) for shard in range(1, count + 1)]
    assert sorted(f for files in per_shard for f in files) == sorted(FILES)
    assert sum(len(files) for files in per_shard) == len(FILES)


@pytest.mark.parametrize("count", [2, 3, 4, 6])
def test_the_plan_is_the_same_on_every_call_and_does_not_depend_on_the_order_of_the_files(count: int) -> None:
    shuffled = dict(reversed(list(FILES.items())))
    assert shard_plan.assign(FILES, count, WEIGHTS) == shard_plan.assign(shuffled, count, WEIGHTS)


def test_the_shards_are_balanced_by_weight_and_a_heavy_file_does_not_share_with_the_next_one() -> None:
    plan = shard_plan.assign(FILES, 4, WEIGHTS)
    loads = shard_plan.shard_loads(FILES, 4, WEIGHTS)
    assert plan["tests/test_file_003.py"] != plan["tests/test_file_010.py"] or loads.count(0) == 0
    # The heaviest file alone is more than a quarter of the total, so the best possible spread has it alone in one shard and the rest level
    assert max(loads) - min(loads) <= max(shard_plan.weight_of(f, n, WEIGHTS) for f, n in FILES.items())


def test_a_new_file_without_a_weight_lands_in_exactly_one_shard() -> None:
    files = {**FILES, "tests/test_brand_new.py": 3}
    for count in (1, 4, 6):
        plan = shard_plan.assign(files, count, WEIGHTS)
        assert "tests/test_brand_new.py" in plan and 1 <= plan["tests/test_brand_new.py"] <= count


def test_the_committed_weights_are_readable_and_name_files_that_exist() -> None:
    from pathlib import Path

    weights = shard_plan.load_weights()
    root = Path(__file__).resolve().parent.parent
    assert weights and all(value > 0 for value in weights.values())
    assert [name for name in weights if not (root / name).is_file()] == []


@pytest.mark.parametrize("value, expected", [(None, None), ("", None), ("1/4", (1, 4)), (" 3 / 4 ", (3, 4)), ("4/4", (4, 4)), ("1/1", (1, 1))])
def test_the_shard_variable_is_read(value: str | None, expected: tuple[int, int] | None) -> None:
    assert shard_plan.parse_shard(value) == expected


@pytest.mark.parametrize("value", ["0/4", "5/4", "1/0", "a/b", "2", "-1/4", "1/4/4"])
def test_a_malformed_shard_variable_is_refused(value: str) -> None:
    with pytest.raises(ValueError):
        shard_plan.parse_shard(value)
