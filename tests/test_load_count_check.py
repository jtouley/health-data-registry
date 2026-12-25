"""A full Socrata load is compared with the publisher's row count and last change, and read once more when they
don't match (#4). Fakes only: no publisher is asked."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from health_data_registry.adapters.socrata import count_url, load_state
from health_data_registry.crawl import COUNT_NOTE, parse_landed, rebuild_dataset, refresh_dataset
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import RawFetch
from tests.conftest import RECORDS, raw_fetch
from tests.raw_layer_helpers import REPO

N = len(RECORDS)
LONG_AGO, SINCE = 100, 4_000_000_000  # when the table last changed: before any read here, or after it began


class Publisher:
    """Answers the page, metadata and count links. `states` are (rowsUpdatedAt, count), one per time the two are
    asked, the last repeating; None fails that ask. `reads` are the rows of each paging pass, the last
    repeating; None fails that pass."""

    def __init__(
        self,
        states: Sequence[tuple[int, int] | None],
        reads: Sequence[list[dict[str, Any]] | None] = (RECORDS,),
    ) -> None:
        self.states, self.reads, self.urls = list(states), list(reads), list[str]()
        self.state: tuple[int, int] | None = None

    def __call__(self, url: str) -> RawFetch:
        self.urls.append(url)
        if "/api/views/" in url:
            self.state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
            if self.state is None:
                raise RuntimeError("the publisher answered with status 500")
            return raw_fetch(url, {"rowsUpdatedAt": self.state[0]})
        if "count" in url:
            assert self.state is not None
            return raw_fetch(url, [{"n": str(self.state[1])}])
        rows = self.reads.pop(0) if len(self.reads) > 1 else self.reads[0]
        if rows is None:
            raise RuntimeError("the publisher answered with status 500")
        return raw_fetch(url, rows)

    @property
    def passes(self) -> int:
        return sum("offset=0" in u for u in self.urls)


def _notes(notes: list[str]) -> list[str]:
    return [n for n in notes if n.startswith(COUNT_NOTE)]


def test_an_unchanged_table_is_read_once_and_its_checks_are_not_part_of_the_load(
    tmp_path: Path, registry: Registry
) -> None:
    pub = Publisher([(LONG_AGO, N)])
    made = refresh_dataset(registry.get("toy_cases"), tmp_path, pub)
    assert pub.passes == 1 and not _notes(made.notes)
    # The page first: a refused check, which blocks the host for the run, comes too late to stop the load.
    assert len(pub.urls) == 3 and "offset=0" in pub.urls[0]
    assert made.source_urls == [pub.urls[0]] and len(made.raw_sha256) == 1
    (landed,) = (tmp_path / "landing" / "toy_cases").glob("*.json")
    assert [f["url"] for f in json.loads(landed.read_text(encoding="utf-8"))["fetches"]] == [pub.urls[0]]


def test_a_table_that_changed_once_is_read_again_and_only_the_second_read_is_kept(
    tmp_path: Path, registry: Registry
) -> None:
    short, full = RECORDS[:-1], RECORDS
    pub = Publisher([(SINCE, N), (LONG_AGO, N)], reads=[short, full])
    made = refresh_dataset(registry.get("toy_cases"), tmp_path, pub)
    assert pub.passes == 2 and not _notes(made.notes)
    assert made.row_count == N and made.raw_sha256 == [raw_fetch("", full).sha256]
    assert parse_landed(registry.get("toy_cases"), tmp_path).raw_sha256 == made.raw_sha256


@pytest.mark.parametrize(
    ("states", "said", "changed"),
    [
        ([(SINCE, N)], N, True),  # changed during both reads
        ([(LONG_AGO, N + 2)], N + 2, False),  # stable, and more rows than were read
    ],
)
def test_a_load_that_never_matches_is_kept_and_says_both_counts(
    tmp_path: Path, registry: Registry, states: list[tuple[int, int]], said: int, changed: bool
) -> None:
    pub = Publisher(states)
    ds = registry.get("toy_cases")
    made = refresh_dataset(ds, tmp_path / "kept", pub)
    assert pub.passes == 2 and made.row_count == N
    (note,) = _notes(made.notes)
    assert f"counted {said:,} rows for this source, and {N:,} were read." in note
    assert ("changed while" in note) is changed
    # Read again from the saved bytes, with no network, it still says so.
    assert _notes(rebuild_dataset(ds, tmp_path / "kept", tmp_path / "out").notes) == [note]
    asked = len(pub.urls)
    assert parse_landed(ds, tmp_path / "kept").row_count == N and len(pub.urls) == asked


def test_a_second_read_that_fails_keeps_the_first_with_its_note(tmp_path: Path, registry: Registry) -> None:
    ds = registry.get("toy_cases")
    made = refresh_dataset(ds, tmp_path, Publisher([(LONG_AGO, N + 2)], reads=[RECORDS, None]))
    (note,) = _notes(made.notes)
    assert made.row_count == N and f"counted {N + 2:,} rows" in note
    lists = [json.loads(p.read_text()) for p in sorted((tmp_path / "landing" / "toy_cases").glob("*.json"))]
    assert [(d["got"], d["fetched_all"], bool(d["problem"])) for d in lists] == [
        (1, True, False),
        (0, False, True),
        (1, True, False),
    ]
    again = parse_landed(ds, tmp_path)
    assert again.raw_sha256 == made.raw_sha256 and _notes(again.notes) == [note]


def _checked(lake: Path) -> bool:
    newest = max((lake / "landing" / "toy_cases").glob("*.json"))
    return bool(json.loads(newest.read_text(encoding="utf-8"))["count_checked"])


def test_a_mismatch_is_said_though_the_second_count_could_not_be_read(
    tmp_path: Path, registry: Registry
) -> None:
    pub = Publisher([(LONG_AGO, N + 2), None])
    made = refresh_dataset(registry.get("toy_cases"), tmp_path, pub)
    (note,) = _notes(made.notes)
    assert pub.passes == 2 and f"counted {N + 2:,} rows" in note and _checked(tmp_path)


def test_a_count_that_could_not_be_read_claims_nothing_and_is_recorded(
    tmp_path: Path, registry: Registry, caplog: pytest.LogCaptureFixture
) -> None:
    pub = Publisher([None])
    made = refresh_dataset(registry.get("toy_cases"), tmp_path, pub)
    assert pub.passes == 1 and made.row_count == N and not _notes(made.notes)
    assert "couldn't be read" in caplog.text and not _checked(tmp_path)


def test_a_sample_is_not_compared_with_the_count(tmp_path: Path, registry: Registry) -> None:
    pub = Publisher([(LONG_AGO, N)])
    refresh_dataset(registry.get("toy_cases"), tmp_path, pub, max_rows=1)
    assert len(pub.urls) == 1


def test_the_count_asks_with_the_sources_own_filter() -> None:
    url = count_url("https://data.cdc.gov/resource/abcd-1234.json?$where=a%3D1&$select=a&$limit=5")
    assert parse_qs(urlsplit(url).query) == {"$where": ["a=1"], "$select": ["count(*) AS n"]}
    with pytest.raises(ValueError, match="grouped"):
        count_url("https://data.cdc.gov/resource/abcd-1234.json?$group=a")


def test_a_source_of_many_datasets_is_not_compared_with_one_datasets_count() -> None:
    pub = Publisher([(LONG_AGO, N)])
    with pytest.raises(ValueError, match="many datasets"):
        load_state(load_registry(REPO).get("cdc_nndss_weekly_2014_2021").entry, pub)
    assert not pub.urls
