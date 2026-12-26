"""A contract's published area figures (publishedAreaFigures) and the row guard (hard rule 4): the default stays
refused, and a declaration opens one field of one table, only beside a place and only for values that read as it says.
Made-up places and figures."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry.adapters import GuardTable, Page, guard_page
from health_data_registry.adapters.row_guard import RowLevelRefused, check_grain
from health_data_registry.registry import AreaFigure, RegistryError, _area_figures, load_registry

ROOT = Path(__file__).resolve().parents[1]
TABLE = "Vaccinations/Map"
PERCENT = AreaFigure(TABLE, "Measure Values", "percent")
COUNT = AreaFigure(TABLE, "Measure Values", "count")
FIELDS = ["Zip Code", "ATTR(Zip Code)", "Measure Values"]


def rows(*values: str, **extra: str) -> list[dict[str, Any]]:
    return [
        {"Zip Code": f"9990{i}", "ATTR(Zip Code)": f"9990{i}", "Measure Values": v, **extra}
        for i, v in enumerate(values)
    ]


def test_a_zip_table_of_figures_is_refused_unless_declared() -> None:
    with pytest.raises(RowLevelRefused):
        check_grain("t", FIELDS, rows("70.5%", "68.0%"))
    check_grain("t", FIELDS, rows("70.5%", "68.0%", ""), figures=[PERCENT])
    check_grain("t", FIELDS, rows("12", "1,204", "0"), figures=[COUNT])


@pytest.mark.parametrize(
    ("figure", "values"),
    [
        (PERCENT, ("70.5%", "12")),  # one value isn't a percent
        (PERCENT, ("170%",)),
        (PERCENT, ("", "")),  # nothing that reads as a figure
        (COUNT, ("70.5%",)),
        (COUNT, ("positive", "12")),
        (COUNT, ("1", "1", "1")),  # mostly ones: still one row per case
    ],
)
def test_values_that_do_not_read_as_declared_are_refused(figure: AreaFigure, values: tuple[str, ...]) -> None:
    with pytest.raises(RowLevelRefused):
        check_grain("t", FIELDS, rows(*values), figures=[figure])


def test_a_declaration_never_covers_a_person_trait_an_identifier_or_another_field() -> None:
    with pytest.raises(RowLevelRefused):
        check_grain("t", [*FIELDS, "Sex"], rows("70%", Sex="F"), figures=[PERCENT])
    with pytest.raises(RowLevelRefused):
        check_grain("t", [*FIELDS, "Age"], rows("70%", Age="4"), figures=[PERCENT])
    with pytest.raises(RowLevelRefused):
        check_grain("t", [*FIELDS, "Patient ID"], rows("70%"), figures=[PERCENT])
    other = AreaFigure(TABLE, "Another Field", "percent")
    with pytest.raises(RowLevelRefused):
        check_grain("t", FIELDS, rows("70%"), figures=[other])


def page(table: str, records: list[dict[str, Any]]) -> Page:
    return Page(fetch=None, records=records, layout={}, tables=(GuardTable(table, FIELDS, records),))  # type: ignore[arg-type]


def test_a_live_page_is_opened_only_for_the_declared_table() -> None:
    records = rows("70%", "68%")
    assert guard_page("s", page(TABLE, records), live=True, figures=[PERCENT]).person_level == ""
    with pytest.raises(RowLevelRefused):
        guard_page("s", page(TABLE, records), live=True)
    with pytest.raises(RowLevelRefused):
        guard_page("s", page("Vaccinations/Another map", records), live=True, figures=[PERCENT])
    assert guard_page("s", page("Vaccinations/Another map", records), figures=[PERCENT]).person_level


@pytest.mark.parametrize(
    "value",
    [[], {}, [{"table": "V/W", "field": "f"}], [{"table": "V/W", "field": "f", "is": "rows"}],
     [{"table": "", "field": "f", "is": "count"}], [{"table": "V/W", "field": "f", "is": "count", "more": 1}]],
)  # fmt: skip
def test_a_declaration_that_is_not_exact_is_refused(value: Any) -> None:
    with pytest.raises(RegistryError):
        _area_figures(value, "x")


def test_only_detroits_measles_map_is_declared() -> None:
    declared = {d.id: d.contract.area_figures for d in load_registry(ROOT) if d.contract.area_figures}
    assert declared == {
        "detroit_dhd_measles_vaccination": (
            AreaFigure("Vaccinations/MMR by Zip", "Measure Values", "percent"),
        )
    }
