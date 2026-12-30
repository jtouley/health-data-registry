"""A contract's published area figures (publishedAreaFigures) and the row guard (hard rule 4): the default stays
refused, and a declaration opens one field of one dashboard table, or named columns of one worksheet of one linked
spreadsheet, only for areas and only while the values read as it says. Made-up places and figures."""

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


# A spreadsheet's declaration: two columns of one worksheet, one row per area.
AREAS = "county"
SHARE = AreaFigure("Kids", "birthDoseCovg", "percent", "Made Up File", AREAS)
PLACE = AreaFigure("Kids", "Birth_Rank", "rank", "Made Up File", AREAS)
HEADS = [AREAS, "birthDoseCovg", "Birth_Rank"]


def sheet(*values: tuple[object, object, object]) -> list[dict[str, Any]]:
    return [dict(zip(HEADS, v, strict=True)) for v in values]


GOOD = (("Toy", "81.2", "1"), ("Sample", "79%", "2"), ("Else", ".", "*"), ("Other", 0, None))


def test_a_declared_worksheet_of_areas_is_read_and_undeclared_it_is_not() -> None:
    check_grain("t", HEADS, sheet(*GOOD), figures=[SHARE, PLACE])
    with pytest.raises(RowLevelRefused, match="no count"):
        check_grain("t", HEADS, sheet(*GOOD))
    with pytest.raises(RowLevelRefused):  # one declared column covers only itself
        check_grain("t", HEADS, sheet(*GOOD), figures=[SHARE])


@pytest.mark.parametrize(
    "rows",
    [
        (("Toy", "81", "1"), ("toy ", "80", "2")),  # an area repeats
        (("Toy", "81", "1"), ("", "80", "2")),  # a row with no area
        (("Toy", "101", "1"), ("Else", "80", "2")),  # not a percent
        (("Toy", "2019", "1"), ("Else", "80", "2")),
        (("Toy", "2019-03-04", "1"), ("Else", "80", "2")),
        (("Toy", "Medicaid", "1"), ("Else", "80", "2")),
        (("Toy", "81", "3"), ("Else", "80", "2")),  # a rank past the number of areas
        (("Toy", "81", "0"), ("Else", "80", "2")),
        (("Toy", "81", "1.5"), ("Else", "80", "2")),
        (("Toy", "81", "20190304"), ("Else", "80", "2")),
        (("Toy", ".", "1"), ("Else", "*", "2")),  # nothing but marks
    ],
)
def test_a_declared_worksheet_that_does_not_read_as_declared_is_refused(
    rows: tuple[tuple[object, object, object], ...],
) -> None:
    with pytest.raises(RowLevelRefused):
        check_grain("t", HEADS, sheet(*rows), figures=[SHARE, PLACE])


@pytest.mark.parametrize("other", ["Age", "Sex", "ZIP", "Race", "Onset Date", "Patient ID", "Birth"])
def test_a_person_field_anywhere_on_the_worksheet_voids_the_declaration(other: str) -> None:
    rows = [{**r, other: "7"} for r in sheet(*GOOD)]
    with pytest.raises(RowLevelRefused):
        check_grain("t", [*HEADS, other], rows, figures=[SHARE, PLACE])
    with pytest.raises(RowLevelRefused):  # in a cell below the header, outside the area column
        check_grain("t", HEADS, sheet(*GOOD), figures=[SHARE, PLACE], elsewhere=[("", other)])


def test_area_names_are_never_read_as_person_fields() -> None:
    check_grain("t", HEADS, sheet(*GOOD), figures=[SHARE, PLACE], elsewhere=[(AREAS, "Toy City")])


def test_a_count_of_ones_beside_declared_columns_is_still_refused() -> None:
    rows = [{**r, "Cases": "1"} for r in sheet(*GOOD)]
    with pytest.raises(RowLevelRefused, match="counts 1 on most rows"):
        check_grain("t", [*HEADS, "Cases"], rows, figures=[SHARE, PLACE])


# The tables the review of the dropped name rule made up: one row per person, or birth dates.
REVIEWED: list[tuple[list[str], list[object]]] = [
    (["Birth_Dt_Rank", "Mother_Birth_Dt_Rank"], ["20190304", "19900102"]),
    (["Birth_Dt_Rank", "Birth_Rank"], ["1551657600000", "2"]),
    (["Birth_Dt_Rank", "Birth_Rank"], ["43528", "1"]),
    (["Date Birth Rank", "Birth Rank"], ["20190304", "2"]),
    (["Birth Year Rank", "Birth Rank"], ["2019", "2"]),
    (["Birth Weight Rank", "Birth Order Rank"], ["3250", "2"]),
    (["county", "Birth_Coverage", "Birth_Rank"], ["Toy", "1", "2"]),
    (["county", "Birth_Coverage", "Birth_Coverage_2", "Cases"], ["Toy", "34", "29", "1"]),
    (["infant_id", "child_name", "Birth_Coverage", "Birth_Rank"], ["7", "A B", "1", "2"]),
    (["county", "Birth_Coverage", "Birth_Rank", "Cases"], ["Toy", "1", "2", "1"]),
    (["county", "Birth_Rank", "birthDose_Rank"], ["Toy", "2019", "2020"]),
]


@pytest.mark.parametrize(("fields", "row"), REVIEWED)
def test_the_reviewed_person_tables_are_refused(fields: list[str], row: list[object]) -> None:
    rows = [dict(zip(fields, row, strict=True))] * 2
    with pytest.raises(RowLevelRefused):
        check_grain("t", fields, rows)
    declared = [
        AreaFigure("Kids", f, "rank" if "Rank" in f else "percent", "Made Up File", fields[0])
        for f in fields
        if "irth" in f
    ]
    with pytest.raises(RowLevelRefused):
        check_grain("t", fields, rows, figures=declared)


def test_a_worksheet_page_is_opened_only_for_the_declared_file_and_sheet() -> None:
    def one(file: str, name: str) -> Page:
        table = GuardTable("t", HEADS, sheet(*GOOD), file=file, sheet=name)
        return Page(fetch=None, records=[], tables=(table,))  # type: ignore[arg-type]

    figures = [SHARE, PLACE]
    assert not guard_page("s", one("Made Up File", "Kids"), live=True, figures=figures).person_level
    for file, name in (("Another File", "Kids"), ("Made Up File", "Teens"), ("", "")):
        assert guard_page("s", one(file, name), figures=figures).person_level


@pytest.mark.parametrize(
    "value",
    [
        [{"file": "F", "worksheet": "W", "area": "a", "field": "f", "is": "count"}],
        [{"file": "F", "worksheet": "W", "field": "f", "is": "rank"}],
        [{"table": "V/W", "field": "f", "is": "rank"}],
    ],
)
def test_a_worksheet_declaration_that_is_not_exact_is_refused(value: Any) -> None:
    with pytest.raises(RegistryError):
        _area_figures(value, "x")


def test_only_the_report_card_workbooks_two_columns_are_declared() -> None:
    declared = {d.id: d.contract.area_figures for d in load_registry(ROOT) if d.contract.area_figures}
    where = ("Report Card All Data", "cntyname")
    assert declared == {
        "mdhhs_imm_report_cards": (
            AreaFigure("Child_Covg", "covgBirth", "percent", *where),
            AreaFigure("Child_Covg", "Birth_Rank", "rank", *where),
        )
    }
