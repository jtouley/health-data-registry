"""Pull requests that change neighbouring sources merge cleanly: the generated files that list every source keep each
one apart (transform_gen), shown with git's own three-way merge."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from health_data_registry import transform_gen as tg
from health_data_registry.ratchet import GitError
from health_data_registry.registry import Registry, load_registry
from tests.contract_compatibility_helpers import _git

REGISTRY = load_registry(Path(__file__).resolve().parents[1])
COVERAGE = sorted(ds.id for ds in REGISTRY if ds.contract.coverage is not None)
LIVE = [ds.id for ds in tg.live_only(REGISTRY)]


def _merged(repo: Path, base: str, ours: str, theirs: str) -> str:
    """The file after merging two branches that each changed it."""
    file = repo / "generated"
    _git(repo, "init", "-q", "-b", "main")
    file.write_text(base, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "main")
    for branch, text in (("ours", ours), ("theirs", theirs)):
        _git(repo, "switch", "-q", "-c", branch, "main")
        file.write_text(text, encoding="utf-8")
        _git(repo, "commit", "-q", "-a", "-m", branch)
    _git(repo, "switch", "-q", "ours")
    _git(repo, "merge", "-q", "--no-edit", "theirs")  # raises on a conflict
    return file.read_text(encoding="utf-8")


def _with(*bumped: str, without: tuple[str, ...] = ()) -> Registry:
    """The registry with these contracts at another version, and without these sources."""
    datasets = {k: v for k, v in REGISTRY.datasets.items() if k not in without}
    for dataset_id in bumped:
        ds = datasets[dataset_id]
        datasets[dataset_id] = replace(ds, contract=replace(ds.contract, version="99.0.0"))
    return replace(REGISTRY, datasets=datasets)


def _coverage(*bumped: str, without: tuple[str, ...] = ()) -> str:
    return tg.coverage_declarations_sql(_with(*bumped, without=without))


def _live(*bumped: str, without: tuple[str, ...] = ()) -> str:
    """The committed live models, with these sources' first and last changing lines moved (the contract version and
    the last check's column) and without those."""
    text = (REGISTRY.root / tg.LIVE_MODELS_FILE).read_text(encoding="utf-8")
    for dataset_id in (*bumped, *without):
        start, end = f"  # {dataset_id}\n", f"  # end of {dataset_id}\n"
        head, rest = text.split(start)
        block, tail = rest.split(end)
        if dataset_id in without:
            text = head + tail
            continue
        version = f"contract_version: {REGISTRY.get(dataset_id).contract.version}\n"
        assert version in block
        before, last = block.replace(version, "contract_version: 99.0.0\n", 1).rsplit("column: ", 1)
        text = f"{head}{start}{before}column: moved_{last}{end}{tail}"
    return text


def _unmarked(text: str) -> str:
    """The file without the lines that keep sources apart."""
    ours = ("    -- ", "  # ", "    # ")
    return "".join(x for x in text.splitlines(keepends=True) if not x.startswith(ours))


BOTH = pytest.mark.parametrize(
    ("made", "ids"), [(_coverage, COVERAGE), (_live, LIVE)], ids=["coverage", "live"]
)


@BOTH
def test_neighbouring_sources_changed_on_two_branches_merge(
    tmp_path: Path, made: Callable[..., str], ids: list[str]
) -> None:
    for n, pair in enumerate((ids[:2], ids[-2:])):
        repo = tmp_path / str(n)
        repo.mkdir()
        assert _merged(repo, made(), made(pair[0]), made(pair[1])) == made(*pair)


@BOTH
@pytest.mark.parametrize("at", [0, 1, -1], ids=["first", "between", "last"])
def test_a_source_added_beside_one_that_changes_merges(
    tmp_path: Path, made: Callable[..., str], ids: list[str], at: int
) -> None:
    new, neighbour = ids[at], ids[1] if at == 0 else ids[at - 1]
    without = made(without=(new,))
    assert _merged(tmp_path, without, made(), made(neighbour, without=(new,))) == made(neighbour)


@BOTH
def test_without_the_lines_between_them_the_same_change_conflicts(
    tmp_path: Path, made: Callable[..., str], ids: list[str]
) -> None:
    without = (ids[1],)
    texts = (made(without=without), made(), made(ids[0], without=without))
    with pytest.raises(GitError):
        _merged(tmp_path, *(_unmarked(t) for t in texts))


@pytest.mark.parametrize("marked", [True, False])
def test_a_field_added_after_the_version_merges_with_a_new_version(tmp_path: Path, marked: bool) -> None:
    """A change to what every source records there (#1087) beside any contract's version bump."""
    base, bumped = _live(), _live(LIVE[0])
    after = f"    # what the live read of {LIVE[0]} runs\n"
    added = base.replace(after, f"{after}    another_field: 1\n")
    texts = [base, bumped, added]
    if marked:
        assert "contract_version: 99.0.0\n" + after + "    another_field: 1\n" in _merged(tmp_path, *texts)
        return
    with pytest.raises(GitError):
        _merged(tmp_path, *(_unmarked(t) for t in texts))
