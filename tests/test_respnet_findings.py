"""cdc_respnet's recorded finding: a season's all-ages, all-people clinical percent far from its other seasons.

Synthetic rows only (hard rule 5); the labels are CDC's. The check is a warning: the figure is kept and qualified,
never dropped or corrected (ADR 0018).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pytest
import yaml

from health_data_registry import tools
from health_data_registry.registry import load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch
from tests.fixture_lake_helpers import built

ROOT = Path(__file__).resolve().parents[1]
RULE = "overall_clinical_percent_far_from_other_seasons"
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


def _rate_rows() -> list[dict[str, str]]:
    """Made-up cumulative rates: all patients at Michigan's site and all sites, women for all sites only."""
    return [
        _row("2025-26", value, age="Overall", state=state, date_type="Week Ending Date")
        | {"sex": sex, "data_type": "Cumulative Rate", "estimate_type": "Rate per 100,000"}
        for value, state, sex in (
            (40.0, "Michigan", "All"),
            (30.0, "Overall", "All"),
            (31.0, "Overall", "Female"),
        )
    ]


def test_a_season_answer_quotes_how_far_the_seasons_run(tmp_path: Path) -> None:
    engine, _ = built(tmp_path, "cdc_respnet", _rate_rows())
    out = tools.get_series(
        engine.registry, engine, condition="FluSurv-NET", locations=["Michigan"], source_id="cdc_respnet"
    )
    assert (
        "Not yet confirmed with the publisher: CDC gives October 1 to April 30 as the typical flu season"
        in str(out)
    )


def test_women_are_answered_for_all_sites_only_and_the_answer_says_so(tmp_path: Path) -> None:
    """CDC gives rates by sex for all sites combined only. Asked for one site, the tools have no row and say so
    (never an empty table); asked without a place, the figure comes with that fact beside it."""
    engine, _ = built(tmp_path, "cdc_respnet", _rate_rows())

    def women(**ask: Any) -> str:
        return str(
            tools.get_series(
                engine.registry, engine, condition="FluSurv-NET", source_id="cdc_respnet", sex="women", **ask
            )
        )

    assert "only for all sites of a network combined, not for one site or state" in women()
    michigan = women(locations=["Michigan"])
    assert "no row matches 'Michigan'" in michigan and "cdc_respnet places: Overall" in michigan
