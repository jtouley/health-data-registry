"""A contract's published area figures (publishedAreaFigures) and the row guard (hard rule 4): the default stays
refused, and a declaration opens one field of one dashboard table, or named columns of one worksheet of one linked
spreadsheet, only for areas and only while the values read as it says. Made-up places and figures."""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path
from typing import Any

import pytest

from health_data_registry.adapters import GuardTable, Page, guard_page
from health_data_registry.adapters.row_guard import PERCENT_NUMBER, RowLevelRefused, check_grain
from health_data_registry.registry import (
    AreaFigure,
    RegistryError,
    _area_figures,
    _check_area_figures,
    _group_one,
    load_registry,
)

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
        (PERCENT, ("70%", ">95%")),  # a mark the declaration doesn't list
        (PERCENT, ("70%", "<5%")),
        (PERCENT, ("70%", "*")),
        (PERCENT, ("70%", "N/A")),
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


def test_a_repeated_area_or_a_blank_place_with_other_text_is_refused() -> None:
    repeated = [
        {"Zip Code": "99901", "ATTR(Zip Code)": "99901", "Measure Values": v} for v in (["0%", "100%"] * 25)
    ]
    with pytest.raises(RowLevelRefused):
        check_grain("t", FIELDS, repeated, figures=[PERCENT])
    one_figure = [
        {"Zip Code": "99901", "ATTR(Zip Code)": "99901", "Measure Values": "50%" if i == 0 else ""}
        for i in range(50)
    ]
    with pytest.raises(RowLevelRefused):
        check_grain("t", FIELDS, one_figure, figures=[PERCENT])
    mixed = [
        {"Zip Code": "99901", "ATTR(Zip Code)": "99901", "Measure Values": "70%"},
        *[{"Zip Code": "", "ATTR(Zip Code)": "", "Measure Values": "positive"} for _ in range(49)],
    ]
    with pytest.raises(RowLevelRefused):
        check_grain("t", FIELDS, mixed, figures=[PERCENT])


def tagged(table: str, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    view, _, worksheet = table.partition("/")
    return [{**r, "view": view, "worksheet": worksheet} for r in records]


def page(table: str, records: list[dict[str, Any]]) -> Page:
    """One dashboard page: its table as the row guard reads it, and its records saying where they came from."""
    return Page(
        fetch=None,  # type: ignore[arg-type]
        records=tagged(table, records),
        layout={},
        tables=(GuardTable(table, FIELDS, records),),
    )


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
        _area_figures([{"property": "publishedAreaFigures", "value": value}], (), "x")


def test_a_declaration_does_not_open_another_worksheet_on_the_same_page() -> None:
    map_rows = [
        {"Zip Code": "99901", "Measure Values": "70%"},
        {"Zip Code": "99902", "Measure Values": "68%"},
    ]
    city_rows = [{"City": "Detroit"}, {"City": "Dearborn"}]
    records = [
        *tagged("Vaccinations/Map", map_rows),
        *tagged("Vaccinations/Other", city_rows),
    ]
    page_ = Page(
        fetch=None,  # type: ignore[arg-type]
        records=records,
        layout={},
        tables=(
            GuardTable("Vaccinations/Map", ["Zip Code", "Measure Values"], map_rows),
            GuardTable("Vaccinations/Other", ["City"], city_rows),
        ),
    )
    with pytest.raises(RowLevelRefused):
        guard_page("s", page_, live=True)
    with pytest.raises(RowLevelRefused):
        guard_page("s", page_, live=True, figures=[PERCENT])


def with_yearly(yearly: list[dict[str, Any]], mapped: list[dict[str, Any]]) -> Page:
    """One page with the yearly chart's table beside the map's."""
    return Page(
        fetch=None,  # type: ignore[arg-type]
        records=[*tagged("Vaccinations/Year", yearly), *tagged(TABLE, mapped)],
        layout={},
        tables=(
            GuardTable("Vaccinations/Year", ["Year", "Measure Values"], yearly),
            GuardTable(TABLE, FIELDS, mapped),
        ),
    )


def test_a_refused_declared_table_is_held_alone() -> None:
    yearly = [{"Year": "2025", "Measure Values": "70"}]
    mapped = [
        {"Zip Code": "99901", "ATTR(Zip Code)": "99901", "Measure Values": "70%"},
        {"Zip Code": "99902", "ATTR(Zip Code)": "99902", "Measure Values": ">95%"},
    ]
    got = guard_page("s", with_yearly(yearly, mapped), live=True, figures=[PERCENT])
    assert [r["worksheet"] for r in got.records] == ["Year"]
    assert got.person_level == ""
    assert got.rejected


def test_records_without_view_and_worksheet_do_not_take_a_declaration() -> None:
    records = rows("70%", "68%")
    bare = Page(fetch=None, records=records, layout={}, tables=(GuardTable(TABLE, FIELDS, records),))  # type: ignore[arg-type]
    with pytest.raises(RowLevelRefused):
        guard_page("s", bare, live=True, figures=[PERCENT])


def test_the_declaration_is_read_on_its_own_worksheet_s_rows_only() -> None:
    mapped = rows("70%", "68%")
    yearly = [{"Year": "2025", "Measure Values": "0.71"}]
    got = guard_page("s", with_yearly(yearly, mapped), live=True, figures=[PERCENT])
    assert len(got.records) == 3 and not got.rejected


def test_a_mark_the_contract_lists_for_a_dashboard_is_kept_and_another_refused() -> None:
    listed = dataclasses.replace(PERCENT, marks=("<5%", "N/A"))
    check_grain("t", FIELDS, rows("70%", "<5%", "N/A"), figures=[listed])
    for values in (("70%", ">95%"), ("<5%", "N/A")):  # a mark not listed; nothing but marks
        with pytest.raises(RowLevelRefused):
            check_grain("t", FIELDS, rows(*values), figures=[listed])


def test_the_map_s_staging_reads_the_guard_s_percent_and_the_contract_s_marks() -> None:
    ds = load_registry(ROOT).datasets["detroit_dhd_measles_vaccination"]
    (figure,) = ds.contract.area_figures
    columns = next(u.args["columns"] for u in ds.entry.source.extensions if u.name == "label_columns")
    cell = "Measure Values (alias)"
    assert columns["coverage_shown"][0]["when"][cell] == rf"({PERCENT_NUMBER})\s*%"
    assert columns["coverage_mark"][0]["when"][cell] == f"({'|'.join(re.escape(m) for m in figure.marks)})"


# A spreadsheet's declaration: two columns of one worksheet, one row per area.
AREAS = "county"
NAMES = frozenset({"toy", "sample", "else", "other"})
SHARE = AreaFigure("Kids", "birthDoseCovg", "percent", "Made Up File", AREAS, NAMES)
PLACE = AreaFigure("Kids", "Birth_Rank", "rank", "Made Up File", AREAS, NAMES)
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
        (("Toy", "<5", "1"), ("Else", "NA", "2")),  # nothing but marks
        (("Toy", "81", "1"), ("Else", "S", "2")),  # a mark the contract doesn't list
        (("Toy", "81", "1"), ("Else", "81*", "2")),
        (("Toy", "81", "1"), ("Else", "<200", "2")),  # a limit past the range
        (("Toy", "81", "1"), ("A Person", "80", "2")),  # not an area
        (("Toy", "81", "1"), ("10234", "80", "2")),
    ],
)
def test_a_declared_worksheet_that_does_not_read_as_declared_is_refused(
    rows: tuple[tuple[object, object, object], ...],
) -> None:
    with pytest.raises(RowLevelRefused):
        check_grain("t", HEADS, sheet(*rows), figures=[SHARE, PLACE])


@pytest.mark.parametrize("mark", ["<5", "<5%", ">95%", "\u226595", "NA", "n/a", "N/A", "*", "-"])
def test_the_usual_suppression_and_missing_marks_are_kept(mark: str) -> None:
    check_grain("t", HEADS, sheet(("Toy", mark, "1"), ("Else", "80", "2")), figures=[SHARE, PLACE])


def test_a_mark_the_contract_lists_is_kept() -> None:
    listed = dataclasses.replace(SHARE, marks=("S", "81*"))
    rows = sheet(("Toy", "S", "1"), ("Else", "81*", "2"), ("Other", "80", "3"))
    check_grain("t", HEADS, rows, figures=[listed, PLACE])


def test_a_spreadsheet_figure_is_never_taken_by_the_dashboard_rule() -> None:
    heads = ["zip", "city", "MMR_Rank"]
    rows = [dict(zip(heads, ("99901", "Toy City", rank), strict=True)) for rank in ("1", "2", "3")]
    declared = AreaFigure("Kids", "MMR_Rank", "rank", "Made Up File", AREAS, NAMES)
    with pytest.raises(RowLevelRefused):
        check_grain("t", heads, rows, figures=[declared])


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
        table = GuardTable("t", HEADS, sheet(*GOOD), file=file, sheet=name, declarable=True)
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
        _area_figures([{"property": "publishedAreaFigures", "value": value}], (), "x")


SAID = "The sheet W heads its columns a and f."
ITEM = {
    "file": "F",
    "worksheet": "W",
    "area": "a",
    "state": "Michigan",
    "counties": "place",
    "field": "f",
    "is": "rank",
}


@pytest.mark.parametrize("key", ["worksheet", "area", "field"])
def test_a_name_the_contract_does_not_give_the_sheet_is_refused(key: str) -> None:
    columns = load_registry(ROOT).datasets["mdhhs_imm_report_cards"].contract.columns
    prop = {"property": "publishedAreaFigures", "description": SAID, "value": [ITEM]}
    assert _area_figures([prop], columns, "x")
    with pytest.raises(RegistryError, match="does not"):
        _area_figures([{**prop, "value": [{**ITEM, key: "mistyped"}]}], columns, "x")


@pytest.mark.parametrize(
    "change",
    [{"file": "Report Card"}, {"table": "Child_Cov"}, {"field": "covgBrith"}],
)
def test_a_name_the_catalog_does_not_read_is_refused(change: dict[str, str]) -> None:
    ds = load_registry(ROOT).datasets["mdhhs_imm_report_cards"]
    first, *rest = ds.contract.area_figures
    _check_area_figures(ds.entry, ds.contract)
    wrong = dataclasses.replace(ds.contract, area_figures=(dataclasses.replace(first, **change), *rest))
    with pytest.raises(RegistryError):
        _check_area_figures(ds.entry, wrong)


def test_the_file_is_checked_against_the_patterns_group() -> None:
    assert _group_one(r"The (?:new )?(Toy|St\. Sample) file[)]") == r"Toy|St\. Sample"
    assert _group_one(r"(Toy (East|West))") == "Toy (East|West)"


def test_only_the_report_card_columns_and_the_measles_map_are_declared() -> None:
    declared = {d.id: d.contract.area_figures for d in load_registry(ROOT) if d.contract.area_figures}
    assert sorted(declared) == ["detroit_dhd_measles_vaccination", "mdhhs_imm_report_cards"]
    assert [(f.table, f.field, f.kind) for f in declared["detroit_dhd_measles_vaccination"]] == [
        ("Vaccinations/MMR by Zip", "Measure Values", "percent")
    ]
    where = ("Report Card All Data", "cntyname")
    assert [
        (f.table, f.field, f.kind, f.file, f.area, f.marks) for f in declared["mdhhs_imm_report_cards"]
    ] == [
        ("Child_Covg", "covgBirth", "percent", *where, ()),
        ("Child_Covg", "Birth_Rank", "rank", *where, ()),
    ]
    areas = declared["mdhhs_imm_report_cards"][0].areas
    assert {"michigan", "detroit", "keweenaw", "st. clair"} <= areas and "ohio" not in areas
