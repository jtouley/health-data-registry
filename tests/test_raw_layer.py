"""Hard rule 15 for every stored source: the raw records dbt reads hold each value exactly as the publisher sent it.

One test per stored source, from its synthetic transform fixture (tests/fixtures/transform/raw_records), so a new
source needs only its fixture, never a test file of its own (#1001, #1358) or a line in a list; the guard below names
a stored source that has none.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import transform_gen as tg
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch, without_whole_load
from tests.raw_layer_helpers import FIXTURES, NOT_LOADABLE_FROM_FIXTURE, REPO, STORED


def _kept(
    tmp_path: Path, registry: Registry, dataset_id: str, records: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The raw records a snapshot of `records` writes for dbt, read back."""
    ds = without_whole_load(registry, dataset_id).get(dataset_id)
    lake = tmp_path / "lake"
    lake.mkdir()
    sent = tmp_path / "records.ndjson"
    write_ndjson(sent, records)
    host = sorted(ds.entry.source.hosts)[0]
    build_snapshot(lake, ds, [raw_fetch(f"https://{host}/{dataset_id}", records)], [sent])
    files = list((lake / "raw_records" / dataset_id).glob("*.ndjson"))
    assert len(files) == 1
    return [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]


def _assert_kept_as_sent(sent: list[dict[str, Any]], kept: list[dict[str, Any]]) -> None:
    for record, row in zip(sent, kept, strict=True):
        assert {k: row[k] for k in record} == record


@pytest.mark.parametrize("dataset_id", STORED)
def test_a_stored_source_s_raw_layer_keeps_its_fixture_as_sent(tmp_path: Path, dataset_id: str) -> None:
    """A source's fixture files are loaded as one snapshot. A fixture with two files (cdc_nndss_weekly) models two
    loads for dbt, and the second is no complete publisher pull on its own: its quality checks can't be judged, so
    a refresh would refuse it alone. The raw layer keeps every row it is given, so the check holds either way."""
    records = [
        json.loads(line)
        for path in sorted((FIXTURES / dataset_id).glob("*.ndjson"))
        for line in path.read_text(encoding="utf-8").splitlines()
    ]
    assert records
    _assert_kept_as_sent(records, _kept(tmp_path, load_registry(REPO), dataset_id, records))


def test_every_stored_source_has_a_fixture() -> None:
    with_fixture = {p.name for p in FIXTURES.iterdir() if p.is_dir()}
    missing = sorted(set(STORED) - with_fixture)
    assert not missing, f"stored sources with no synthetic fixture in {FIXTURES}: {missing}"
    assert set(NOT_LOADABLE_FROM_FIXTURE) <= {ds.id for ds in tg.stored(load_registry(REPO))}
