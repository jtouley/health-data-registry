"""cdc_mmp_characteristics (the item tables of CDC's Medical Monitoring Project reports) through the real catalog.

Synthetic records only (hard rule 5): the figures are made up; the headings, answers and marks are CDC's.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from health_data_registry import tools
from health_data_registry.query import Engine
from tests.fixture_lake_helpers import built, fixture_records, passing, series, suggested

DS = "cdc_mmp_characteristics"
LABEL = "Adults with diagnosed HIV: {} (%), United States (CDC Medical Monitoring Project)"


def test_the_fixture_passes_every_rule(tmp_path: Path) -> None:
    passing(tmp_path, DS)


@pytest.mark.parametrize(
    ("words", "years"),
    [
        ("current cigarette smoking", [(2022, 11.1)]),
        ("electronic cigarette or vaping use in the past 30 days", [(2015, 6.1), (2022, 12.1)]),
        ("binge drinking in the past 30 days", [(2022, 13.1)]),
        ("use of any noninjection drugs in the past 12 months", [(2022, 14.1)]),
        ("use of any injection drugs in the past 12 months", [(2022, 15.1)]),
        ("major depression in the past 2 weeks", [(2015, 7.1), (2022, 16.1)]),
        (
            "physical violence by a romantic or sexual partner in the past 12 months",
            [(2021, 12.2), (2022, 17.1)],
        ),
        ("being threatened or forced to have unwanted sex in the past 12 months", [(2022, 18.1)]),
        ("being retained in care over the past 12 months", [(2021, 13.2), (2022, 19.1)]),
        ("missing at least one HIV care visit in the past 12 months", [(2021, 11.2), (2022, 20.1)]),
        ("a prescription of ART in the past 12 months (medical record)", [(2022, 21.1)]),
        ("a flu shot in the past 12 months", [(2021, 10.2), (2022, 22.1)]),
        ("sustained viral suppression over the past 12 months (medical record)", [(2015, 9.1), (2022, 23.1)]),
        (
            "a test for all of gonorrhea, chlamydia and syphilis in the past 12 months (medical record)",
            [(2022, 33.3)],
        ),
        ("homelessness at any time in the past 12 months", [(2022, 24.1)]),
        ("being transgender (share of all adults with diagnosed HIV)", [(2015, 8.1), (2022, 25.1)]),
    ],
)
def test_a_headline_item_reads_its_own_row_among_all_adults(
    tmp_path: Path, words: str, years: list[tuple[int, float]]
) -> None:
    got = series(passing(tmp_path, DS), condition=LABEL.format(words), source_id=DS)
    assert sorted((r["year"], r["value"]) for r in got) == years


@pytest.mark.parametrize(
    ("change", "rule"),
    [({"group_heading": None}, "one_row_per_answer"), ({"row_label": "Current smoker"}, "one_row_per_item")],
)
def test_a_broken_load_fails_its_rule(tmp_path: Path, change: dict[str, str | None], rule: str) -> None:
    records = fixture_records(DS)
    if "group_heading" in change:
        for r in records:
            if r["table_number"] == "Table 7":
                r.update(change)
    else:
        records.append(dict(records[0], cycle_year="2022", row_number="99", outcome="Total population"))
    _engine, manifest = built(tmp_path, DS, records)
    assert manifest.quality is not None and manifest.quality["rule_errors"] == []
    assert {r["test"]: r["status"] for r in manifest.quality["results"]}[rule] == "fail"


def _with_answers(tmp_path: Path) -> Engine:
    """The fixture with made-up answers added under CDC's own headings, as its reports print them."""
    records = fixture_records(DS)
    added = [
        (2015, "Table 10", "Anxietye", "Mild anxiety", 5.1),
        (2015, "Table 10", "Anxietye", "Severe anxiety", 5.3),
        (2022, "Table 10", "Symptoms of generalized anxiety disordere", "Mild anxiety", 6.1),
        (2022, "Table 10", "Symptoms of generalized anxiety disordere", "Moderate anxiety", 6.2),
        (2022, "Table 10", "Symptoms of generalized anxiety disordere", "Severe anxiety", 6.3),
        (2015, "Table 2", "Incarcerated >24 hours, past 12 months", "Yes", 3.1),
        (2022, "Table 2", "Incarcerated > 24 hours, past 12 months", "Yes", 3.2),
        (2020, "Table 2", "Evicted from housing, past 12 months", "Yes", 2.1),
        (2022, "Table 7", "Currently taking ART", "Yes", 91.1),
    ]
    for number, (year, table, heading, answer, value) in enumerate(added, 900):
        records.append(
            dict(
                records[0],
                cycle_year=str(year),
                cycle=f"{year} Cycle (June {year}–May {year + 1})",
                table_number=table,
                row_group=heading,
                row_label=answer,
                row_number=str(number),
                estimate_text=str(value),
                interval_text="1.0–99.0",
            )
        )
    engine, manifest = built(tmp_path, DS, records)
    assert manifest.quality is not None and manifest.quality["rule_errors"] == []
    return engine


@pytest.mark.parametrize(
    ("asked", "values"),
    [
        ("HIV anxiety", [5.1, 5.3, 6.1, 6.2, 6.3]),
        ("HIV anxiety symptoms", [5.1, 5.3, 6.1, 6.2, 6.3]),
        ("HIV severe anxiety", [5.3, 6.3]),
        ("HIV incarceration", [3.1, 3.2]),
        ("HIV eviction", [2.1]),
        ("HIV taking ART", [91.1]),
    ],
)
def test_a_doctors_short_words_read_the_answers_cdc_prints(
    tmp_path: Path, asked: str, values: list[float]
) -> None:
    got = series(_with_answers(tmp_path), condition=asked)
    assert sorted(r["value"] for r in got) == values
    assert all(r["condition"].startswith("Adults with diagnosed HIV:") for r in got)


@pytest.mark.parametrize(
    ("asked", "ask"),
    [
        ("anxiety", "HIV anxiety"),
        ("depression", "HIV depression"),
        ("homelessness", "HIV homelessness"),
        ("incarceration", "HIV incarceration"),
    ],
)
def test_a_word_that_means_more_than_hiv_is_pointed_to_the_hiv_question(
    tmp_path: Path, asked: str, ask: str
) -> None:
    engine = passing(tmp_path, DS)
    out = tools.get_series(engine.registry, engine, condition=asked, fmt="json")
    assert isinstance(out, dict) and out.get("rows", []) == []
    named = [line for line in out["nearest_served"] if "ask for '" in line]
    assert named and all(f"ask for '{ask}'" in line for line in named)


def test_viral_suppression_alone_names_the_hiv_question_where_no_source_can_be_read(tmp_path: Path) -> None:
    engine = passing(tmp_path, DS)
    out = tools.get_series(engine.registry, engine, condition="viral suppression", fmt="json")
    assert "ask for 'HIV viral suppression'" in str(out)


def test_anxiety_is_offered_and_another_disease_is_not_drawn_in_by_a_social_word() -> None:
    assert suggested("How common are anxiety symptoms among adults with HIV?", DS) is not None
    other = suggested("hepatitis C in people who are incarcerated", DS)
    assert other is None or other["can_answer"] == "no"
