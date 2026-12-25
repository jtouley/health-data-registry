"""What get_series says where a published figure has no number: the code the publisher wrote, its meaning only where
the contract declares one, and "empty" only where the registry's copy shows an empty cell (hard rules 1 and 2).

The real contracts and semantic models, on hand-made query rows.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import tools
from health_data_registry.query import compile_metric
from health_data_registry.registry import Series, load_registry
from tests.fake_engine_helpers import undated_manifest

REG = load_registry(Path(__file__).resolve().parents[1])


class _Rows:
    def __init__(self, columns: list[str], row: list[Any]) -> None:
        self.out = {"columns": columns, "rows": [row], "method": "m"}

    def query_metric(self, *_a: Any, **_k: Any) -> dict[str, Any]:
        return self.out

    manifest = undated_manifest


def metric_reading(source_id: str, column: str) -> str:
    """A metric that reads this column as published."""
    sem = REG.get(source_id).semantic
    measure = next(m for m in sem.measures if m.column == column)
    return next(m.name for m in sem.metrics if m.measure == measure.name and m.aggregation == "none")


def status(source_id: str, column: str, **said: str | None) -> str:
    metric = metric_reading(source_id, column)
    s = Series(condition="x", label="x", metric=metric, measure="percent", time_dimension="year",
               place_coverage="the areas")  # fmt: skip
    fake = _Rows(["year", "v", "not_published", *said], [2020, None, True, *said.values()])
    rows, _, _ = tools.series_rows(fake, REG.get(source_id), s, [], None, None)  # type: ignore[arg-type]
    return rows[0].status


@pytest.mark.parametrize(
    ("source_id", "column", "said", "expected"),
    [
        # A code kept in the number's own field, with the meaning the flag column declares.
        ("cdc_heptracker", "rate", {"printed": "U"},
         'not published as a number: the publisher printed "U"; meaning: unavailable (CDC\'s Count column description, which the '
         "Rate column shares)"),
        # A code the contract doesn't list: shown, no meaning invented.
        ("cdc_heptracker", "rate", {"printed": "??"},
         'not published as a number: the publisher printed "??"; this source\'s notes say what its codes mean, where the publisher does'),
        # A flag the publisher keeps in another field.
        ("detroit_dhd_covid_demographics", "deaths", {"marked": "<16"},
         'no number is published for this row; the publisher marks it "<16"; meaning: the '
         "dashboard shows '<16' in place of the count (its published suppression marker); the count is suppressed and left empty"),
        # A free note in another field is no code: it stays in the flag column, and the cell was empty.
        ("nchs_resp_deaths_pct", "percent_deaths", {"marked": "Counts 1-9 are suppressed."},
         "suppressed or not published: the publisher's cell for this row is empty"),
        # The contract has a code for no number and no column keeps what was written: neither is claimed.
        ("cdc_hiv_prevalence_characteristics", "prevalence_rate", {},
         "suppressed or not published: no number for this row. The publisher's cell is empty or holds a code for "
         'no number ("—"), and the registry\'s copy doesn\'t keep which'),
    ],
)  # fmt: skip
def test_the_words_for_no_number(source_id: str, column: str, said: dict[str, str], expected: str) -> None:
    assert status(source_id, column, **said) == expected


@pytest.mark.parametrize(
    ("source_id", "column", "selected"),
    [
        ("cdc_schoolvaxview_kindergarten", "coverage_estimate", 'nullif(trim("estimate_as_published"), \'\')'),
        ("detroit_dhd_covid_demographics", "deaths", 'nullif(trim("deaths_flag"), \'\') END AS marked'),
        ("who_gho_hiv_incidence", "numeric_value", 'nullif(trim("value_text"), \'\')'),
    ],
)  # fmt: skip
def test_the_printed_text_is_read_with_the_figure(source_id: str, column: str, selected: str) -> None:
    cm = compile_metric(REG.get(source_id), metric_reading(source_id, column), group_by=[])
    assert selected in cm.sql
