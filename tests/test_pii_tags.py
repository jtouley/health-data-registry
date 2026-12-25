"""A contract column's `tags` (`not_pii`, `pii`) is the one thing the row guard reads of a person's decision
(ADR 0016): the column is left out of the guard, or treated as an identifier, and every other column as before."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import duckdb
import pytest

from health_data_registry import private
from health_data_registry.adapters import PiiTags, pages
from health_data_registry.adapters.row_guard import RowLevelRefused
from health_data_registry.crawl import refresh_dataset
from health_data_registry.private_fill import fill
from health_data_registry.quality import PersonLevelFlagged
from health_data_registry.registry import Dataset, RegistryError, load_registry
from health_data_registry.staging import stage_entry
from health_data_registry.store import RawFetch
from tests.adapters.helpers import Site
from tests.conftest import CONTRACT, RECORDS, raw_fetch, write_registry
from tests.mdhhs_sti_pages import site_pages

ROOT = Path(__file__).resolve().parents[1]


def declared(tmp_path: Path, column: str, tags: str | None) -> Dataset:
    """The toy source with one more declared column, tagged as given: only its contract's text differs."""
    tagged = "" if tags is None else f"        tags: [{tags}]\n"
    contract = CONTRACT + (
        f"      - name: {column}\n"
        "        physicalType: VARCHAR\n"
        "        logicalType: string\n"
        "        description: As sent.\n"
        f"{tagged}"
        "        customProperties: [{property: role, value: attribute}]\n"
    )
    return load_registry(write_registry(tmp_path, contract=contract)).get("toy_cases")


def serving(records: list[dict[str, Any]]) -> Any:
    def get(url: str) -> RawFetch:
        return raw_fetch(url, records if "offset=0" in url else [])

    return get


def loaded(tmp_path: Path, column: str, tags: str | None, records: list[dict[str, Any]]) -> str:
    """Why the stored load of these records is flagged, or ""."""
    ds = declared(tmp_path / "reg", column, tags)
    try:
        refresh_dataset(ds, tmp_path / "lake", serving(records))
    except PersonLevelFlagged as e:
        return str(e)
    return ""


def test_the_contract_tag_alone_lets_an_identifier_column_through(tmp_path: Path) -> None:
    records = [{**r, "record_id": f"sample-{i}"} for i, r in enumerate(RECORDS)]
    assert "identifies individual people (record_id)" in loaded(tmp_path / "a", "record_id", None, records)
    assert loaded(tmp_path / "b", "record_id", "not_pii", records) == ""
    assert "record_id" in loaded(tmp_path / "c", "record_id", "reviewed", records)  # another tag says nothing


def test_a_not_pii_column_hides_nothing_about_the_others(tmp_path: Path) -> None:
    cases = [{"record_id": f"r{i}", "age": "34", "sex": "F", "onset_date": "2026-01-02"} for i in range(5)]
    why = loaded(tmp_path, "record_id", "not_pii", cases)
    assert "one row per case (age, sex, onset_date" in why
    assert "record_id" not in why


def test_a_pii_column_is_flagged_when_stored_and_refused_live(tmp_path: Path) -> None:
    records = [{**r, "note": "x"} for r in RECORDS]
    assert loaded(tmp_path / "plain", "note", None, records) == ""
    assert "marks as identifying people (note)" in loaded(tmp_path / "tagged", "note", "pii", records)
    ds = declared(tmp_path / "live", "note", "pii")
    tags = PiiTags.of(ds.contract)
    with pytest.raises(RowLevelRefused, match="note"):
        list(pages(ds.entry, serving(records), live=True, tags=tags))
    assert list(pages(ds.entry, serving(records), live=True))  # a caller that passes no tags is as before


def test_a_column_tagged_both_ways_is_refused(tmp_path: Path) -> None:
    with pytest.raises(RegistryError, match="pii or not_pii, never both"):
        declared(tmp_path, "note", "pii, not_pii")


def test_pii_wins_where_two_contracts_read_one_field(tmp_path: Path) -> None:
    open_ = declared(tmp_path / "a", "note", "not_pii").contract
    closed = declared(tmp_path / "b", "note", "pii").contract
    assert PiiTags.of(open_, closed) == PiiTags(pii=frozenset({"note"}))
    assert PiiTags.of(closed, open_) == PiiTags(pii=frozenset({"note"}))
    plain = declared(tmp_path / "c", "note", None).contract
    assert PiiTags.of(plain, open_) == PiiTags()  # another source's not_pii never loosens this one


@pytest.fixture(scope="module")
def sti() -> Dataset:
    return load_registry(ROOT).get("mdhhs_sti_county")


def tagged(ds: Dataset, column: str, tag: str) -> Dataset:
    columns = tuple(replace(c, tags=(tag,)) if c.name == column else c for c in ds.contract.columns)
    return replace(ds, contract=replace(ds.contract, columns=columns))


def test_the_staged_check_reads_the_tags(sti: Dataset) -> None:
    """The column a staging step makes is tagged under its contract name or its source field."""
    column = next(c for c in sti.contract.columns if c.source_field == "cell")
    contract = tagged(sti, column.name, "pii").contract
    present = {"Gender", "section", "area_heading", "area_name", "area_type", "area_code", "statistic",
               "table_row", *(str(y) for y in range(2001, 2025))}  # fmt: skip
    with pytest.raises(RowLevelRefused, match="cell"):
        stage_entry(duckdb.connect(), sti.entry, contract, "raw", table="t", present=present)


def test_the_private_fill_reads_the_tags(sti: Dataset, tmp_path: Path) -> None:
    ds = tagged(sti, next(c.name for c in sti.contract.columns if c.source_field == "Gender"), "pii")
    summary = fill(tmp_path, ds, Site(site_pages()), only=["s-0"], hold_host=False, sleep=lambda _s: None)
    assert summary.written == []
    assert any("reads as one row per person" in w and "Gender" in w for w in summary.warnings)
    assert not list(private.area(tmp_path, ds.id).glob("*.jsonl"))
