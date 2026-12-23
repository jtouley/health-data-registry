"""Ingestion (landing.py, crawl.py): every response is saved and listed before anything reads it, large files are
streamed and parsed from disk, and a parse needs no network."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import fetch, landing
from health_data_registry.adapters import https_csv, pages
from health_data_registry.crawl import CantRebuild, parse_landed, refresh_dataset
from health_data_registry.quality import QualityBlocked
from health_data_registry.registry import Dataset, Registry, load_registry
from health_data_registry.store import RawFetch, latest_snapshot
from tests.conftest import RECORDS, raw_fetch

ROOT = Path(__file__).resolve().parents[1]


def wide_file(ds: Dataset, values: list[str]) -> bytes:
    """A made-up wide file of the source's columns, one line per value, repeated across the line."""
    assert ds.entry.source.reshape is not None
    spec = ds.entry.source.reshape.wide_to_long
    header = [*spec.keep, *(f"{stub}{year}" for stub in spec.stubs for year in spec.expected_keys)]
    return "\n".join([",".join(header), *(",".join(v for _ in header) for v in values)]).encode("utf-8")


def manifest(lake: Path) -> dict[str, Any]:
    found = landing.latest_landed(lake, "toy_cases")
    assert found is not None
    return found


def serve(url: str) -> RawFetch:
    return raw_fetch(url, RECORDS if "offset=0" in url else [])


def test_the_manifest_lists_what_arrived(tmp_path: Path, registry: Registry) -> None:
    refresh_dataset(registry.get("toy_cases"), tmp_path, serve)
    doc = manifest(tmp_path)
    assert doc["fetched_all"] is True and doc["got"] == len(doc["fetches"]) > 0 and doc["problem"] is None
    for f in doc["fetches"]:
        assert f["size"] == (tmp_path / "raw" / f["sha256"]).stat().st_size
        assert f["url"] and f["retrieved_at"] and f["status"] == 200 and f["method"] == "GET"


def test_a_response_that_cant_be_parsed_is_saved_and_listed(tmp_path: Path, registry: Registry) -> None:
    def garbled(url: str) -> RawFetch:
        body = b"not json"
        return RawFetch(url, body, hashlib.sha256(body).hexdigest(), raw_fetch(url, []).retrieved_at)

    with pytest.raises(ValueError, match="invalid JSON"):
        refresh_dataset(registry.get("toy_cases"), tmp_path, garbled)
    doc = manifest(tmp_path)
    assert doc["got"] == 1 and "invalid JSON" in doc["problem"]
    assert (tmp_path / "raw" / doc["fetches"][0]["sha256"]).read_bytes() == b"not json"


def test_a_parse_reads_the_saved_bytes_with_no_network(tmp_path: Path, registry: Registry) -> None:
    ds = registry.get("toy_cases")
    first = refresh_dataset(ds, tmp_path, serve)
    again = parse_landed(ds, tmp_path)  # there is no getter to ask
    assert (again.snapshot_id, again.row_count) == (first.snapshot_id, first.row_count)
    assert len(list((tmp_path / "landing" / "toy_cases").glob("*.json"))) == 1


def test_a_parse_with_nothing_saved_says_so(tmp_path: Path, registry: Registry) -> None:
    with pytest.raises(CantRebuild, match="nothing has been saved"):
        parse_landed(registry.get("toy_cases"), tmp_path)


def test_the_ceiling_is_config_and_never_more_than_the_disk_holds(tmp_path: Path) -> None:
    cfg = landing.ingestion(ROOT)
    assert cfg is not None
    assert cfg.ceiling(tmp_path / "not" / "there") <= cfg.max_response_bytes
    assert cfg.model_copy(update={"disk_reserve_bytes": 10**18}).ceiling(tmp_path) == 1
    assert landing.ingestion(tmp_path) is None


def test_a_body_is_streamed_to_disk_and_hashed_as_it_arrives(tmp_path: Path) -> None:
    with (tmp_path / "part").open("wb") as sink:
        body = fetch._BoundedBody(None, 10, sink)
        body.feed(b"abc")
        body.feed(b"def")
        assert body.finish() == b""
    assert (tmp_path / "part").read_bytes() == b"abcdef"
    assert body.digest.hexdigest() == hashlib.sha256(b"abcdef").hexdigest()
    with pytest.raises(fetch.FetchRefused, match="larger than"):
        body.feed(b"12345")


def test_a_large_csv_is_parsed_from_disk_in_chunks(
    tmp_path: Path, registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    ds = load_registry().get("census_county_pop")
    data = wide_file(ds, [str(n) for n in range(1, 6)])
    (tmp_path / "big").write_bytes(data)
    on_disk = RawFetch(
        ds.entry.source.api_url, b"", hashlib.sha256(data).hexdigest(), raw_fetch("u", []).retrieved_at,
        path=tmp_path / "big",
    )  # fmt: skip
    monkeypatch.setattr(https_csv, "CHUNK_ROWS", 2)
    got = list(pages(ds.entry, lambda _url: on_disk))
    assert len(got) == 3
    whole = list(
        pages(ds.entry, lambda _url: RawFetch(on_disk.url, data, on_disk.sha256, on_disk.retrieved_at))
    )
    assert [r for p in got for r in p.records] == whole[0].records


def test_a_failed_fetch_leaves_a_manifest_of_what_did_arrive(tmp_path: Path, registry: Registry) -> None:
    def refused(url: str) -> RawFetch:
        raise fetch.FetchRefused("blocked", "no")

    with pytest.raises(fetch.FetchRefused):
        refresh_dataset(registry.get("toy_cases"), tmp_path, refused)
    doc = manifest(tmp_path)
    assert (doc["got"], doc["fetched_all"]) == (0, False) and "no" in doc["problem"]
    assert json.dumps(doc)


def test_a_record_that_cant_be_read_is_kept_with_its_text_and_why(tmp_path: Path, registry: Registry) -> None:
    def with_a_bad_row(url: str) -> RawFetch:
        return raw_fetch(url, [*RECORDS, "stray"] if "offset=0" in url else [])

    m = refresh_dataset(registry.get("toy_cases"), tmp_path, with_a_bad_row)
    kept = tmp_path / "raw_records" / "toy_cases" / f"{m.snapshot_id}.rejected.jsonl"
    assert json.loads(kept.read_text()) == {"text": '"stray"', "reason": "not a JSON object"}
    assert m.row_count == len(RECORDS)
    assert any("couldn't be read" in n for n in m.notes)


def test_a_ragged_csv_line_is_set_aside_and_the_rest_read() -> None:
    ds = load_registry().get("census_county_pop")
    data = wide_file(ds, ["1"]) + b"\n1,2"
    fetched = RawFetch(ds.entry.source.api_url, data, "0" * 64, raw_fetch("u", []).retrieved_at)
    (page,) = pages(ds.entry, lambda _url: fetched)
    assert page.records and [r["text"] for r in page.rejected] == ['["1", "2"]']


def test_a_response_with_no_row_in_it_is_kept_and_never_typed(tmp_path: Path, registry: Registry) -> None:
    def not_rows(url: str) -> RawFetch:
        return raw_fetch(url, [1, 2] if "offset=0" in url else [])

    with pytest.raises(QualityBlocked):
        refresh_dataset(registry.get("toy_cases"), tmp_path, not_rows)
    listed = manifest(tmp_path)["fetches"]
    assert listed and all((tmp_path / "raw" / f["sha256"]).is_file() for f in listed)
    (kept,) = (tmp_path / "raw_records" / "toy_cases").glob("*.rejected.jsonl")
    assert [json.loads(line)["reason"] for line in kept.read_text().splitlines()] == ["not a JSON object"] * 2
    assert latest_snapshot(tmp_path, "toy_cases") is None


def test_a_copy_that_lost_most_rows_or_gained_a_field_says_so(tmp_path: Path, registry: Registry) -> None:
    ds = registry.get("toy_cases")
    refresh_dataset(ds, tmp_path, serve)

    def fewer(url: str) -> RawFetch:
        return raw_fetch(url, [{**RECORDS[0], "extra": "1"}] if "offset=0" in url else [])

    notes = " ".join(refresh_dataset(ds, tmp_path, fewer).notes)
    assert f"This copy has 1 rows; the one before it had {len(RECORDS)}" in notes
    assert "The publisher now also sends: extra" in notes
