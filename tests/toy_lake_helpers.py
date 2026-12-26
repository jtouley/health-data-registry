"""A one-source synthetic registry and lake (hard rule 5), shared by the hand-off tests."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import CATALOG, CONTRACT, RECORDS, SEMANTIC, raw_fetch, write_registry


def toy_lake(
    tmp_path: Path,
    catalog: str = CATALOG,
    contract: str = CONTRACT,
    semantic: str = SEMANTIC,
    records: Sequence[dict[str, str]] = RECORDS,
) -> tuple[Registry, Engine]:
    reg = load_registry(
        write_registry(tmp_path / "reg", catalog=catalog, contract=contract, semantic=semantic)
    )
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, list(records))
    build_snapshot(
        lake, reg.get("toy_cases"), [raw_fetch("https://data.cdc.gov/resource/t.json", list(records))], [f]
    )
    return reg, Engine(registry=reg, lake=lake)
