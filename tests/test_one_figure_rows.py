"""An analysis row for a figure published once for an area says what the figure covers (#771)."""

from __future__ import annotations

from pathlib import Path

from health_data_registry import analysis
from health_data_registry.query import Engine
from health_data_registry.registry import load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch

DS = "cdc_abcs_pneumococcal"
BUG = "Streptococcus pneumoniae"


def test_a_count_cdc_may_have_estimated_for_the_nation_says_so(tmp_path: Path) -> None:
    # The row's place once read only "as published".
    reg = load_registry(Path(__file__).resolve().parents[1])
    record = {
        "year": "2023", "value": "1200", "units": "Counts", "bacteria": BUG, "topic": "Number of Cases and Deaths",
        "viewby": "ALL", "viewby2": "Total cases",
    }  # fmt: skip
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "p.ndjson"
    write_ndjson(f, [record])
    build_snapshot(
        lake, reg.get(DS), [raw_fetch("https://data.cdc.gov/resource/en3s-hzsr.json", [record])], [f]
    )
    out = analysis.get_rate(
        reg, Engine(registry=reg, lake=lake), condition=BUG, year=2023, source_id=DS, fmt="json"
    )
    assert isinstance(out, dict), out
    places = [r[out["columns"].index("location")] for r in out["rows"]]
    # The figure is the nation's, and the answer says it is CDC's estimate, not a count of cases found.
    assert places == ["United States"], places
    assert any("CDC's estimates for the whole United States" in n for n in out["notes"]), out["notes"]
