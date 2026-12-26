"""The worked hand-off cases of #1302 that need no connector, on synthetic rows (hard rule 5).

What an answer suggests asking another connector, on which row, and how much it repeats. No IHME, PubMed or
OpenAlex call is made, and no GBD figure is stored (hard rule 7).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from health_data_registry import tools
from health_data_registry.registry import load_registry
from tests.toy_lake_helpers import toy_lake


def _series(tmp_path: Path, place: str) -> str:
    reg, eng = toy_lake(tmp_path)
    out: Any = tools.get_series(reg, eng, condition="syphilis", locations=[place])
    assert isinstance(out, str)
    return out


def test_a_plain_count_suggests_no_other_connector(tmp_path: Path) -> None:
    text = _series(tmp_path, "Michigan")
    assert "get_cause" not in text and "get_multi_location_trend" not in text
    assert "PubMed" not in text and "OpenAlex" not in text


def test_provenance_is_given_only_for_a_source_with_rows(tmp_path: Path) -> None:
    assert "Provenance for toy_cases" in _series(tmp_path / "a", "Michigan")
    empty = _series(tmp_path / "b", "Alaska")
    assert "Provenance for toy_cases" not in empty and "Name the source" not in empty
    assert "toy_cases" in empty  # the searched source keeps its short line


def test_a_measure_is_never_named_as_both_matching_and_not() -> None:
    reg = load_registry()
    matches = tools.series_for(reg, "chlamydia")
    for note in tools._unmatched_measures_said(reg, matches):
        matching, without = note.split("rows whose measure is ")[1:]
        assert not set(matching.split(";")[0].split(" or ")) & set(without.split(" have ")[0].split(" or "))
