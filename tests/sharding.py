"""Split the offline suite across CI runners: `--shard K/N` runs the test files of the Kth of N shares.

CI runs the suite as N shards, each on its own runner, and combines their coverage before it checks the floor on the
whole suite (.github/workflows/ci.yml, the Tests and CI result jobs). Shares are whole test files, balanced by time:
tests/shard_weights.json records each file's seconds, and each file goes to the shard with the least time so far,
heaviest first. A shard collects only its own files (tests/conftest.py ignores the others before collecting them),
so no runner spends its first minute collecting the tests other runners run, and a module's fixtures are set up on
one runner only. Every shard finds the same files in the same order and reads the same weights, so the N shards
together run each file, and so each test, exactly once.

A sharded run ends with each file's seconds (`shard-time <file> <seconds>`) and its slowest tests (FileTimes), so the
weights come from CI's own logs. To refresh them from a run of CI (more runs' logs may follow; each file takes the
median):

    for job in $(gh api "repos/{owner}/{repo}/actions/runs/RUN_ID/jobs?per_page=100" \
        --jq '.jobs[] | select(.name | startswith("Tests")) | .id'); do
      gh api "repos/{owner}/{repo}/actions/jobs/$job/logs"
    done | uv run python -m tests.sharding
"""

from __future__ import annotations

import fnmatch
import heapq
import json
import re
import statistics
import sys
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any

_SPEC = re.compile(r"([1-9][0-9]*)/([1-9][0-9]*)")
_TIME = re.compile(r"shard-time (\S+) ([0-9]+\.[0-9]+)\s*$")
_SLOWEST = 25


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
    """A test file's recorded seconds from tests/shard_weights.json (by its path from the repository root, e.g.
    "tests/test_fetch.py"), else its `default_s`, or 0 for a live check in tests/integration/ (CI runs none of its
    tests). A file that is missing or malformed is an error: CI's shards must all balance from the same weights."""
    doc = json.loads(path.read_text(encoding="utf-8"))
    default = float(doc["default_s"])
    recorded = {str(k): float(v) for k, v in doc["files"].items()}
    if default <= 0 or any(v < 0 for v in recorded.values()):
        raise ValueError(f"{path.name}: weights are seconds, default_s above 0 and no entry below 0")
    return lambda name: recorded.get(name, 0.0 if name.startswith("tests/integration/") else default)


def find_test_files(roots: Sequence[Path], patterns: Sequence[str], base: Path) -> list[str]:
    """Every file under `roots` (files or directories) whose name matches one of `patterns` (pytest's python_files),
    as a path from `base` with forward slashes, sorted and without repeats: the files the shards split. Hidden and
    __pycache__ directories are skipped, as pytest skips them."""
    found: set[str] = set()
    for root in roots:
        candidates = [root] if root.is_file() else sorted(root.rglob("*"))
        for path in candidates:
            parts = path.relative_to(root).parts if path != root else ()
            if any(p.startswith(".") or p == "__pycache__" for p in parts[:-1]):
                continue
            if path.is_file() and any(fnmatch.fnmatch(path.name, pat) for pat in patterns):
                found.add(path.resolve().relative_to(base.resolve()).as_posix())
    return sorted(found)


class FileTimes:
    """A pytest plugin for a sharded run (tests/conftest.py registers it): adds up each test's setup, call and
    teardown, and prints each file's total and the slowest tests at the end. Under pytest-xdist the controller sees
    every worker's reports, and only it has a terminal to print on."""

    def __init__(self) -> None:
        self.tests: dict[str, float] = {}

    def pytest_runtest_logreport(self, report: Any) -> None:
        self.tests[report.nodeid] = self.tests.get(report.nodeid, 0.0) + report.duration

    def pytest_terminal_summary(self, terminalreporter: Any) -> None:
        files: dict[str, float] = {}
        for test, seconds in self.tests.items():
            name = test.split("::", 1)[0]
            files[name] = files.get(name, 0.0) + seconds
        terminalreporter.write_line(f"The {_SLOWEST} slowest tests (setup, call and teardown):")
        for test, seconds in sorted(self.tests.items(), key=lambda t: (-t[1], t[0]))[:_SLOWEST]:
            terminalreporter.write_line(f"{seconds:8.2f}s {test}")
        for name, seconds in sorted(files.items()):
            terminalreporter.write_line(f"shard-time {name} {seconds:.2f}")


def refresh(logs: Iterable[str], path: Path, root: Path) -> int:
    """Rewrite the weights at `path` from the `shard-time` lines in `logs` and return how many files they timed. A
    file several runs named takes their median, and one no longer under `root` is left out. A file no log names keeps its recorded weight while it exists under
    `root` (tests/integration/ files, which run nothing in CI, keep their 0), and the default becomes the mean
    measured file, so a new file counts as an ordinary one until it is measured."""
    seen: dict[str, list[float]] = {}
    for line in logs:
        if m := _TIME.search(line):
            seen.setdefault(m[1], []).append(float(m[2]))
    if not seen:
        raise ValueError("no `shard-time` line in the logs: give the Tests jobs' logs of a CI run")
    measured = {
        name: round(statistics.median(times), 1) for name, times in seen.items() if (root / name).is_file()
    }
    if not measured:
        raise ValueError(f"the logs time no file that exists under {root}: give the logs of a newer CI run")
    doc = json.loads(path.read_text(encoding="utf-8"))
    kept = {name: s for name, s in doc["files"].items() if (root / name).is_file()}
    doc["files"] = dict(sorted({**kept, **measured}.items()))
    doc["default_s"] = max(round(statistics.fmean(measured.values()), 1), 0.1)
    path.write_text(json.dumps(doc, indent=1) + "\n", encoding="utf-8")
    return len(measured)


if __name__ == "__main__":
    here = Path(__file__).resolve().parent
    count = refresh(sys.stdin, here / "shard_weights.json", here.parent)
    sys.stdout.write(f"tests/shard_weights.json: {count} files from the logs\n")
