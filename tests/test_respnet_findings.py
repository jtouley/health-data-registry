"""cdc_respnet's recorded finding: a season's all-ages, all-people clinical percent far from its other seasons.

Synthetic rows only (hard rule 5); the labels are CDC's. The check is a warning: the figure is kept and qualified,
never dropped or corrected (ADR 0018).
"""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
RULE = "overall_clinical_percent_far_from_other_seasons"


def _rule() -> dict[str, str]:
    doc = yaml.safe_load((ROOT / "contracts" / "cdc_respnet.odcs.yaml").read_text(encoding="utf-8"))
    (rule,) = [q for q in doc["schema"][0]["quality"] if q["id"] == RULE]
    return rule


def _row(season: str, value: float, age: str = "Overall") -> tuple[str, ...]:
    return (
        "FluSurv-NET",
        season,
        "Admitted to Intensive Care Unit",
        "Percent",
        age,
        "All",
        "All",
        str(value),
    )


@pytest.mark.parametrize(
    ("rows", "flagged"),
    [
        ([_row("2023-24", 15.7), _row("2024-25", 16.7), _row("2025-26", 17.0)], 0),
        # MCP test resp, set C: FluSurv-NET 2025-26 at 72.8 against 13-18 in every other season.
        ([_row("2023-24", 15.7), _row("2024-25", 16.7), _row("2025-26", 72.8)], 1),
        # Only the all-ages, all-people figure is compared: an age group's own percent is not.
        ([_row("2023-24", 5.0, "0-17 years"), _row("2024-25", 40.0, "0-17 years")], 0),
    ],
)
def test_a_season_far_from_the_others_is_named_as_a_warning(
    rows: list[tuple[str, ...]], flagged: int
) -> None:
    rule = _rule()
    assert rule["severity"] == "warn"
    db = duckdb.connect()
    db.execute(
        "CREATE TABLE t (surveillance_network VARCHAR, season VARCHAR, data_type VARCHAR, estimate_type VARCHAR, "
        "age_category VARCHAR, sex VARCHAR, race VARCHAR, estimate DOUBLE)"
    )
    db.executemany("INSERT INTO t VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
    got = db.execute(rule["query"].replace("{object}", "t")).fetchall()
    assert got == [(flagged,)]
