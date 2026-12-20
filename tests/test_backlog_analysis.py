"""The analysis backlog (#191, #308, #548, #594, #623, #625, #824, #882, #927): declarations the analysis tools read,
on synthetic sources only (hard rule 5). Each toy source is written here; the toy population is test_analysis's."""

from __future__ import annotations

import hashlib
import json
import textwrap
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, tools
from health_data_registry.query import PART_YEAR, Engine
from health_data_registry.registry import Registry, RegistryError, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch
from tests.test_analysis import POP_CONTRACT, POP_SEMANTIC, catalog, pop_records, prop

PROVISIONAL = "All data are provisional and subject to change."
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
    root = tmp / "reg"
    for d in ("catalog", "contracts", "semantic"):
        (root / d).mkdir(parents=True, exist_ok=True)
    files = {
        "toy_yearly": (contract, semantic, records),
        "toy_pop": (POP_CONTRACT, POP_SEMANTIC, pop_records()),
    }
    files.update(extra or {})
    for ds, (c, s, _) in files.items():
        (root / "catalog" / f"{ds}.yaml").write_text(catalog(ds))
        (root / "contracts" / f"{ds}.odcs.yaml").write_text(textwrap.dedent(c))
        (root / "semantic" / f"{ds}.yaml").write_text(textwrap.dedent(s))
    reg = load_registry(root)
    lake = tmp / "lake"
    lake.mkdir()
    for ds, (_, _, recs) in files.items():
        f = tmp / f"{ds}.ndjson"
        write_ndjson(f, recs)
        build_snapshot(lake, reg.get(ds), [raw_fetch(f"https://data.cdc.gov/resource/{ds}.json", recs)], [f])
    return reg, Engine(registry=reg, lake=lake)


def raw_sha(records: list[dict[str, Any]]) -> str:
    return hashlib.sha256(json.dumps(records).encode()).hexdigest()


def table(out: Any) -> list[dict[str, Any]]:
    assert isinstance(out, dict) and "rows" in out, out
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


# ------------------------------------------------------------------ #191, #594, #625: periodStatus


def period_status(sha: str | None = None) -> str:
    tied = f", rawSha256: '{sha}'" if sha else ""
    return f"""\
  - property: periodStatus
    value:
      dataset: {{status: provisional, statement: "{PROVISIONAL}", source: "{SOURCE}"}}
      periods:
        - {{years: [2022], status: provisional, statement: "2022 is preliminary.", source: "{SOURCE}"{tied}}}
        - {{years: [2023], status: part_year, through: 2023-06-30, statement: "2023 runs through June.",
           source: "{SOURCE}"{tied}}}
"""


def test_a_stated_status_is_on_every_row_and_a_part_year_is_never_fitted(tmp_path: Path) -> None:
    recs = yearly_records()
    reg, eng = serve(tmp_path, yearly_contract(period_status(raw_sha(recs))), yearly_semantic(), recs)
    rows = {
        r["year"]: r
        for r in table(
            tools.get_series(reg, eng, condition="shigellosis", locations=["Michigan"], fmt="json")
        )
    }
    assert rows[2019]["period_status"] == f'provisional: the publisher\'s notes say "{PROVISIONAL}"'
    assert rows[2022]["period_status"] == 'provisional: the publisher\'s notes say "2022 is preliminary."'
    assert rows[2023]["period_status"].startswith(f"{PART_YEAR} 2023-06-30, not the whole year")
    trend = analysis.get_trend(reg, eng, condition="shigellosis", location="Michigan", year_start=2015,
                               year_end=2023, fmt="json")  # fmt: skip
    fitted = [r for r in table(trend) if r["points_used"]]
    assert fitted and all(r["years"] == "2015-2022" for r in fitted), fitted
    assert any("2023 still in progress" in r["left_out"] for r in fitted)
    assert any(SOURCE in n for n in trend["notes"])


def test_a_status_tied_to_another_file_is_never_inherited(tmp_path: Path) -> None:
    recs = yearly_records()
    reg, eng = serve(tmp_path, yearly_contract(period_status("0" * 64)), yearly_semantic(), recs)
    out = tools.get_series(reg, eng, condition="shigellosis", locations=["Michigan"], fmt="json")
    rows = {r["year"]: r for r in table(out)}
    # The dataset's own statement names no file, so it holds; the years' statements are for another release.
    assert all(
        r["period_status"].startswith("provisional: the publisher's notes say \"All data")
        for r in rows.values()
    )
    assert any("for another release of the file" in n for n in out["notes"])


@pytest.mark.parametrize(
    ("value", "says"),
    [
        ("{periods: [{years: [2023], status: part_year, statement: x, source: 'https://a.gov'}]}", "through"),
        ("{dataset: {status: part_year, statement: x, source: 'https://a.gov'}}", "status is one of"),
        ("{dataset: {status: final, statement: '', source: 'https://a.gov'}}", "never empty"),
        ("{dataset: {status: final, statement: x, source: 'http://a.gov'}}", "https"),
        (
            "{periods: [{years: [2022], status: final, statement: x, source: 'https://a.gov'},"
            " {years: [2022], status: provisional, statement: y, source: 'https://a.gov'}]}",
            "two statuses",
        ),
    ],
)
def test_a_period_status_the_server_cant_read_is_refused(tmp_path: Path, value: str, says: str) -> None:
    custom = f"  - {{property: periodStatus, value: {value}}}\n"
    with pytest.raises(RegistryError, match=says):
        serve(tmp_path, yearly_contract(custom), yearly_semantic(), yearly_records())


# ------------------------------------------------------------------ #308, #927: check_signal


def test_a_partial_current_period_still_gets_the_complete_history_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#308: Ohio 2024 week 20 has no number, and so has a historical week (2021 week 14): the row on the historical
    totals with every week is shown too, both qualified by the current period's own gap."""
    from tests import test_analysis as ta

    base = ta.weekly_count

    def gaps(area: str, year: int, week: int) -> int | None:
        return (
            None if (area, year, week) in {("OHIO", 2024, 20), ("OHIO", 2021, 14)} else base(area, year, week)
        )

    monkeypatch.setattr(ta, "weekly_count", gaps)
    reg, eng = ta.build(tmp_path)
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
    from tests import test_analysis as ta

    reg, eng = ta.build(tmp_path)
    out = analysis.check_signal(reg, eng, condition="legionellosis", location="Michigan", year=2022, week=20,
                                fmt="json")  # fmt: skip
    said = [n for n in out["notes"] if "case definition changed in 2020" in n]
    assert said and "2017, 2018, 2019 counts were made under the earlier definition" in said[0]
    assert "caseDefinitions" in said[0] and "toy 2020 definition" in said[0]
    late = analysis.check_signal(reg, eng, condition="legionellosis", location="Michigan", year=2024, week=20,
                                 fmt="json")  # fmt: skip
    assert any("case definition changed in 2020" in n for n in late["notes"])


# ------------------------------------------------------------------ #623, #824, #882: series declarations

ADVICE = (
    "Surveillance data for mild illness should not be used to make comparisons between places or over time."
)
ADVISED = f"""\
  - {{condition: shigellosis, label: Shigellosis all cases, metric: cases, measure: cases, location_dimension: state,
     time_dimension: year, not_for_comparison: {{advice: "{ADVICE}", source: "{SOURCE}",
     beside: Shigellosis severe cases}}}}
  - {{condition: shigellosis, label: Shigellosis severe cases, metric: cases, measure: cases,
     location_dimension: state, time_dimension: year, asked_with: [severe]}}
"""


def test_a_publishers_advice_not_to_compare_is_said_on_every_rate_answer(tmp_path: Path) -> None:
    reg, eng = serve(tmp_path, yearly_contract(), yearly_semantic(ADVISED), yearly_records())
    answers = [
        analysis.get_rate(reg, eng, condition="shigellosis", year=2020, locations=["Michigan"], fmt="json"),
        analysis.compare_rates(
            reg,
            eng,
            condition="shigellosis",
            location="Michigan",
            year=2020,
            other_location="Ohio",
            fmt="json",
        ),  # fmt: skip
        analysis.get_trend(
            reg, eng, condition="shigellosis", location="Michigan", year_start=2015, year_end=2022, fmt="json"
        ),  # fmt: skip
    ]
    for out in answers:
        assert table(out), out
        said = [n for n in out["notes"] if ADVICE in n]
        assert (
            said and SOURCE in said[0] and "'Shigellosis severe cases' is the same source's series" in said[0]
        )


def test_an_advice_beside_a_series_the_model_lacks_is_refused(tmp_path: Path) -> None:
    bad = ADVISED.replace("beside: Shigellosis severe cases", "beside: Shigellosis nowhere")
    with pytest.raises(RegistryError, match="not_for_comparison.beside"):
        serve(tmp_path, yearly_contract(), yearly_semantic(bad), yearly_records())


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


def test_figures_that_differ_by_a_breakdown_are_each_worked_out_never_the_first(tmp_path: Path) -> None:
    reg, eng = serve(tmp_path, yearly_contract(), yearly_semantic(TWO_VIEWS), two_view_records())
    # The publisher's own rate: get_rate names each row's breakdown; compare_rates and get_trend give one result each.
    rate = table(analysis.get_rate(reg, eng, condition="shigellosis rate", year=2020, locations=["Michigan"],
                                   fmt="json"))  # fmt: skip
    assert sorted(r["period_status"] for r in rate) == ["grp: All", "grp: Race view"]
    cmp = table(analysis.compare_rates(reg, eng, condition="shigellosis rate", location="Michigan", year=2020,
                                       other_location="Ohio", fmt="json"))  # fmt: skip
    ratios = sorted(r["what"] for r in cmp if r["what"].startswith("ratio"))
    assert len(ratios) == 2 and "(grp: All)" in ratios[0] and "(grp: Race view)" in ratios[1], ratios
    trend = table(analysis.get_trend(reg, eng, condition="shigellosis rate", location="Michigan", year_start=2015,
                                     year_end=2022, fmt="json"))  # fmt: skip
    assert sorted(r["location"] for r in trend) == ["Michigan (grp: All)", "Michigan (grp: Race view)"]
    assert all(r["points_used"] == 8 for r in trend)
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


def test_a_sum_over_values_the_publisher_suppresses_says_at_least(tmp_path: Path) -> None:
    rule = '{kind: none, description: "None stated (toy)."}'
    suppressed = '{kind: publisher_suppressed, threshold: 16, description: "Shown as <16 (toy)."}'
    recs = [*yearly_records(), {"state": "Michigan", "year": 2020, "grp": "All", "cases": None, "rate": None}]
    reg, eng = serve(tmp_path, yearly_contract().replace(rule, suppressed), yearly_semantic(), recs)
    rows = table(
        analysis.get_rate(reg, eng, condition="shigellosis", year=2020, locations=["Michigan"], fmt="json")
    )
    flags = rows[0]["flags"]
    assert "at least 150: 1 value the publisher shows as suppressed (below 16) is not in it" in flags
    assert "unreliableRule, publisher_suppressed" in flags
    out = eng.query_metric("toy_yearly", "cases", group_by=["state", "year"])
    assert "has at least the sum shown" in out["method"]


# ------------------------------------------------------------------ #495: WHO's HIV incidence by sex


def test_whos_hiv_incidence_declares_its_sex_breakdown_from_whos_own_codes() -> None:
    ds = load_registry().get("who_gho_hiv_incidence")
    (b,) = [b for b in ds.semantic.breakdowns if b.by == "sex"]
    (s,) = [s for s in ds.semantic.series if b.applies_to(s)]
    female = b.bind(s, "SEX_FMLE")
    assert female.metric == "hiv_incidence_rate_by_sex" and female.filters["sex"] == "SEX_FMLE"
    assert female.label.endswith(", female")
    # The by-sex metric reads female and male only: both sexes stays WHO's own estimate, never their sum.
    assert ds.semantic.metric(female.metric).filters == ["dim1 IN ('SEX_FMLE', 'SEX_MLE')"]
