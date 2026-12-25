"""Shared by tests/test_source_cdc_atlasplus_hiv_historic.py and tests that need its AtlasPlus HIV records."""

from __future__ import annotations

DS = "cdc_atlasplus_hiv_historic"
URL = "https://www.cdc.gov/nchhstp/media/files/2025/05/AtlasPlus_historic-data-extract_20250430_1.csv"
A, R, G, T = (
    "Ages 13 years and older",
    "All races/ethnicities",
    "All gender identities",
    "All transmission categories",
)
DNA = "Data not available"


def _row(
    ind: str,
    year: str,
    age: str,
    race: str,
    sex: str,
    cases: str,
    rate: str,
    pop: str = "NULL",
    lci: str = "NULL",
    uci: str = "NULL",
) -> dict[str, str]:
    return {
        "Indicator": ind,
        "Year": year,
        "Geography": "US",
        "Age Group": age,
        "Race/Ethnicity": race,
        "Sex": sex,
        "Transmission Category": T,
        "Cases": cases,
        "Rate per 100000": rate,
        "Rate LCI": lci,
        "Rate UCI": uci,
        "Population": pop,
        "document_url": URL,
        "document_sha256": "1" * 64,
        "document_retrieved_at": "2026-12-12T00:00:00+00:00",
    }


RECORDS = [
    _row("HIV diagnoses", "2021", A, R, G, "1000", "10.0", "10000000"),
    _row("HIV diagnoses", "2022", A, R, G, "1100", "11.0", "10000000"),
    _row("HIV diagnoses", "2024", A, R, G, "1200", DNA),
    _row("HIV diagnoses", "2022", A, R, "Woman", "200", DNA),
    _row("HIV diagnoses", "2022", A, R, "Man", "800", DNA),
    _row("HIV diagnoses", "2022", A, R, "Transgender woman", "30", DNA),
    _row("HIV diagnoses", "2022", A, R, "Additional gender identity (AGI)", DNA, DNA),
    _row("HIV diagnoses", "2022", "13-24", R, G, "300", "8.0", "3750000"),
    _row("HIV diagnoses", "2022", "13–19", R, G, "90", "4.0", "2250000"),
    _row("HIV diagnoses", "2022", A, "Black/African American", G, "450", "35.0", "1285714"),
    _row("HIV diagnoses", "2022", A, "White", G, "250", "4.0", "6250000"),
    _row("HIV diagnoses", "2022", A, "Hispanic/Latino", G, "300", "15.0", "2000000"),
    _row("HIV diagnoses", "2022", A, "American Indian/Alaska Native", G, "10", "5.0", "200000"),
    _row("HIV deaths", "2022", A, R, G, "500", "5.0", "10000000"),
    _row("Linkage to HIV care", "2022", A, R, G, "880", "80.0", "1100"),
    _row("Unstable Housing or Homelessness", "2022", A, R, "Man", DNA, "17.0", lci="15.0", uci="19.0"),
    _row(
        "Unstable Housing or Homelessness", "2022", A, R, "Transgender", DNA, "40.0", lci="30.0", uci="50.0"
    ),
    _row("HIV Stigma", "2022", A, R, "Transgender", DNA, "30.5", lci="25.0", uci="36.0"),
]
