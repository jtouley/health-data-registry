"""cdc_respnet's recorded finding: a season's all-ages, all-people clinical percent far from its other seasons.

Synthetic rows only (hard rule 5); the labels are CDC's. The check is a warning: the figure is kept and qualified,
never dropped or corrected (ADR 0018).
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import duckdb
import pytest
import yaml

from health_data_registry import tools
from health_data_registry.query import Engine
from health_data_registry.registry import load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch

ROOT = Path(__file__).resolve().parents[1]
RULE = "overall_clinical_percent_far_from_other_seasons"
SLICE = "estimate_type = 'Percent' AND age_category IN ('Overall', 'All') AND sex IN ('Overall', 'All') AND race IN ('Overall', 'All')"
COLUMNS = ("surveillance_network", "season", "date_type", "date", "age_category", "race", "sex", "state",
           "data_type", "estimate_type", "estimate")  # fmt: skip


def _rule() -> dict[str, str]:
    doc = yaml.safe_load((ROOT / "contracts" / "cdc_respnet.odcs.yaml").read_text(encoding="utf-8"))
    (rule,) = [q for q in doc["schema"][0]["quality"] if q["id"] == RULE]
    return rule


def _row(
    season: str, value: float, age: str = "All", state: str = "FluSurv-NET", date_type: str = "Season"
) -> dict[str, str]:
    """One clinical row shaped like CDC's: a season-level, all-people percent admitted to intensive care."""
    return {
        "surveillance_network": "FluSurv-NET", "season": season, "date_type": date_type,
        "date": season if date_type == "Season" else "2025-01-04", "age_category": age, "race": "All",
        "sex": "All", "state": state, "data_type": "Admitted to Intensive Care Unit", "estimate_type": "Percent",
        "rate_type": "Observed", "estimate": str(value),
    }  # fmt: skip


@pytest.mark.parametrize(
    ("rows", "flagged"),
    [
        ([_row("2023-24", 15.7), _row("2024-25", 16.7), _row("2025-26", 17.0)], 0),
        # MCP test resp, set C: FluSurv-NET 2025-26 at 72.8 against 13-18 in every other season.
        ([_row("2023-24", 15.7), _row("2024-25", 16.7), _row("2025-26", 72.8)], 1),
        # Only the all-ages, all-people figure is compared: an age group's own percent is not.
        ([_row("2023-24", 5.0, "0-17 years"), _row("2024-25", 40.0, "0-17 years")], 0),
        # A site is compared with its own other seasons, never with a median pooled with other sites.
        (
            [
                _row("2023-24", 15.7),
                _row("2024-25", 16.7),
                _row("2025-26", 40.0, state="Michigan"),
                _row("2024-25", 35.0, state="Michigan"),
            ],
            0,
        ),  # fmt: skip
        # A weekly row is compared with weekly rows only, never with the season figures.
        (
            [
                _row("2023-24", 15.7),
                _row("2024-25", 16.7),
                _row("2025-26", 40.0, date_type="Week Ending Date"),
            ],
            0,
        ),
        # Only one season: no other season to compare with, so nothing is named.
        ([_row("2025-26", 72.8)], 0),
        # Every other season at 0: any positive percent is more than twice the median, so it is named.
        ([_row("2023-24", 0.0), _row("2024-25", 0.0), _row("2025-26", 0.5)], 1),
    ],
)
def test_a_season_far_from_the_others_is_named_as_a_warning(rows: list[dict[str, str]], flagged: int) -> None:
    rule = _rule()
    assert rule["severity"] == "warn"
    db = duckdb.connect()
    db.execute(f"CREATE TABLE t ({', '.join(f'{c} VARCHAR' for c in COLUMNS[:-1])}, estimate DOUBLE)")
    db.executemany(
        f"INSERT INTO t VALUES ({', '.join('?' for _ in COLUMNS)})", [[r[c] for c in COLUMNS] for r in rows]
    )
    got = db.execute(rule["query"].replace("{object}", "t")).fetchall()
    assert got == [(flagged,)]


def test_the_finding_is_a_caveat_and_the_copy_is_still_written(tmp_path: Path) -> None:
    """Through the load path that serves it (contract parse and guard, build_snapshot, quality.run_rules): the
    far-off season is counted as a warning, LATEST is written, and the caveat is in plain words."""
    ds = load_registry(ROOT).get("cdc_respnet")
    records = [_row("2023-24", 15.7), _row("2024-25", 16.7), _row("2025-26", 72.8)]
    f = tmp_path / "p.ndjson"
    write_ndjson(f, records)
    lake = tmp_path / "lake"
    lake.mkdir()
    m = build_snapshot(lake, ds, [raw_fetch("https://data.cdc.gov/resource/kvib-3txy.json", records)], [f])
    assert (lake / "datasets" / "cdc_respnet" / "LATEST").exists()
    (result,) = [r for r in m.quality["results"] if r["test"] == RULE]
    assert (result["status"], result["rows_affected"]) == ("warn", 1)
    assert "openQuestions" not in result["checks"] and "contract" not in result["checks"]


def _rate(week: str, value: float) -> dict[str, str]:
    """One weekly rate row shaped like CDC's: all-ages, all-people FluSurv-NET hospitalisations per 100,000."""
    return {
        "surveillance_network": "FluSurv-NET", "season": "2025-26", "date_type": "Week Ending Date", "date": week,
        "age_category": "Overall", "race": "All", "sex": "All", "state": "FluSurv-NET", "data_type": "Weekly Rate",
        "estimate_type": "Rate", "rate_type": "Observed", "estimate": str(value),
    }  # fmt: skip


def test_the_finding_qualifies_only_answers_that_read_its_rows(tmp_path: Path) -> None:
    """The rule declares the rows it judges (its slice: the all-ages, all-people percents, #608), so its caveat
    reaches the percent admitted to intensive care, which reads them, and never the weekly rate, which doesn't."""
    reg = load_registry(ROOT)
    ds = reg.get("cdc_respnet")
    # The slice the rule's own WHERE names (declaring it in the contract is the maintainer's; see the PR).
    quality = tuple(replace(r, slice=SLICE) if r.id == RULE else r for r in ds.contract.quality)
    ds = replace(ds, contract=replace(ds.contract, quality=quality))
    # FluSurv-NET's clinical rows label all ages Overall (the semantic model's age_group description).
    clinical = [
        _row(season, value, "Overall")
        for season, value in [("2023-24", 15.7), ("2024-25", 16.7), ("2025-26", 72.8)]
    ]
    records = [*clinical, _rate("2025-10-11", 1.2)]
    f = tmp_path / "p.ndjson"
    write_ndjson(f, records)
    lake = tmp_path / "lake"
    lake.mkdir()
    m = build_snapshot(lake, ds, [raw_fetch("https://data.cdc.gov/resource/kvib-3txy.json", records)], [f])
    (result,) = [r for r in m.quality["results"] if r["test"] == RULE]
    assert result["status"] == "warn" and result["slice"].startswith("estimate_type = 'Percent'")
    eng = Engine(registry=reg, lake=lake)
    words = "more than twice the median of the same network's other seasons"

    def notes(measure: str) -> str:
        out = tools.get_series(
            reg, eng, condition="FluSurv-NET", measure=measure, source_id=ds.id, fmt="json"
        )
        assert isinstance(out, dict) and out["rows"], out
        return " ".join(out["notes"])

    assert words in notes("percent")
    assert words not in notes("rate")


@pytest.mark.parametrize(
    ("slice_", "ok"),
    [
        ("estimate_type = 'Percent'", True),
        ("no_such_column = 1", False),
        ("1 = 1; DROP TABLE x", False),
        ("", False),
    ],
)
def test_a_rule_slice_is_one_guarded_condition(slice_: str, ok: bool) -> None:
    from health_data_registry.quality import QualityRuleInvalid, parse_rules

    rule = {**_rule(), "customProperties": [{"property": "slice", "value": slice_}]}
    doc = {"schema": [{"quality": [rule], "properties": [{"name": c} for c in COLUMNS]}]}
    if ok:
        assert parse_rules(doc, "toy")[0].slice == slice_
    else:
        with pytest.raises(QualityRuleInvalid):
            parse_rules(doc, "toy")
