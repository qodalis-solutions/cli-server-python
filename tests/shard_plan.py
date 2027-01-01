"""Which test file runs in which shard of CI's Build & Test (``QD_TEST_SHARD=<i>/<n>``).

Whole files are assigned, not single tests (the runs use ``--dist loadfile`` and many files share fixtures), greedily by cost: the
heaviest file first, each onto the shard with the least weight so far.  The weight of a file is its entry in ``shard_weights.json``
(approximate seconds, only the files that take a while), else a default that grows with its number of tests.  The plan depends only
on the file list, the weights and the test counts, so every shard computes the same plan, and a file that is new or unknown lands in
exactly one shard without anyone editing anything.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

WEIGHTS_FILE = Path(__file__).with_name("shard_weights.json")
#: Seconds a file without an entry is assumed to take: a base and a share per test.
DEFAULT_BASE = 0.5
DEFAULT_PER_TEST = 0.05


def parse_shard(value: str | None) -> tuple[int, int] | None:
    """``"2/4"`` -> ``(2, 4)``; ``None`` or an empty value -> ``None`` (no sharding).  A malformed value raises ``ValueError``."""
    if value is None or not value.strip():
        return None
    match = re.fullmatch(r"\s*(\d+)\s*/\s*(\d+)\s*", value)
    if match is None:
        raise ValueError(f"QD_TEST_SHARD must look like 2/4, not {value!r}")
    index, count = int(match.group(1)), int(match.group(2))
    if count < 1 or not 1 <= index <= count:
        raise ValueError(f"QD_TEST_SHARD {value!r}: the shard must be between 1 and the count")
    return index, count


def load_weights(path: Path = WEIGHTS_FILE) -> dict[str, float]:
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {key: float(value) for key, value in data.items() if not key.startswith("_")}


def weight_of(file: str, tests: int, weights: dict[str, float]) -> float:
    listed = weights.get(file)
    return listed if listed is not None else DEFAULT_BASE + DEFAULT_PER_TEST * tests


def assign(files: dict[str, int], count: int, weights: dict[str, float] | None = None) -> dict[str, int]:
    """``{file: shard}`` (shards number from 1) for ``files`` (``{path: number of tests}``): every file in exactly one shard."""
    weights = load_weights() if weights is None else weights
    load = [0.0] * count
    plan: dict[str, int] = {}
    for file in sorted(files, key=lambda f: (-weight_of(f, files[f], weights), f)):
        lightest = min(range(count), key=lambda i: (load[i], i))
        load[lightest] += weight_of(file, files[file], weights)
        plan[file] = lightest + 1
    return plan


def shard_loads(files: dict[str, int], count: int, weights: dict[str, float] | None = None) -> list[float]:
    """The estimated seconds of every shard, for the report of a run."""
    weights = load_weights() if weights is None else weights
    loads = [0.0] * count
    for file, shard in assign(files, count, weights).items():
        loads[shard - 1] += weight_of(file, files[file], weights)
    return loads


def from_environment() -> tuple[int, int] | None:
    return parse_shard(os.environ.get("QD_TEST_SHARD"))
