"""Split the offline suite across CI runners: `--shard K/N` runs every Nth collected test, starting at the Kth.

CI runs the suite as N shards per Python version, each on its own runner, and combines their coverage before it
checks the floor on the whole suite (.github/workflows/ci.yml, the Tests and CI result jobs). Round robin over the
collection order, not whole files, so a slow module's tests are spread over every shard. Every shard collects the
same tests in the same order, so the N shards together run each test exactly once.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

_SPEC = re.compile(r"([1-9][0-9]*)/([1-9][0-9]*)")


def parse(spec: str) -> tuple[int, int]:
    """'2/4' -> (2, 4): the shard's 1-based number and the number of shards."""
    m = _SPEC.fullmatch(spec.strip())
    if not m or int(m[1]) > int(m[2]):
        raise ValueError(f"--shard takes K/N with 1 <= K <= N, e.g. 2/4; got {spec!r}")
    return int(m[1]), int(m[2])


def split[T](items: Sequence[T], shard: int, of: int) -> tuple[list[T], list[T]]:
    """(the items shard `shard` of `of` runs, the rest)."""
    keep = [item for i, item in enumerate(items) if i % of == shard - 1]
    rest = [item for i, item in enumerate(items) if i % of != shard - 1]
    return keep, rest
