"""A catalog entry may declare that one row is a facility (ADR 0032): the row guard then reads that facility's
address, telephone, city and ZIP as its own, and nothing else changes. Made-up rows."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from health_data_registry.adapters.row_guard import RowLevelRefused, check_grain
from health_data_registry.registry import FacilityGrain

PAGE: list[dict[str, Any]] = [
    {
        "Facility ID": fid,
        "Facility Name": "SYNTHETIC HOSPITAL",
        "Address": f"{fid} SYNTHETIC WAY",
        "City/Town": "ALPHAVILLE",
        "State": "MI",
        "ZIP Code": "00000",
        "Telephone Number": "(000) 000-0000",
        "Measure ID": measure,
        "Score": "0.8",
    }
    for fid in ("999001", "999002")
    for measure in ("HAI_1_SIR", "HAI_2_SIR")
]


def check(rows: list[dict[str, Any]], facility_id: str | None = "Facility ID") -> None:
    check_grain("page", list(rows[0]), rows, facility_id)


def with_column(name: str, value: str = "x") -> list[dict[str, Any]]:
    return [{**r, name: value} for r in PAGE]


def test_a_declared_facility_page_passes() -> None:
    check(PAGE)


def test_without_the_declaration_the_same_page_is_flagged_as_before() -> None:
    with pytest.raises(RowLevelRefused, match="Address, Telephone Number"):
        check(PAGE, None)


@pytest.mark.parametrize(
    "column",
    [
        "Age", "Sex", "Onset Date", "Diagnosis Date", "Date of Birth", "Patient Name", "Patient ID", "Case ID",
        "MRN", "Race", "Patient ZIP", "Home Address", "Residence City",
    ],
)  # fmt: skip
def test_any_person_field_is_still_flagged_even_alone(column: str) -> None:
    with pytest.raises(RowLevelRefused, match=column):
        check(with_column(column))


def test_a_page_with_age_and_sex_is_flagged() -> None:
    with pytest.raises(RowLevelRefused):
        check([{**r, "Age": "41", "Sex": "F"} for r in PAGE])


@pytest.mark.parametrize("rows", [[{**PAGE[0], "Facility ID": ""}, *PAGE[1:]], PAGE])
def test_a_missing_or_part_empty_facility_id_fails(rows: list[dict[str, Any]]) -> None:
    named = "Facility ID" if rows[0]["Facility ID"] == "" else "CMS Number"
    with pytest.raises(RowLevelRefused, match="missing or empty"):
        check(rows, named)


def test_an_address_that_differs_within_a_facility_is_not_the_facilitys() -> None:
    rows = [{**PAGE[0], "Address": "2 OTHER STREET"}, *PAGE[1:]]
    with pytest.raises(RowLevelRefused, match="more than one Address"):
        check(rows)


@pytest.mark.parametrize("column", ["Patient ID", "Age"])
def test_a_persons_field_is_never_the_facility_id(column: str) -> None:
    with pytest.raises(RowLevelRefused, match="as its facility ID"):
        check(with_column(column), column)


def test_an_empty_facility_id_column_is_no_declaration() -> None:
    with pytest.raises(ValidationError):
        FacilityGrain(id_column="")
