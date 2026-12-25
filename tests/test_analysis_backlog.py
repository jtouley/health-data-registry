"""The analysis backlog (#308, #543, #548, #824, #882, #927): what the analysis tools say and keep apart, on a toy
yearly source beside the toy population of tests/analysis_helpers.py and on the real declarations."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, published, tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, RegistryError, load_registry
from tests import analysis_helpers
from tests.analysis_helpers import (
    POP_CONTRACT,
    POP_SEMANTIC,
    build,
    built_toys,
    pop_records,
    prop,
)

SOURCE = "https://data.cdc.gov/d/toy_yearly"


def yearly_contract(custom: str = "") -> str:
    return (
        f"""\
apiVersion: v3.2.0
kind: DataContract
id: toy_yearly
version: 0.1.0
status: draft
customProperties:
  - {{property: unreliableRule, value: {{kind: none, description: "None stated (toy)."}}}}
{custom}schema:
  - name: toy_yearly
    customProperties: [{{property: totalRows, value: none}}]
    properties:
"""
        + prop("state", "VARCHAR", "dimension", required=True)
        + prop("year", "INTEGER", "dimension", required=True)
        + prop("grp", "VARCHAR", "dimension", required=True)
        + prop("cases", "BIGINT", "measure")
        + prop("rate", "DOUBLE", "measure")
    )


def yearly_semantic(series: str = "") -> str:
    return """\
dataset: toy_yearly
version: 0.1.0
dimensions:
  - {name: state, column: state, type: categorical, non_additive: false}
  - {name: year, column: year, type: time, grain: year, non_additive: false}
  - {name: grp, column: grp, type: categorical, non_additive: true, non_additive_reason: two views of one count}
measures:
  - {name: cases, column: cases, kind: count}
  - {name: rate, column: rate, kind: rate, unit: per 100000}
metrics:
  - {name: cases, description: Cases, measure: cases, aggregation: sum, filters: ["grp = 'All'"]}
  - {name: rate, description: Rate, measure: rate, aggregation: none, uncertainty: none,
     uncertainty_reason: none published (toy)}
  - {name: cases_each, description: Cases as published, measure: cases, aggregation: none, uncertainty: none,
     uncertainty_reason: none published (toy)}
series:
""" + (
        series
        or """\
  - {condition: shigellosis, label: Shigellosis, metric: cases, measure: cases, location_dimension: state,
     time_dimension: year}
"""
    )


def yearly_records(years: range = range(2015, 2024)) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for y in years:
        n = 100 + 10 * (y - 2015)
        rows.append({"state": "Michigan", "year": y, "grp": "All", "cases": n, "rate": n / 100.0})
        rows.append({"state": "Ohio", "year": y, "grp": "All", "cases": n + 20, "rate": (n + 20) / 118.0})
    return rows


def serve(
    tmp: Path,
    contract: str,
    semantic: str,
    records: list[dict[str, Any]],
    *,
    extra: dict[str, Any] | None = None,
) -> tuple[Registry, Engine]:
    """The toy yearly source (and any `extra` sources) beside the toy population."""
    files = {
        "toy_yearly": (contract, semantic, records),
        "toy_pop": (POP_CONTRACT, POP_SEMANTIC, pop_records()),
    }
    return built_toys(tmp, files | (extra or {}))


def table(out: Any) -> list[dict[str, Any]]:
    assert isinstance(out, dict) and "rows" in out, out
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


# ------------------------------------------------------------------ #308, #927: check_signal


def test_a_partial_current_period_still_gets_the_complete_history_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#308: Ohio 2024 week 20 has no number, and so has a historical week (2021 week 14): the row on the historical
    totals with every week is shown too, both qualified by the current period's own gap."""

    base = analysis_helpers.weekly_count

    def gaps(area: str, year: int, week: int) -> int | None:
        return (
            None if (area, year, week) in {("OHIO", 2024, 20), ("OHIO", 2021, 14)} else base(area, year, week)
        )

    monkeypatch.setattr(analysis_helpers, "weekly_count", gaps)
    reg, eng = build(tmp_path)
    out = analysis.check_signal(
        reg, eng, condition="legionellosis", location="Ohio", year=2024, week=20, fmt="json"
    )
    rows = table(out)
    assert len(rows) == 2, rows
    assert all("on a current total that adds the reported weeks only" in r["signal"] for r in rows)
    assert rows[1]["periods_used"] == "the 14 historical 4-week totals with a number for every week"
    assert any("neither row is free of gaps" in n for n in out["notes"])


def test_a_baseline_across_a_dated_case_definition_says_so(tmp_path: Path) -> None:
    """#927: the toy contract dates a new legionellosis definition in 2020, so a 2022 signal's baseline 2017-2019 was
    counted under the earlier one; a 2024 signal's baseline (2019-2023) spans it too."""

    reg, eng = build(tmp_path)
    out = analysis.check_signal(reg, eng, condition="legionellosis", location="Michigan", year=2022, week=20,
                                fmt="json")  # fmt: skip
    said = [n for n in out["notes"] if "case definition changed in 2020" in n]
    assert said and "2017, 2018, 2019 counts were made under the earlier definition" in said[0]
    assert "caseDefinitions" in said[0] and "toy 2020 definition" in said[0]
    late = analysis.check_signal(reg, eng, condition="legionellosis", location="Michigan", year=2024, week=20,
                                 fmt="json")  # fmt: skip
    assert any("case definition changed in 2020" in n for n in late["notes"])


# ------------------------------------------------------------------ #824, #882: series declarations

GROUPED = f"""\
  - {{condition: shigellosis, label: Shigellosis rate in the group, metric: rate, measure: rate,
     location_dimension: state, time_dimension: year, filters: {{grp: All}},
     group_changes: [{{year: 2019, change: "the group no longer includes the islands", source: "{SOURCE}"}}]}}
"""


def test_a_dated_group_change_splits_a_trend_and_is_said_across_two_years(tmp_path: Path) -> None:
    """#824: the group's definition changes in 2019 (the publisher's footnote): a trend over 2015-2023 is fitted in
    two parts never joined, and a comparison of 2017 with 2021 says the two years fall on both sides."""
    reg, eng = serve(tmp_path, yearly_contract(), yearly_semantic(GROUPED), yearly_records())
    trend = analysis.get_trend(reg, eng, condition="shigellosis", location="Michigan", year_start=2015,
                               year_end=2023, fmt="json")  # fmt: skip
    periods = sorted(r["period"] for r in table(trend))
    assert periods == ["2015 to 2018", "2019 to 2023"], periods
    assert any("from 2019, the group no longer includes the islands" in n and "split there" in n
               for n in trend["notes"])  # fmt: skip
    out = analysis.compare_rates(reg, eng, condition="shigellosis", location="Michigan", year=2017, other_year=2021,
                                 fmt="json")  # fmt: skip
    assert table(out)
    assert any("fall on both sides of that change" in n for n in out["notes"])
    same = analysis.compare_rates(reg, eng, condition="shigellosis", location="Michigan", year=2020, other_year=2022,
                                  fmt="json")  # fmt: skip
    assert not any("islands" in n for n in same["notes"])


TWIN_CONTRACT = yearly_contract().replace("toy_yearly", "toy_twin")
TWIN_SEMANTIC = (
    yearly_semantic("SERIES\n")
    .replace("toy_yearly", "toy_twin")
    .replace(
        "SERIES\n",
        """\
  - {condition: shigellosis, label: Shigellosis (twin table), metric: cases, measure: cases, location_dimension: state,
     time_dimension: year, same_figure_as: [{dataset: toy_yearly, series: Shigellosis, source: "both print the total"}]}
""",
    )
)


def test_two_tables_that_print_one_figure_are_said_once_and_compared_once(tmp_path: Path) -> None:
    """#882: two sources print the same national total. get_rate and get_trend show each as published and say they
    are one figure; compare_rates compares it once instead of refusing two series."""
    recs = yearly_records()
    reg, eng = serve(tmp_path, yearly_contract(), yearly_semantic(), recs,
                     extra={"toy_twin": (TWIN_CONTRACT, TWIN_SEMANTIC, recs)})  # fmt: skip
    rate = analysis.get_rate(reg, eng, condition="shigellosis", year=2020, locations=["Michigan"], fmt="json")
    assert {r["case_source"] for r in table(rate)} == {"toy_yearly", "toy_twin"}
    assert any("are one figure printed in two tables" in n for n in rate["notes"])
    trend = analysis.get_trend(reg, eng, condition="shigellosis", location="Michigan", year_start=2015,
                               year_end=2022, fmt="json")  # fmt: skip
    fitted = table(trend)
    assert len(fitted) == 2 and fitted[0]["annual_percent_change"] == fitted[1]["annual_percent_change"]
    out = analysis.compare_rates(reg, eng, condition="shigellosis", location="Michigan", year=2020,
                                 other_year=2018, fmt="json")  # fmt: skip
    assert "rows" in out and not out.get("refused"), out
    assert any("the comparison is made once" in n for n in out["notes"])


# ------------------------------------------------------------------ #548: two figures that differ by a breakdown

TWO_VIEWS = """\
  - {condition: shigellosis, label: Shigellosis rate, metric: rate, measure: rate, location_dimension: state,
     time_dimension: year}
  - {condition: shigellosis, label: Shigellosis cases as published, metric: cases_each, measure: cases,
     location_dimension: state, time_dimension: year}
"""


def two_view_records() -> list[dict[str, Any]]:
    """Each place and year printed in two views (the HAICViz shape): the same label, different figures."""
    rows = yearly_records()
    rows += [
        {**r, "grp": "Race view", "cases": int(r["cases"]) * 2, "rate": float(r["rate"]) * 2}
        for r in list(rows)
    ]
    return rows


def test_counts_that_differ_by_a_breakdown_are_each_worked_out_never_the_first(tmp_path: Path) -> None:
    """Counts read as published (the publisher's own rates are published.py's, tested with its tools)."""
    reg, eng = serve(tmp_path, yearly_contract(), yearly_semantic(TWO_VIEWS), two_view_records())
    # Counts read as published: each view's count gets its own rate ratio and its own trend.
    counts = table(analysis.compare_rates(reg, eng, condition="shigellosis cases as published", location="Michigan",
                                          year=2020, other_location="Ohio", fmt="json"))  # fmt: skip
    rr = [r for r in counts if r["what"].startswith("rate ratio")]
    assert len(rr) == 2 and {("grp: All" in r["what"]) for r in rr} == {True, False}
    fits = table(analysis.get_trend(reg, eng, condition="shigellosis cases as published", location="Michigan",
                                    year_start=2015, year_end=2022, fmt="json"))  # fmt: skip
    assert sorted(r["location"] for r in fits if r["points_used"]) == [
        "Michigan (grp: All)",
        "Michigan (grp: Race view)",
    ]


# ------------------------------------------------------------------ #543: a sum over suppressed values is a minimum


def test_a_rule_that_declares_no_marker_for_the_count_is_never_called_a_minimum(tmp_path: Path) -> None:
    """#543: a publisher_suppressed rule may withhold a label, not the count (CDC's Lyme files); without a declared
    marker on the count's own flag column nothing is said to be suppressed."""
    rule = '{kind: none, description: "None stated (toy)."}'
    suppressed = (
        '{kind: publisher_suppressed, threshold: 5, description: "Only the label is withheld (toy)."}'
    )
    recs = [*yearly_records(), {"state": "Michigan", "year": 2020, "grp": "All", "cases": None, "rate": None}]
    reg, eng = serve(tmp_path, yearly_contract().replace(rule, suppressed), yearly_semantic(), recs)
    rows = table(
        analysis.get_rate(reg, eng, condition="shigellosis", year=2020, locations=["Michigan"], fmt="json")
    )
    assert "had no number in the source" in rows[0]["flags"] and "suppress" not in rows[0]["flags"]
    out = eng.query_metric("toy_yearly", "cases", group_by=["state", "year"])
    assert "at least the sum shown" not in out["method"]


@pytest.mark.parametrize(
    ("source", "column", "marker"),
    [
        ("detroit_dhd_covid_deaths_daily", "deaths", "<16"),
        ("cdc_lyme_county", "frequency", None),
        ("cdc_nhsn_ar_hai", "isolates_resistant", None),
    ],
)
def test_only_a_declared_flag_makes_a_count_suppressed(source: str, column: str, marker: str | None) -> None:
    assert load_registry().get(source).contract.suppression_marker(column) == marker


# ------------------------------------------------------------------ #882: said only as far as the copies agree


@pytest.mark.parametrize(
    ("extra_cases", "says"), [(0, "are one figure printed"), (1, "copies read here differ")]
)
def test_one_figure_is_claimed_once_and_only_while_the_copies_agree(
    tmp_path: Path, extra_cases: int, says: str
) -> None:
    recs = yearly_records()
    other = [{**r, "cases": int(r["cases"]) + extra_cases} for r in recs]
    reg, eng = serve(tmp_path, yearly_contract(), yearly_semantic(), recs,
                     extra={"toy_twin": (TWIN_CONTRACT, TWIN_SEMANTIC, other)})  # fmt: skip
    answers = [
        analysis.get_rate(reg, eng, condition="shigellosis", year=2020, locations=["Michigan"], fmt="json"),
        analysis.get_trend(
            reg, eng, condition="shigellosis", location="Michigan", year_start=2015, year_end=2022, fmt="json"
        ),  # fmt: skip
        tools.get_series(reg, eng, condition="shigellosis", locations=["Michigan"], fmt="json"),
    ]
    for out in answers:
        assert isinstance(out, dict)
        said = [n for n in out["notes"] if "one figure" in n]
        assert len(said) == 1 and says in said[0], out["notes"]


# ------------------------------------------------------------------ #548: breakdowns that don't match


CASES_EACH = """\
  - {condition: shigellosis, label: Shigellosis cases as published, metric: cases_each, measure: cases,
     location_dimension: state, time_dimension: year}
"""


def views(michigan: str | None, ohio: str | None, later: str | None = None) -> list[dict[str, Any]]:
    """Each state printed under its own view; Michigan under `later` from 2019, where given."""
    return [
        {**r, "grp": ohio if r["state"] == "Ohio" else (later if later and r["year"] >= 2019 else michigan)}
        for r in yearly_records()
    ]


def compared(tmp_path: Path, records: list[dict[str, Any]], semantic: str = "") -> Any:
    reg, eng = serve(
        tmp_path,
        yearly_contract().replace(
            prop("grp", "VARCHAR", "dimension", required=True), prop("grp", "VARCHAR", "dimension")
        ),
        semantic or yearly_semantic(CASES_EACH),
        records,
    )
    return reg, eng, analysis.compare_rates(reg, eng, condition="shigellosis", location="Michigan", year=2020,
                                            other_location="Ohio", fmt="json")  # fmt: skip


def test_two_sides_under_different_breakdowns_are_named_and_said_to_differ(tmp_path: Path) -> None:
    _, _, out = compared(tmp_path, views("All", "Race view"))
    (ratio,) = [r["what"] for r in table(out) if r["what"].startswith("rate ratio")]
    assert "Michigan (grp: All)" in ratio and "Ohio (grp: Race view)" in ratio
    assert any("not the same breakdown" in n for n in out["notes"])


def test_an_empty_breakdown_value_is_a_value_of_its_own(tmp_path: Path) -> None:
    _, _, out = compared(tmp_path, views("All", None))
    assert any("Ohio (grp: not stated)" in r["what"] for r in table(out))


def test_values_that_name_separate_series_are_never_compared(tmp_path: Path) -> None:
    semantic = yearly_semantic(CASES_EACH).replace(
        "non_additive_reason: two views of one count}",
        "non_additive_reason: two views of one count, separates: true}",
    )
    _, _, out = compared(tmp_path, views("All", "Race view"), semantic)
    assert not [r for r in table(out) if r["what"].startswith("rate ratio")]
    said = [n for n in out["notes"] if "No rate ratio" in n]
    assert said and "held only as grp: All" in said[0] and "only as grp: Race view" in said[0], out["notes"]


def test_a_trend_across_two_labels_says_it_joins_them(tmp_path: Path) -> None:
    reg, eng, _ = compared(tmp_path, views("All", "All", later="Race view"))
    out = analysis.get_trend(reg, eng, condition="shigellosis", location="Michigan", year_start=2015,
                             year_end=2022, fmt="json")  # fmt: skip
    assert isinstance(out, dict)
    assert any("the trend joins figures" in n and "grp: All; grp: Race view" in n for n in out["notes"])


def test_two_figures_nothing_tells_apart_are_never_picked_between(tmp_path: Path) -> None:
    recs = [*yearly_records(), {"state": "Michigan", "year": 2020, "grp": "All", "cases": 999, "rate": 9.9}]
    reg, eng, out = compared(tmp_path, recs)
    assert not [r for r in table(out) if r["what"].startswith("rate ratio")]
    assert any("nothing the publisher prints tells them apart" in n for n in out["notes"])
    trend = analysis.get_trend(reg, eng, condition="shigellosis", location="Michigan", year_start=2015,
                               year_end=2022, fmt="json")  # fmt: skip
    (row,) = table(trend)
    assert row["points_used"] == 7 and "2020" in row["left_out"], row


# ------------------------------------------------------------------ #824: which change, in which years


def test_a_weekly_fit_says_only_the_changes_inside_the_weeks_it_fitted() -> None:
    reg = load_registry()
    ds = reg.get("cdc_tb_race_ethnicity")
    s = next(s for s in ds.semantic.series if s.group_changes)
    fits = published._Fits()
    fits.years = {2023, 2024}
    assert not published._change_notes(ds, s, fits)
    fits.years = {2002, 2003}
    assert any("from 2003" in n for n in published._change_notes(ds, s, fits))


def test_a_definition_and_a_group_change_in_one_year_are_both_said(monkeypatch: pytest.MonkeyPatch) -> None:
    ds = load_registry().get("cdc_tb_race_ethnicity")
    s = next(s for s in ds.semantic.series if s.group_changes)
    monkeypatch.setattr(published, "case_definition_years", lambda *_: [(2003, "toy")])
    fits = published._Fits()
    fits.years, fits.split_at = {2002, 2003}, {2003}
    notes = published._change_notes(ds, s, fits)
    assert any("case definition changed in 2003" in n for n in notes)
    assert any("from 2003" in n and "split there" in n for n in notes), notes


def test_a_twin_whose_counts_differ_is_never_set_aside(tmp_path: Path) -> None:
    """#882: the declaration holds only while the loaded figures agree; a copy that differs is still two series."""
    recs = yearly_records()
    other = [{**r, "cases": int(r["cases"]) + 1} for r in recs]
    reg, eng = serve(tmp_path, yearly_contract(), yearly_semantic(), recs,
                     extra={"toy_twin": (TWIN_CONTRACT, TWIN_SEMANTIC, other)})  # fmt: skip
    out = analysis.compare_rates(reg, eng, condition="shigellosis", location="Michigan", year=2020,
                                 other_year=2018, fmt="json")  # fmt: skip
    assert isinstance(out, dict) and out["refused"] == "ambiguous_condition", out


def test_a_baseline_across_a_change_in_what_a_label_counts_says_so() -> None:
    """#927: the contract's caseStatusByCondition, on the real NNDSS declarations."""
    ds = load_registry().get("cdc_nndss_weekly")
    s = next(s for s in ds.semantic.series if s.condition == "Candida auris, clinical")
    notes = analysis._baseline_definition_notes(ds, s, [], [2023, 2022, 2021], 2026)
    said = [n for n in notes if "caseStatusByCondition" in n]
    assert (
        said and "2021: confirmed and probable cases" in said[0] and "2026: confirmed cases only" in said[0]
    )
    same = analysis._baseline_definition_notes(ds, s, [], [2025, 2024, 2023], 2026)
    assert not any("caseStatusByCondition" in n for n in same)


def test_group_changes_on_a_count_series_are_refused(tmp_path: Path) -> None:
    """The count tools don't read them, so a declaration there would be silently ignored."""
    bad = GROUPED.replace("metric: rate, measure: rate", "metric: cases, measure: cases")
    with pytest.raises(RegistryError, match="don't read group_changes"):
        serve(tmp_path, yearly_contract(), yearly_semantic(bad), yearly_records())


# ------------------------------------------------------------------ #548: the publisher's own rates compared


def compared_rates(tmp_path: Path, records: list[dict[str, Any]]) -> Any:
    contract = yearly_contract().replace(
        prop("grp", "VARCHAR", "dimension", required=True), prop("grp", "VARCHAR", "dimension")
    )
    reg, eng = serve(tmp_path, contract, yearly_semantic(TWO_VIEWS), records)
    return analysis.compare_rates(reg, eng, condition="Shigellosis rate", location="Michigan", year=2020,
                                  other_location="Ohio", fmt="json")  # fmt: skip


def test_published_rates_in_two_views_are_each_compared_on_their_own_rows(tmp_path: Path) -> None:
    """#548: each view's published rate gets its own ratio; before, no row came back at all."""
    out = compared_rates(tmp_path, two_view_records())
    ratios = [r for r in table(out) if r["what"].startswith("ratio")]
    assert [r["condition"] for r in ratios] == [
        "Shigellosis rate [grp: All]",
        "Shigellosis rate [grp: Race view]",
    ]
    assert any("told apart by grp" in n and "none is picked" in n for n in out["notes"])
    assert not any("No published figures" in n for n in out["notes"])


def test_published_rates_under_different_views_are_named_and_said_to_differ(tmp_path: Path) -> None:
    # Michigan's table held both views in an earlier year, so the column tells figures apart.
    earlier = {"state": "Michigan", "year": 2015, "grp": "Race view", "cases": 200, "rate": 2.0}
    out = compared_rates(tmp_path, [*views("All", "Race view"), earlier])
    (ratio,) = [r["what"] for r in table(out) if r["what"].startswith("ratio")]
    assert "Michigan 2020 (grp: All)" in ratio and "Ohio 2020 (grp: Race view)" in ratio
    assert any("not the same breakdown" in n for n in out["notes"])


def test_a_published_view_held_on_one_side_is_shown_with_no_ratio(tmp_path: Path) -> None:
    ohio = [r for r in two_view_records() if not (r["state"] == "Ohio" and r["grp"] == "Race view")]
    out = compared_rates(tmp_path, ohio)
    (ratio,) = [r for r in table(out) if r["what"].startswith("ratio")]
    assert ratio["condition"] == "Shigellosis rate [grp: All]"
    assert [r["what"] for r in table(out) if r["condition"].endswith("[grp: Race view]")] == ["Michigan 2020"]
    assert any("no ratio or difference for grp: Race view: only Michigan 2020" in n for n in out["notes"])


def test_a_column_that_only_follows_the_place_is_never_a_different_breakdown(tmp_path: Path) -> None:
    """A place code differs between two states in every year and tells no two figures apart."""
    out = compared_rates(tmp_path, views("26000", "39000"))
    (ratio,) = [r["what"] for r in table(out) if r["what"].startswith("ratio")]
    assert "grp" not in ratio
    assert not any("not the same breakdown" in n for n in out["notes"])


def test_a_view_only_one_side_holds_shows_every_figure_of_its_latest_period(tmp_path: Path) -> None:
    recs = [r for r in two_view_records() if not (r["state"] == "Ohio" and r["grp"] == "Race view")]
    recs.append({"state": "Michigan", "year": 2020, "grp": "Race view", "cases": 999, "rate": 9.9})
    out = compared_rates(tmp_path, recs)
    shown = [r["estimate"] for r in table(out) if r["condition"].endswith("[grp: Race view]")]
    assert sorted(shown) == [3.0, 9.9], shown
    assert any("nothing the publisher prints tells them apart" in n for n in out["notes"])


def test_published_figures_nothing_tells_apart_are_shown_and_not_compared(tmp_path: Path) -> None:
    recs = [*yearly_records(), {"state": "Michigan", "year": 2020, "grp": "All", "cases": 999, "rate": 9.9}]
    out = compared_rates(tmp_path, recs)
    rows = table(out)
    assert sorted(r["estimate"] for r in rows if r["what"] == "Michigan 2020") == [1.5, 9.9]
    assert not [r for r in rows if r["what"].startswith("ratio")]
    assert any("nothing the publisher prints tells them apart" in n for n in out["notes"])
