"""The contract rules every CDC ABCs source shares, checked once for each of the five (#1001).

Each source's own bad records, which trip the rules that exist to catch them, stay in its own test file."""

from __future__ import annotations

import importlib
from types import ModuleType
from typing import Any

import pytest

from health_data_registry import tools
from health_data_registry.registry import load_registry
from tests.abcs import ROOT, statuses, typed

ABCS = (
    "cdc_abcs_group_a_strep",
    "cdc_abcs_group_b_strep",
    "cdc_abcs_haemophilus_influenzae",
    "cdc_abcs_meningococcal",
    "cdc_abcs_pneumococcal",
)


def _source(name: str) -> ModuleType:
    module = importlib.import_module(f"tests.test_source_{name}")
    assert name == module.DS
    return module


@pytest.mark.parametrize("name", ABCS)
def test_every_contract_rule_passes_on_publisher_shaped_records(name: str) -> None:
    source = _source(name)
    assert set(statuses(source.DS, source.RECORDS).values()) == {"pass"}


@pytest.mark.parametrize("name", ABCS)
def test_an_all_empty_unit_fails_its_fill_rate_rule(name: str) -> None:
    """A range check passes on a unit with no values, so each unit's fill-rate rule must fail instead."""
    source = _source(name)
    blanked = [
        {k: v for k, v in r.items() if not (k == "value" and r["units"] == source.PCT)}
        for r in source.RECORDS
    ]
    got = statuses(source.DS, blanked)
    assert got["percents_between_0_and_100"] == "pass"
    assert got["percent_values_present"] == "fail"


@pytest.mark.parametrize("name", ABCS)
def test_a_race_label_cdc_has_never_used_fails_the_race_label_rule(name: str) -> None:
    """#892: a race question is matched against CDC's four Race-view labels, so a new one is caught, not missed."""
    source = _source(name)
    relabelled = [
        {**r, "viewby2": "Asian"} if r.get("viewby") == "Race" and r.get("viewby2") == "Black" else r
        for r in source.RECORDS
    ]
    got = statuses(source.DS, relabelled)
    assert got["race_view_labels_are_known"] == "fail"
    assert statuses(source.DS, source.RECORDS)["race_view_labels_are_known"] == "pass"


@pytest.mark.parametrize("name", ABCS)
def test_no_race_rows_fails_the_race_fill_rate_rule(name: str) -> None:
    """The label rule passes on a table with no Race rows, so the Race view's fill-rate rule warns instead."""
    source = _source(name)
    got = statuses(source.DS, [r for r in source.RECORDS if r.get("viewby") != "Race"])
    assert got["race_view_labels_are_known"] == "pass"
    assert got["race_view_values_present"] == "warn"


@pytest.mark.parametrize("name", ABCS)
def test_a_percent_rescaled_to_0_to_100_trips_the_scale_warning(name: str) -> None:
    """#706: the notes rest on CDC's 0 to 1 scale, which the label's own bound (0 to 100) can't see change."""
    source = _source(name)
    rescaled = [
        {**r, "value": str(float(r["value"]) * 100)} if r["units"] == source.PCT and r.get("value") else r
        for r in source.RECORDS
    ]
    assert statuses(source.DS, rescaled)["percents_still_published_0_to_1"] == "warn"


def _mart(name: str, rows: list[dict[str, str]]) -> list[dict[str, Any]]:
    """The generated mart's own SQL over made-up intermediate rows."""
    sql = (ROOT / "transform" / "models" / "marts" / f"fct_{name}.sql").read_text()
    source = "(select *, false as is_total_row, 's' as _snapshot_id, 'h' as _raw_sha256 from t)"
    con = typed(rows)
    got = con.execute(sql.replace(f"{{{{ ref('int_{name}') }}}}", source))
    names = [c[0] for c in got.description]
    return [dict(zip(names, r, strict=True)) for r in got.fetchall()]


def _cell(year: str, topic: str, viewby: str, viewby2: str | None, units: str) -> dict[str, Any]:
    return {
        "year": year, "bacteria": "b", "topic": topic, "viewby": viewby, "viewby2": viewby2, "units": units,
        "value": "1",
    }  # fmt: skip


@pytest.mark.parametrize(
    ("name", "topic", "year", "stratum", "nation"),
    [
        ("cdc_abcs_group_a_strep", "Number of cases and deaths", "2022", "Total cases", True),
        ("cdc_abcs_group_a_strep", "Number of cases and deaths", "2020", "Number of deaths", True),
        ("cdc_abcs_group_a_strep", "Number of cases and deaths", "2020", "Total cases", False),
        ("cdc_abcs_group_b_strep", "Number of cases and deaths", "2024", "Early-onset cases", True),
        ("cdc_abcs_haemophilus_influenzae", "Number of cases and deaths", "2019", "Total cases", False),
        ("cdc_abcs_group_a_strep", "Number of cases and deaths", "2021", "Total cases", True),
        ("cdc_abcs_meningococcal", "Number of Cases and Deaths", "2024", "Total cases", True),
        ("cdc_abcs_meningococcal", "Number of Cases and Deaths", "2024", "NNDSS Total cases", True),
        ("cdc_abcs_pneumococcal", "Number of Cases and Deaths", "2024", "Number of survivals", False),
    ],
)
def test_a_count_is_placed_in_the_nation_only_where_cdcs_report_was_matched(
    name: str, topic: str, year: str, stratum: str, nation: bool
) -> None:
    (row,) = _mart(name, [_cell(year, topic, "ALL", stratum, "Counts")])
    assert (row["place_level"] == "nation") is nation, row["place"]
    assert row["coverage_note"].startswith(("CDC's national estimate", "confirmed and probable")) is nation


@pytest.mark.parametrize(
    ("name", "topic", "said"),
    [
        ("cdc_abcs_haemophilus_influenzae", "Syndromes", "0.562 is 56.2%"),
        ("cdc_abcs_meningococcal", "Syndromes", "0.38 is 38%"),
        ("cdc_abcs_pneumococcal", "Antibiotic resistance", "0.735 is 73.5%"),
        ("cdc_abcs_group_a_strep", "Antibiotic resistance", "CDC doesn't say whether"),
        ("cdc_abcs_group_b_strep", "Syndromes", "CDC doesn't say whether"),
    ],
)
def test_a_percent_note_gives_the_scale_only_where_cdcs_report_was_matched(
    name: str, topic: str, said: str
) -> None:
    (row,) = _mart(name, [_cell("2024", topic, "ALL", "x", "Percent")])
    assert said in row["unit_note"], row["unit_note"]


@pytest.mark.parametrize("view", ["Infants, early and late-onset", "Early-onset, by race"])
def test_an_infant_onset_row_says_per_1000_live_births_only_where_a_report_does(view: str) -> None:
    rate = "Per 100,000 population"
    got = _mart(
        "cdc_abcs_group_b_strep",
        [_cell(y, "Case rates", view, "Early-onset", rate) for y in ("1998", "2024")],
    )
    notes = {r["year"]: r["unit_note"] for r in got}
    assert notes[2024].startswith("per 1,000 live births")
    assert "CDC's data don't say" in notes[1998] and not notes[1998].startswith("per 1,000")
    assert {r["unit"] for r in got} == {rate}  # CDC's label is kept as sent


@pytest.mark.parametrize(
    ("name", "metric", "value", "said"),
    [
        ("cdc_abcs_haemophilus_influenzae", "hi_syndrome_share", 0.562, "= 56.2%"),
        ("cdc_abcs_meningococcal", "imd_syndrome_share", 0.38, "= 38%"),
        ("cdc_abcs_pneumococcal", "antibiotic_resistance_percent", 0.735, "= 73.5%"),
        ("cdc_abcs_group_a_strep", "emm_type_share", 0.5, ""),
        ("cdc_abcs_group_b_strep", "gbs_syndrome_share", 0.5, ""),
    ],
)
def test_a_share_is_said_as_a_percent_only_where_its_scale_is_declared(
    name: str, metric: str, value: float, said: str
) -> None:
    ds = load_registry(ROOT).get(name)
    unit = ds.semantic.measure(ds.semantic.metric(metric).measure).unit
    assert tools.in_percent(unit, value) == said


@pytest.mark.parametrize(
    ("name", "topic", "stratum", "year", "printed"),
    [
        ("cdc_abcs_group_a_strep", "Number of cases and deaths", "Total cases", "2024", 41400),
        ("cdc_abcs_group_b_strep", "Number of cases and deaths", "Late-onset cases", "2021", 820),
        ("cdc_abcs_haemophilus_influenzae", "Number of cases and deaths", "Number of deaths", "2023", 770),
        ("cdc_abcs_meningococcal", "Number of Cases and Deaths", "NNDSS Total cases", "2022", 309),
        ("cdc_abcs_pneumococcal", "Number of Cases and Deaths", "Total cases", "2020", 17680),
    ],
)
def test_a_national_count_cdc_revises_is_warned_of(
    name: str, topic: str, stratum: str, year: str, printed: int
) -> None:
    """The national wording rests on what CDC's report printed, so a changed cell trips a warning and only that."""
    rule = "national_counts_match_cdcs_reports"
    cell = _cell(year, topic, "ALL", stratum, "Counts") | {"value": str(printed)}
    assert statuses(name, [cell])[rule] == "pass"
    assert statuses(name, [cell | {"value": str(printed + 10)}])[rule] == "warn"


def test_every_abcs_source_is_listed() -> None:
    # The summary tables these rules are about; the serotype case counts are another shape, tested in their own file.
    catalogued = {
        ds.id
        for ds in load_registry(ROOT)
        if ds.id.startswith("cdc_abcs_") and ds.entry.shape == "rate_table"
    }
    assert set(ABCS) == catalogued and len(ABCS) == len(set(ABCS))
