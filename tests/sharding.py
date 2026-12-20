"""Split the offline suite across CI runners: `--shard K/N` runs the Kth of N shares of the collected tests.

CI runs the suite as N shards per Python version, each on its own runner, and combines their coverage before it
checks the floor on the whole suite (.github/workflows/ci.yml, the Tests and CI result jobs). The shares are
balanced by time: tests/shard_weights.json records the slowest tests' seconds, and each test goes to the shard with
the least time so far, heaviest first, not whole files, so a slow module's tests are spread over every shard. Every
shard collects the same tests in the same order and reads the same weights, so the N shards together run each test
exactly once.
"""

from __future__ import annotations

import heapq
import json
import re
from collections.abc import Callable, Sequence
from pathlib import Path

_SPEC = re.compile(r"([1-9][0-9]*)/([1-9][0-9]*)")


def parse(spec: str) -> tuple[int, int]:
    """'2/4' -> (2, 4): the shard's 1-based number and the number of shards."""
    m = _SPEC.fullmatch(spec.strip())
    if not m or int(m[1]) > int(m[2]):
        raise ValueError(f"--shard takes K/N with 1 <= K <= N, e.g. 2/4; got {spec!r}")
    return int(m[1]), int(m[2])


def split[T](
    items: Sequence[T], shard: int, of: int, weight: Callable[[T], float] | None = None
) -> tuple[list[T], list[T]]:
    """(the items shard `shard` of `of` runs, the rest), each in collection order.

    Without `weight`, round robin over the collection order. With it, by time: the items are placed heaviest first
    (ties in collection order), each on the shard with the least weight so far (ties: the lowest shard), so the few
    slow tests land on different shards and the rest fill around them. Every shard computes the same placement from
    the same items, so together the shards still run each item exactly once.
    """
    if weight is None:
        keep = [item for i, item in enumerate(items) if i % of == shard - 1]
        rest = [item for i, item in enumerate(items) if i % of != shard - 1]
        return keep, rest
    load = [(0.0, k) for k in range(of)]  # (weight so far, shard index): a heap, least loaded first
    heapq.heapify(load)
    placed = [0] * len(items)
    for i in sorted(range(len(items)), key=lambda i: (-weight(items[i]), i)):
        total, k = heapq.heappop(load)
        placed[i] = k
        heapq.heappush(load, (total + weight(items[i]), k))
    keep = [item for i, item in enumerate(items) if placed[i] == shard - 1]
    rest = [item for i, item in enumerate(items) if placed[i] != shard - 1]
    return keep, rest


def load_weights(path: Path) -> Callable[[str], float]:
    """A test id's recorded seconds from tests/shard_weights.json, else its `default_s`. A file that is missing or
    malformed is an error: CI's shards must all balance from the same weights."""
    doc = json.loads(path.read_text(encoding="utf-8"))
    default = float(doc["default_s"])
    recorded = {str(k): float(v) for k, v in doc["tests"].items()}
    if default <= 0 or any(v < 0 for v in recorded.values()):
        raise ValueError(f"{path.name}: weights are seconds, default_s above 0 and no entry below 0")
    return lambda nodeid: recorded.get(nodeid, default)
