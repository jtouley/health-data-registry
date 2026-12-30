"""The row-level guard (hard rule 4): a table whose grain is one person is detected, whatever adapter reads it; a
live read of it is refused, and a stored load carries the flag."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from health_data_registry.adapters.extensions import resolved
from health_data_registry.adapters.row_guard import (
    RowLevelRefused,
    _ones_share,
    check_grain,
    is_identifier,
    is_measure_field,
    is_population_field,
    person_kind,
    unwrap,
)
from health_data_registry.registry import load_registry
from health_data_registry.staging import staged_source
from tests.conftest import RECORDS, raw_fetch
from tests.raw_layer_helpers import FIXTURES, REPO

# Shaped like Macomb County's ArcGIS layer Recovered_Cases_0902: its fields, with made-up values. One row per
# recovered case. It must never be ingested.
MACOMB_RECOVERED_FIELDS = [
    "OBJECTID", "Age", "Sex", "Race", "Ethnicity", "City", "Zip_Code", "Onset_Date", "Recovered_Date",
    "Hospitalized", "Status",
]  # fmt: skip
MACOMB_RECOVERED_ROWS = [
    {"OBJECTID": 1, "Age": 47, "Sex": "F", "Race": "White", "Ethnicity": "Not Hispanic", "City": "Warren",
     "Zip_Code": "48000", "Onset_Date": "2020-08-01", "Recovered_Date": "2020-08-31", "Hospitalized": "N",
     "Status": "Recovered"},
    {"OBJECTID": 2, "Age": 63, "Sex": "M", "Race": "Black", "Ethnicity": "Not Hispanic", "City": "Sterling Heights",
     "Zip_Code": "48001", "Onset_Date": "2020-08-03", "Recovered_Date": "2020-09-02", "Hospitalized": "Y",
     "Status": "Recovered"},
]  # fmt: skip


def test_macomb_recovered_cases_layer_is_refused() -> None:
    with pytest.raises(RowLevelRefused) as e:
        check_grain("Recovered_Cases_0902", MACOMB_RECOVERED_FIELDS, MACOMB_RECOVERED_ROWS)
    msg = str(e.value)
    assert "Recovered_Cases_0902" in msg and "one row per case" in msg
    assert "Warren" not in msg and "47" not in msg  # the refusal names fields, never a value


def test_macomb_layer_is_refused_from_its_fields_alone() -> None:
    with pytest.raises(RowLevelRefused):
        check_grain("Recovered_Cases_0902", MACOMB_RECOVERED_FIELDS)


@pytest.mark.parametrize(
    "field",
    ["Address", "Street_Address", "home address", "DOB", "Date_of_Birth", "BirthDate", "Case_ID", "CaseID",
     "PatientId", "MRN", "Last_Name", "first name", "Phone", "EMAIL", "record_id", "Case Number"],
)  # fmt: skip
def test_a_direct_identifier_refuses_even_an_aggregate_looking_table(field: str) -> None:
    assert is_identifier(field)
    with pytest.raises(RowLevelRefused) as e:
        check_grain("t", ["Year", "Cases", field])
    assert "identifies individual people" in str(e.value)


@pytest.mark.parametrize(
    "fields",
    [
        ["Age Group", "Sex", "Cases"],  # the classic aggregate
        ["Year", "Location", "SUM(Cases)", "SUM(Rate)"],  # Detroit's yearly worksheet
        ["Age Range", "Disease Type", "AGG(Count Suppressed)", "AGG(Counts)"],
        ["Race (group)", "CNT(Disease Type)"],
        ["Onset Date", "Case Count"],  # an epidemic curve: one person-level field, so not per person
        ["County", "Year", "Rate per 100,000"],
        ["Sex", "Race", "Number of Records"],
    ],
)
def test_aggregate_tables_pass(fields: list[str]) -> None:
    check_grain("t", fields)


def test_a_count_of_one_on_every_row_is_one_row_per_case() -> None:
    rows = [{"Age": 30, "Sex": "F", "Count": 1}, {"Age": 31, "Sex": "M", "Count": "1"}]
    with pytest.raises(RowLevelRefused) as e:
        check_grain("t", ["Age", "Sex", "Count"], rows)
    assert "counts 1 on most rows" in str(e.value)


def test_a_real_count_next_to_person_fields_passes() -> None:
    rows = [{"Age": 30, "Sex": "F", "Count": 1}, {"Age": 31, "Sex": "M", "Count": "1,204"}]
    check_grain("t", ["Age", "Sex", "Count"], rows)


def test_counts_that_are_all_empty_do_not_read_as_ones() -> None:
    rows = [{"Age": 30, "Sex": "F", "Count": None}, {"Age": 31, "Sex": "M", "Count": ""}]
    check_grain("t", ["Age", "Sex", "Count"], [*rows, {"Age": 32, "Sex": "F", "Count": 40}])
    # With no number at all the column is no count: the known edge, on the safe side.
    with pytest.raises(RowLevelRefused, match="no count"):
        check_grain("t", ["Age", "Sex", "Count"], rows)


def test_a_census_population_by_single_year_of_age_passes() -> None:
    # SC-EST2025-ALLDATA6 after its pivot: an exact age, sex, race and origin per row, and a population estimate.
    fields = ["SUMLEV", "STATE", "NAME", "SEX", "ORIGIN", "RACE", "AGE", "YEAR", "POPESTIMATE"]
    rows = [
        {"SEX": "0", "ORIGIN": "0", "RACE": "1", "AGE": a, "POPESTIMATE": str(5_000 + a)} for a in range(86)
    ]
    check_grain("census", fields, rows)


def test_a_population_column_of_ones_is_still_one_row_per_person() -> None:
    rows = [{"Age": 30 + i, "Sex": "F", "Population": 1} for i in range(3)]
    with pytest.raises(RowLevelRefused, match="counts 1 on most rows"):
        check_grain("t", ["Age", "Sex", "Population"], rows)


@pytest.mark.parametrize(
    ("field", "population"),
    [("Population", True), ("POPESTIMATE", True), ("POPESTIMATE2021", True), ("Pop Estimate", True),
     ("Population Type", False), ("Special Population", False), ("Population Served", False),
     ("Population Group", False), ("Pop", False)],
)  # fmt: skip
def test_population_fields_match_the_whole_name_only(field: str, population: bool) -> None:
    assert is_population_field(field) is population


@pytest.mark.parametrize(
    ("fields", "rows"),
    [
        (
            ["Age", "Sex", "Race", "Population Type"],
            [{"Age": 30, "Sex": "F", "Race": "W", "Population Type": "Jail"}],
        ),
        (
            ["Age", "Sex", "County", "Special Population"],
            [{"Age": 30, "Sex": "F", "Special Population": "Homeless"}],
        ),
        (["Age", "Sex", "Ethnicity", "Population"], []),
        (["Age", "Sex", "Race", "Population Served"], [{"Age": 30, "Sex": "F", "Population Served": ""}]),
        (["Age", "Sex", "Population"], [{"Age": 34, "Sex": "F", "Population": "Resident"}]),
    ],
)
def test_a_population_category_never_silences_the_no_count_rule(
    fields: list[str], rows: list[dict[str, object]]
) -> None:
    with pytest.raises(RowLevelRefused, match="no count"):
        check_grain("t", fields, rows)


def test_a_text_count_is_not_a_one() -> None:
    check_grain("t", ["Age", "Sex", "Count"], [{"Age": 1, "Sex": "F", "Count": "<6"}])


@pytest.mark.parametrize(
    ("field", "person"),
    [("Age", True), ("age_years", True), ("Age Group", False), ("Age_Range", False), ("AgeBand", False),
     ("onsetDate", True), ("Symptom Onset", True), ("ZIP", True), ("Sex", True), ("Gender", True),
     ("Race Category", False), ("Year", False), ("County", False),
     # An age bound is a group of ages (CDC's annual tables: "Haemophilus influenzae, ..., Age <5 years, ...").
     ("Invasive pneumococcal disease, Age <5 years, Confirmed", False), ("age >= 65", False), ("Ages \u226518", False),
     ("Invasive pneumococcal disease, All ages, Probable", False),
     ("Age 5", True), ("Age (years)", True),
     # ... and only the age: every other person-level kind in the same field is still one.
     ("ZIP code, age >= 65", True), ("Date of birth (age < 1)", True), ("Sex, All ages", True)],
)  # fmt: skip
def test_person_fields(field: str, person: bool) -> None:
    assert (person_kind(field) is not None) is person


@pytest.mark.parametrize(
    ("field", "measure"),
    [("SUM(Cases)", True), ("CNTD(Id)", True), ("Rate", True), ("Case Count", True), ("Year", False),
     ("Sex", False), ("Percent of total", True), ("POPESTIMATE", False), ("Population", False),
     ("Pop", False)],
)  # fmt: skip
def test_measure_fields(field: str, measure: bool) -> None:
    assert is_measure_field(field) is measure


GROUPS = st.sampled_from(["Age Group", "Sex", "Race", "Ethnicity", "County", "Year", "Week", "Location"])
MEASURES = st.sampled_from(["Cases", "SUM(Cases)", "Rate", "Deaths", "Count", "AGG(Counts)"])


@given(st.lists(GROUPS, min_size=1, max_size=5, unique=True), MEASURES)
def test_any_grouped_count_table_passes(groups: list[str], measure: str) -> None:
    check_grain("t", [*groups, measure])


PERSON = st.sampled_from(["Age", "Sex", "Race", "Zip_Code", "City", "Onset_Date", "Death_Date"])


@given(st.lists(PERSON, min_size=2, max_size=7, unique=True))
def test_two_person_fields_without_a_count_are_always_refused(fields: list[str]) -> None:
    with pytest.raises(RowLevelRefused):
        check_grain("t", ["OBJECTID", *fields])


def test_ones_share_skips_blank_cells_and_text_and_reads_thousands_separators() -> None:
    assert _ones_share([None, "", " ", "1", 1.0, "<6", True]) == (2, 2)
    assert _ones_share(["", None]) == (0, 0)  # nothing to read is not "every row is one"
    assert _ones_share(["1,"]) == (1, 1)  # a separator is dropped before the value is read
    assert _ones_share(["1", "2", "1,204"]) == (1, 3)


def test_refusals_list_every_field_that_gave_the_table_away() -> None:
    with pytest.raises(RowLevelRefused, match=r"\(Patient_Name, Street_Address\)"):
        check_grain("t", ["Patient_Name", "Street_Address", "Cases"])
    with pytest.raises(RowLevelRefused, match=r"\(Age, Sex for each row"):
        check_grain("t", ["Age", "Sex"])
    with pytest.raises(RowLevelRefused, match=r"next to Age, Sex, so each row"):
        check_grain("t", ["Age", "Sex", "Count"], [{"Count": 1}, {"Count": "1"}])
    with pytest.raises(RowLevelRefused, match=r"date \(Onset Date\) next to their Age, Sex"):
        check_grain("t", ["Age", "Sex", "Onset Date", "Cases"])


# ------------------------------------------------------------------- the reviewers' bypasses (PR 19 review)


def test_tableau_case_list_captions_are_read_through_their_wrappers() -> None:
    # One mark per case: ATTR(Age), ATTR(Sex), MDY(Onset Date), ATTR(City). Every caption used to slip past.
    fields = ["ATTR(Age)", "ATTR(Sex)", "MDY(Onset Date)", "ATTR(City)"]
    assert [person_kind(f) for f in fields] == ["age", "sex", "date", "city"]
    with pytest.raises(RowLevelRefused):
        check_grain("Case list", fields, [{"ATTR(Age)": 40, "ATTR(Sex)": "F"}])


def test_mostly_ones_is_one_row_per_case_even_with_one_two() -> None:
    fields = ["Age", "Sex", "Onset Date", "SUM(Number of Records)"]
    rows = [{"SUM(Number of Records)": 1}] * 99 + [{"SUM(Number of Records)": 2}]
    with pytest.raises(RowLevelRefused):
        check_grain("t", fields, rows)
    # without the date, the rule on counts alone still refuses it
    with pytest.raises(RowLevelRefused, match="counts 1 on most rows"):
        check_grain("t", ["Age", "Sex", "SUM(Number of Records)"], rows)


def test_person_fields_match_on_word_parts() -> None:
    fields = ["Patient Gender", "Age at Onset", "Residence ZIP", "Days Hospitalized"]
    assert [person_kind(f) for f in fields] == ["sex", "age", "zip", None]
    with pytest.raises(RowLevelRefused):
        check_grain("t", fields)


def test_a_measure_like_name_does_not_silence_the_guard() -> None:
    with pytest.raises(RowLevelRefused):
        check_grain("t", ["Age", "Sex", "Onset Date", "Value"])
    rows = [{"Age": 30, "Sex": "F", "Value": 1}, {"Age": 31, "Sex": "M", "Value": 1}]
    with pytest.raises(RowLevelRefused, match="counts 1 on most rows"):
        check_grain("t", ["Age", "Sex", "Value"], rows)


def test_a_rate_of_one_is_not_read_as_a_count_of_one() -> None:
    rows = [{"Rate": 1.0}, {"Rate": 1.0}]
    check_grain("t", ["Sex", "Race", "Rate"], rows)


def test_more_than_half_is_most() -> None:
    fields = ["Age", "Sex", "Count"]
    check_grain("t", fields, [{"Count": 1}, {"Count": 5}])  # half: not most
    with pytest.raises(RowLevelRefused):
        check_grain("t", fields, [{"Count": 1}, {"Count": 1}, {"Count": 5}])


@pytest.mark.parametrize(
    ("caption", "bare"),
    [("ATTR(Sex)", "Sex"), ("MDY(Onset Date)", "Onset Date"), ("ATTR(MDY(Onset Date)) (alias)", "Onset Date"),
     ("Age #2", "Age"), ("SUM(Cases)", "SUM(Cases)"), ("year ( Year )", "Year"), ("Location", "Location")],
)  # fmt: skip
def test_unwrap(caption: str, bare: str) -> None:
    assert unwrap(caption) == bare


@pytest.mark.parametrize(
    ("field", "kind"),
    [("Race", "race"), ("Hispanic or Latino", "ethnicity"), ("Res Zip", "zip"), ("Postal Code", "zip"),
     ("Town", "city"), ("Date of Death", "date"), ("Specimen Collection Date", "date"), ("Report_Date", "date"),
     ("SUM(Age)", None), ("CNT(Sex)", None), ("Year", None), ("WeekEnding Date", None), ("Diagnosis1", None),
     ("Confirmed & Probably Disease Date", None), ("County", None), ("c_Case Indicator", None)],
)  # fmt: skip
def test_person_kinds(field: str, kind: str | None) -> None:
    assert person_kind(field) == kind


# ------------------------------------------------------------------- every portal's pages are guarded


def _entry(portal: str):  # type: ignore[no-untyped-def]
    from tests.tableau_helpers import entry

    e = entry({"TByear": "a" * 64})
    return e.model_copy(update={"source": e.source.model_copy(update={"portal": portal})})


def _serve(monkeypatch: pytest.MonkeyPatch, kind: str, page: object) -> None:
    """Make the registered type ``kind`` hand back ``page``, so the core's guard is what is tested."""
    import dataclasses

    from health_data_registry import adapters

    t = adapters.TYPES[kind]
    monkeypatch.setitem(adapters.TYPES, kind, dataclasses.replace(t, pages=lambda read: iter([page])))


@pytest.mark.parametrize("portal", ["socrata", "https_csv", "who_gho", "tableau"])
def test_every_portals_pages_pass_the_guard(portal: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from health_data_registry import adapters
    from tests.tableau_helpers import raw

    entry = _entry(portal)
    rows = [{"age": "40", "sex": "F", "onset_date": "2026-01-02", "cases": "1"}]
    page = adapters.Page(fetch=raw("https://dash.example.gov/x", b"x"), records=rows)
    _serve(monkeypatch, entry.source.kind, page)
    (flagged,) = adapters.pages(entry, lambda u: page.fetch)  # ingestion: handed on whole, with the flag
    assert "toy_dashboard (dash.example.gov)" in flagged.person_level and flagged.records == rows
    with pytest.raises(RowLevelRefused, match=r"toy_dashboard \(dash.example.gov\)"):
        list(adapters.pages(entry, lambda u: page.fetch, live=True))
    fine = adapters.Page(fetch=page.fetch, records=[{"year": "2024", "cases": "1"}])
    _serve(monkeypatch, entry.source.kind, fine)
    assert list(adapters.pages(entry, lambda u: page.fetch)) == [fine]


def test_tableau_pages_are_guarded_per_worksheet_and_again_by_the_core(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from health_data_registry import adapters
    from tests.tableau_helpers import raw

    # Hard rule 4 has no opt-out (ADR 0016): the core guards each worksheet a page declares, and the page itself.
    sheet = adapters.GuardTable(
        "TB/TByear", ["ATTR(Age)", "ATTR(Sex)", "MDY(Onset Date)"], [{"ATTR(Age)": "40"}]
    )
    page = adapters.Page(
        fetch=raw("https://dash.example.gov/x", b"x"), records=[{"year": "2024"}], tables=(sheet,)
    )
    _serve(monkeypatch, "tableau", page)
    (flagged,) = adapters.pages(_entry("tableau"), lambda u: page.fetch)  # ingestion: handed on, flagged
    assert "TB/TByear" in flagged.person_level and flagged.records == page.records
    with pytest.raises(RowLevelRefused, match=r"TB/TByear"):  # a live read serves the page, so it is refused
        list(adapters.pages(_entry("tableau"), lambda u: page.fetch, live=True))
    projected = adapters.Page(
        fetch=page.fetch, records=[{"ATTR(Age)": 1, "ATTR(Sex)": "F", "MDY(Onset Date)": "x"}]
    )
    _serve(monkeypatch, "tableau", projected)
    (flagged,) = adapters.pages(_entry("tableau"), lambda u: page.fetch)
    assert "Onset Date" in flagged.person_level
    with pytest.raises(RowLevelRefused):
        list(adapters.pages(_entry("tableau"), lambda u: page.fetch, live=True))


def test_a_person_level_load_keeps_its_bytes_and_is_flagged(tmp_path: Path, registry: Any) -> None:
    """Ingestion gets the data in (ADR 0029): the guard's finding goes on the stored load; nothing is refused or
    deleted. The flagged load is never LATEST, so it is not served or published, and the copy before it stays."""
    from health_data_registry import landing
    from health_data_registry.crawl import parse_landed, refresh_dataset
    from health_data_registry.quality import PersonLevelFlagged
    from health_data_registry.store import Manifest, latest_snapshot

    def serve(records: list[dict[str, Any]]) -> Any:
        return lambda url: raw_fetch(url, records if "offset=0" in url else [])

    ds = registry.get("toy_cases")
    lake = tmp_path / "lake"
    clean = refresh_dataset(ds, lake, serve(RECORDS))
    assert clean.person_level == ""
    persons = [{**RECORDS[0], "patient_name": "Made Up"}, *RECORDS[1:]]
    for load in (lambda: refresh_dataset(ds, lake, serve(persons)), lambda: parse_landed(ds, lake)):
        with pytest.raises(PersonLevelFlagged, match=r"patient_name.*saved and flagged"):
            load()
    found = landing.latest_landed(lake, "toy_cases")
    assert found is not None and found["fetches"]
    saved = {f["sha256"] for f in found["fetches"]}
    assert saved <= {p.name for p in (lake / "raw").iterdir()}
    manifests = [Manifest.read(p) for p in lake.glob("datasets/toy_cases/run_date=*/*/manifest.json")]
    (flagged,) = [m for m in manifests if m.person_level]
    assert "patient_name" in flagged.person_level and "Made Up" not in flagged.person_level
    assert flagged.row_count == len(persons)
    latest = latest_snapshot(lake, "toy_cases")
    assert latest is not None and latest[1].snapshot_id == clean.snapshot_id


# ------------------------------------------------------------------------------- a count by name needs numbers

MEASURE_WORDS = [
    "count", "counts", "cases", "case_count", "deaths", "number", "num", "n", "total", "totals", "sum", "cnt",
    "freq", "frequency", "rate", "rates", "percent", "pct", "proportion", "incidence", "prevalence", "records",
    "number_of_records", "value", "visits", "admissions", "hospitalizations", "share", "ratio",
]  # fmt: skip


def _with(field: str, *values: Any) -> tuple[list[str], list[dict[str, Any]]]:
    return ["Age", "Sex", field], [{"Age": 47, "Sex": "F", field: v} for v in values]


@pytest.mark.parametrize("word", [*MEASURE_WORDS, "cell_text"])
def test_a_measure_named_column_counts_only_when_it_holds_a_digit(word: str) -> None:
    with pytest.raises(RowLevelRefused, match="no count"):
        check_grain("t", *_with(word, "Recovered", "", None))
    for value in ("<5", "1-4", "12.3%", "1,234", "5*", 7):
        check_grain("t", *_with(word, value, "*"))
    check_grain("t", ["Age", "Sex", word])  # no rows read: the name decides


@pytest.mark.parametrize("caption", ["SUM(Cases)", "CNT(Value)"])
def test_an_aggregated_caption_is_a_count_whatever_it_holds(caption: str) -> None:
    check_grain("t", *_with(caption, "", None))


def test_an_estimate_counts_only_by_its_whole_name_and_with_numbers() -> None:
    check_grain("t", *_with("estimate", "14.0", ""))
    for field, value in (("estimate", "Percent"), ("estimate_type", "14.0")):
        with pytest.raises(RowLevelRefused, match="no count"):
            check_grain("t", *_with(field, value))
    with pytest.raises(RowLevelRefused, match="no count"):
        check_grain("t", ["Age", "Sex", "estimate"])


@pytest.mark.parametrize("field", ["page_number", "row_number"])
def test_where_the_pdf_reader_found_a_value_is_never_a_count(field: str) -> None:
    with pytest.raises(RowLevelRefused, match="no count"):
        check_grain("t", *_with(field, "1", "2"))
    with pytest.raises(RowLevelRefused, match="no count"):
        check_grain("t", ["Age", "Sex", field])
    check_grain("t", *_with(f"case_{field}", "3"))  # matched whole: another field of this name is a number


def test_the_printed_value_is_matched_whole_and_read_for_ones() -> None:
    with pytest.raises(RowLevelRefused, match="no count"):
        check_grain("t", *_with("cell_text_note", "3"))
    with pytest.raises(RowLevelRefused, match="counts 1 on most rows"):
        check_grain("t", *_with("cell_text", "1", "1", "4"))


def test_every_sources_fixture_records_pass_the_guard() -> None:
    """Over the whole catalog, so the next source whose columns the guard misreads fails here: its raw records
    with their values, and the fields its staging extensions make, by name (as staging.stage_entry checks them)."""
    refused, checked = [], 0
    for ds in load_registry(REPO):
        files = sorted((FIXTURES / ds.id).glob("*.ndjson"))
        if not files:
            continue
        checked += 1
        rows = [
            json.loads(line) for p in files for line in p.read_text(encoding="utf-8").splitlines() if line
        ]
        keys = list(dict.fromkeys(k for r in rows for k in r))
        tables: list[tuple[str, list[str], list[dict[str, Any]]]] = [(ds.id, keys, rows)]
        if resolved(ds.entry.source.extensions, "staging"):
            made = staged_source(ds.entry, "raw", set(keys))[1]
            assert made is not None
            tables.append((f"{ds.id} (staged)", sorted(made), []))
        for name, fields, held in tables:
            try:
                check_grain(name, fields, held)
            except RowLevelRefused as e:
                refused.append(str(e))
    assert checked > 100 and not refused, refused


@pytest.mark.parametrize("zero", [0, 0.0, "0"])
def test_a_count_column_of_zeros_is_a_count(zero: object) -> None:
    check_grain("t", ["Sex", "Race", "Cases"], [{"Sex": "F", "Race": "A", "Cases": zero}])


def test_a_case_list_with_an_estimate_of_one_on_every_row_is_refused() -> None:
    row = {"Age": "34", "Sex": "F", "City": "Toy", "estimate": "1"}
    with pytest.raises(RowLevelRefused, match="counts 1 on most rows"):
        check_grain("t", list(row), [row] * 10)
    check_grain("t", list(row), [{**row, "estimate": str(1.5 + n)} for n in range(10)])


@pytest.mark.parametrize("mark", ["*", "-", "\u2020", "Suppressed", "Data suppressed", "<5"])
def test_counts_that_are_all_suppressed_are_still_counts(mark: str) -> None:
    """A small place whose every count is suppressed is shown with its marks (hard rule 2), not refused."""
    check_grain("t", ["Sex", "Race", "Cases"], [{"Sex": "F", "Race": "White", "Cases": mark}] * 2)
    with pytest.raises(RowLevelRefused):  # a mark in another column says nothing about a count
        check_grain("t", ["Sex", "Race", "Town note"], [{"Sex": "F", "Race": "White", "Town note": mark}] * 2)


# Made-up county coverage columns whose names hold "birth": figures about a group, not birth dates.
_BIRTH_FIGURES = ["county", "birthDoseCovg", "Birth_Coverage_Percent", "birthDose_Rank"]


def _birth_figures(*values: object) -> list[dict[str, object]]:
    return [dict(zip(_BIRTH_FIGURES, ("Toy", *values), strict=True))] * 2


@pytest.mark.parametrize("values", [("81.2", "79%", "3"), (".", "*", "."), ("0.81", "95.0 %", "12.0")])
def test_coverage_and_rank_columns_named_for_birth_are_not_birth_dates(values: tuple[object, ...]) -> None:
    if values[0] == ".":  # nothing but marks says nothing about what a column holds
        with pytest.raises(RowLevelRefused, match="no count"):
            check_grain("t", _BIRTH_FIGURES, _birth_figures(*values))
        return
    check_grain("t", _BIRTH_FIGURES, _birth_figures(*values))
    check_grain("t", _BIRTH_FIGURES)  # the staged-fields check: the rows were checked as they were read


@pytest.mark.parametrize(
    "values",
    [("2019-03-04", "80", "3"), ("81", "Medicaid", "3"), ("81", "80", "3.5"), ("81", "80", "second")],
)
def test_a_birth_column_holding_something_else_is_still_refused(values: tuple[object, ...]) -> None:
    with pytest.raises(RowLevelRefused, match="no count"):
        check_grain("t", _BIRTH_FIGURES, _birth_figures(*values))


@pytest.mark.parametrize("other", ["Age", "Sex", "ZIP", "Race", "Onset Date", "Birth"])
@pytest.mark.parametrize("figure", ["Birth_Coverage", "birth_rank", "Coverage", "Rank"])
def test_a_patient_list_with_a_coverage_or_rank_column_is_still_refused(other: str, figure: str) -> None:
    fields = [other, "Sex" if other != "Sex" else "Age", figure]
    rows = [{f: str(n) for f in fields} for n in range(2, 6)]
    with pytest.raises(RowLevelRefused, match="no count"):
        check_grain("t", fields, rows)


def test_a_patient_list_with_a_birth_date_is_still_refused() -> None:
    with pytest.raises(RowLevelRefused, match="identifies individual people"):
        check_grain(
            "t", ["Birth Date", "birthDoseCovg"], [{"Birth Date": "2019-03-04", "birthDoseCovg": "1"}]
        )
    with pytest.raises(RowLevelRefused, match="no count"):
        check_grain(
            "t",
            ["Birth", "ZIP", "Insurance Coverage"],
            [{"Birth": "3", "ZIP": "4", "Insurance Coverage": "1"}],
        )


@pytest.mark.parametrize("value", ["2019", "20190304", "3/4/2019", "1,204"])
def test_a_birth_coverage_column_holding_years_or_dates_is_still_refused(value: str) -> None:
    fields = ["Birth_Coverage", "birth_rank"]
    with pytest.raises(RowLevelRefused, match="no count"):
        check_grain("t", fields, [{"Birth_Coverage": value, "birth_rank": "1"}] * 2)


@pytest.mark.parametrize(
    "fields",
    [["Birth_Order", "Birth_Year"], ["Birth_Order", "birthDoseCovg"], ["birth_rank", "Birth Weight"]],
)
def test_a_birth_column_that_is_neither_coverage_nor_rank_is_still_refused(fields: list[str]) -> None:
    with pytest.raises(RowLevelRefused, match="no count"):
        check_grain("t", fields, [{f: "2" for f in fields}] * 2)


@pytest.mark.parametrize("field", ["Birth Date Coverage", "birthdate_rank", "DOB Coverage"])
def test_a_birth_date_named_as_a_coverage_or_rank_is_still_refused(field: str) -> None:
    with pytest.raises(RowLevelRefused, match="identifies individual people"):
        check_grain("t", [field], [{field: "1"}])
