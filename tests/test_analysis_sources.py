"""The analysis tools across several sources, from the MCP test reports of 2 Dec 2026 (synthetic data only).

- One source that can't be read (a stale hub release, a publisher that can't be reached) never sinks an answer
  another source gives: the answer says plainly which source is missing (hepvax F3, resp F9).
- A source whose contract lists every place it covers is never read for a place it doesn't cover (the Detroit
  dashboard, read live, was fetched for a West Virginia question and took about 2 minutes).
- "No rows for" names only places no series matched (hepvax F2).
- A trend across years whose contract leaves a case-definition change unconfirmed says so (hepvax F12).
- A year still in progress is never fitted, and its count so far is a row of its own (DEV problem 7).
"""

from __future__ import annotations

import textwrap
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, tools
from health_data_registry.query import Engine, QueryRefused
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch
from tests.test_analysis import (
    CASES_CONTRACT,
    CASES_RULES,
    CASES_SEMANTIC,
    POP_CONTRACT,
    POP_SEMANTIC,
    annual,
    build,
    case_records,
    catalog,
    pop_records,
    rows_by,
)

OTHER = "toy_other"  # a second case source for the same condition, which can't be read
NATIONWIDE = """\
  - {condition: legionellosis, label: Legionellosis, metric: us_annual, measure: cases, time_dimension: year,
     place_coverage: "the publisher's nationwide row"}
"""


def _registry(
    tmp: Path, extra: dict[str, tuple[str, str, list[dict[str, Any]]]], *, with_weekly: bool = True
) -> tuple[Registry, Engine]:
    root = tmp / "reg"
    for d in ("catalog", "contracts", "semantic"):
        (root / d).mkdir(parents=True, exist_ok=True)
    files = {"toy_pop": (POP_CONTRACT, POP_SEMANTIC, pop_records()), **extra}
    if with_weekly:
        files["toy_weekly"] = (
            CASES_CONTRACT.replace("RULES_HERE\n", CASES_RULES),
            CASES_SEMANTIC,
            case_records(),
        )
    for ds, (contract, semantic, _) in files.items():
        (root / "catalog" / f"{ds}.yaml").write_text(catalog(ds))
        (root / "contracts" / f"{ds}.odcs.yaml").write_text(textwrap.dedent(contract))
        (root / "semantic" / f"{ds}.yaml").write_text(textwrap.dedent(semantic))
    reg = load_registry(root)
    lake = tmp / "lake"
    lake.mkdir()
    for ds, (_, _, records) in files.items():
        f = tmp / f"{ds}.ndjson"
        write_ndjson(f, records)
        build_snapshot(
            lake, reg.get(ds), [raw_fetch(f"https://data.cdc.gov/resource/{ds}.json", records)], [f]
        )
    return reg, Engine(registry=reg, lake=lake)


def _other(
    contract: str = CASES_CONTRACT, semantic: str = CASES_SEMANTIC
) -> tuple[str, str, list[dict[str, Any]]]:
    return (
        contract.replace("RULES_HERE\n", CASES_RULES).replace("toy_weekly", OTHER),
        semantic.replace("toy_weekly", OTHER),
        case_records(),
    )


UNREACHABLE = (
    "Toy publisher could not be reached for Toy toy_other, which is read live from the publisher because its "
    "terms don't allow us to keep a copy. Try again in a few minutes."
)


@pytest.fixture
def one_unreadable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Registry, Engine]:
    reg, eng = _registry(tmp_path, {OTHER: _other()})
    real = Engine.manifest

    def manifest(self: Engine, dataset_id: str) -> Any:
        if dataset_id == OTHER:
            raise QueryRefused("publisher_unreachable", UNREACHABLE)
        return real(self, dataset_id)

    monkeypatch.setattr(Engine, "manifest", manifest)
    return reg, eng


def test_one_unreadable_source_never_sinks_a_rate(one_unreadable: tuple[Registry, Engine]) -> None:
    """hepvax F3: get_rate("Hepatitis C", 2022, ["West Virginia"]) failed on an unrelated source."""
    reg, eng = one_unreadable
    out = analysis.get_rate(
        reg, eng, condition="legionellosis", year=2023, locations=["Michigan"], fmt="json"
    )
    assert "refused" not in out
    mi = rows_by(out, "location")["Michigan"]
    assert mi["cases"] == annual("MICHIGAN", 2023) and mi["case_source"] == "toy_weekly"
    unread = [n for n in out["notes"] if n.startswith("Not in this answer")]
    assert len(unread) == 1 and OTHER in unread[0] and "could not be reached" in unread[0]


def test_one_unreadable_source_never_sinks_a_comparison(one_unreadable: tuple[Registry, Engine]) -> None:
    """hepvax F3: compare_rates("Hepatitis C", West Virginia vs Ohio) failed twice on unrelated sources."""
    reg, eng = one_unreadable
    out = analysis.compare_rates(reg, eng, condition="legionellosis", location="Michigan", year=2023,
                                 other_location="Ohio", fmt="json")  # fmt: skip
    assert "refused" not in out and any(r[0].startswith("rate ratio") for r in out["rows"])
    assert any(n.startswith("Not in this answer") and OTHER in n for n in out["notes"])


def test_one_unreadable_source_never_sinks_a_trend(one_unreadable: tuple[Registry, Engine]) -> None:
    """resp F9: a flu trend refused with an unrelated source's hub-release message."""
    reg, eng = one_unreadable
    out = analysis.get_trend(reg, eng, condition="legionellosis", location="Ohio", fmt="json")
    at = out["columns"].index("source_id")
    assert "refused" not in out and {r[at] for r in out["rows"]} == {"toy_weekly"}
    assert any(n.startswith("Not in this answer") and OTHER in n for n in out["notes"])


def test_when_no_source_can_be_read_the_refusal_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg, eng = build(tmp_path)
    real = Engine.manifest

    def manifest(self: Engine, dataset_id: str) -> Any:
        if dataset_id == "toy_weekly":
            raise QueryRefused("publisher_unreachable", UNREACHABLE)
        return real(self, dataset_id)

    monkeypatch.setattr(Engine, "manifest", manifest)
    for out in (
        analysis.get_rate(reg, eng, condition="legionellosis", year=2023, locations=["Ohio"], fmt="json"),
        analysis.get_trend(reg, eng, condition="legionellosis", location="Ohio", fmt="json"),
        analysis.compare_rates(
            reg,
            eng,
            condition="legionellosis",
            location="Ohio",
            year=2023,
            other_location="Michigan",
            fmt="json",
        ),  # fmt: skip
    ):
        assert out["refused"] == "publisher_unreachable" and "could not be reached" in out["message"]


def test_a_source_that_lists_its_places_is_never_read_for_another(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """hepvax F3: the Detroit dashboard (places 'Detroit Case Rate', 'Michigan Case Rate', read live) was fetched
    for a West Virginia question. Its contract lists every place it holds, so it is never read for another."""
    listed = CASES_CONTRACT.replace(
        "customProperties: [{property: role, value: dimension},",
        'enum: [{value: "Detroit Case Rate"}, {value: "Michigan Case Rate"}],\n'
        "         customProperties: [{property: role, value: dimension},",
    )
    assert listed != CASES_CONTRACT
    reg, eng = _registry(tmp_path, {OTHER: _other(listed)})
    read: list[str] = []
    real = Engine.manifest

    def manifest(self: Engine, dataset_id: str) -> Any:
        read.append(dataset_id)
        return real(self, dataset_id)

    monkeypatch.setattr(Engine, "manifest", manifest)
    out = analysis.get_rate(reg, eng, condition="legionellosis", year=2023, locations=["Ohio"], fmt="json")
    assert rows_by(out, "location")["Ohio"]["case_source"] == "toy_weekly"
    assert OTHER not in read
    s = reg.get(OTHER).semantic.series[0]
    assert not tools.can_answer(reg.get(OTHER), s, ["Ohio"])  # from the contract alone, nothing read
    assert tools.can_answer(reg.get(OTHER), s, ["Ohio", "Detroit Case Rate"]) and tools.can_answer(
        reg.get(OTHER), s, []
    )
    assert tools._match_places(eng, reg.get(OTHER), s, ["Ohio"]) == ({}, ["Ohio"])
    assert OTHER not in read
    # Without places asked, the source is read as before (its enum never hides its rows).
    tools._match_places(eng, reg.get(OTHER), s, [])
    assert OTHER in read


def test_no_rows_names_only_the_places_no_series_matched(tmp_path: Path) -> None:
    """hepvax F2: "No rows for: West Virginia, United States" under a West Virginia row. A nationwide-only series
    lacks every state, and a by-state series lacks the nation; only a place no series has is named."""
    reg, eng = _registry(tmp_path, {OTHER: _other(semantic=CASES_SEMANTIC + NATIONWIDE)})
    out = analysis.get_rate(reg, eng, condition="legionellosis", year=2023, locations=["Michigan", "Texas"],
                            fmt="json")  # fmt: skip
    assert "Michigan" in rows_by(out, "location")
    no_rows = [n for n in out["notes"] if n.startswith("No rows for")]
    assert no_rows == ["No rows for: Texas."]


def test_the_nation_asked_of_a_whole_area_series_says_why_it_is_not_used(tmp_path: Path) -> None:
    """hepvax F2: get_trend("Chronic Hepatitis C", "United States") said only "no yearly counts for United
    States", though CDC's nationwide 'Total' row is served. The answer now says which figure exists and why it
    isn't used for the nation (whether 'Total' is the United States is the contract's open question)."""
    nationwide_only = CASES_SEMANTIC.split("series:\n")[0] + "series:\n" + NATIONWIDE
    reg, eng = _registry(tmp_path, {OTHER: _other(semantic=nationwide_only)}, with_weekly=False)
    out = analysis.get_trend(reg, eng, condition="legionellosis", location="United States", fit_on="counts",
                             fmt="json")  # fmt: skip
    assert out["refused"] == "too_few_points"
    assert "published as one figure for the publisher's nationwide row" in out["message"]
    assert "doesn't yet treat as United States" in out["message"]


OPEN_DEFINITION = (
    "customProperties:\n"
    '  - {property: unreliableRule, value: {kind: none, description: "None stated (toy)."}}\n'
    "  - property: openQuestions\n"
    "    value:\n"
    '      - "A case definition question that names no declaration: never quoted as one."\n'
    "      - about: caseDefinitions\n"
    '        question: "Case definitions: the toy case definition changes over 2015-2023 (for example in 2020); '
    'which applies each year is in the technical notes, not the data."\n'
)


def test_a_trend_says_when_the_contract_leaves_a_definition_change_unconfirmed(tmp_path: Path) -> None:
    """hepvax F12: the West Virginia chronic hep C trend said "the contract records no change in case
    definition", while the contract's open questions name the 2020 hepatitis C definition change."""
    reg, eng = build(tmp_path, rules=OPEN_DEFINITION)
    out = analysis.get_trend(
        reg, eng, condition="legionellosis", location="Ohio", fit_on="counts", fmt="json"
    )
    assert "refused" not in out and out["rows"][0][2] == "2015-2023"
    assert not any("assumes the definition stayed the same" in n for n in out["notes"])
    (note,) = [n for n in out["notes"] if "may span a change of case definition" in n]
    assert note == out["notes"][0] and "for example in 2020" in note and "not yet confirmed" in note
    cmp = analysis.compare_rates(reg, eng, condition="legionellosis", location="Ohio", year=2023, other_year=2016,
                                 fmt="json")  # fmt: skip
    assert "refused" not in cmp and "may span a change of case definition" in cmp["notes"][0]


def test_a_year_in_progress_is_never_fitted_and_is_shown_as_its_own_row(
    env_counts: tuple[Registry, Engine],
) -> None:
    """DEV problem 7: get_trend(measles, Michigan, counts, include_provisional=true) fitted 2026 through week 46
    as a whole year (117.7% a year). A year in progress is never fitted; its count so far is a row of its own."""
    reg, eng = env_counts
    for include in (False, True):
        out = analysis.get_trend(reg, eng, condition="legionellosis", location="Michigan", fit_on="counts",
                                 include_provisional=include, fmt="json")  # fmt: skip
        rows = [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
        fitted = [
            r
            for r in rows
            if r["annual_percent_change"] is not None and r["observation_type"] == "year_end_ytd"
        ]
        assert [r["years"] for r in fitted] == ["2015-2019", "2020-2023"]
        assert "2024 still in progress" in fitted[1]["left_out"]
        (partial,) = [r for r in rows if r["years"] == "2024"]
        assert partial["points_used"] == 0 and partial["lower_95"] is None
        assert f"count so far {annual('MICHIGAN', 2024)}" in partial["left_out"]
        assert "never fitted" in partial["left_out"]
        assert any("is never fitted" in n for n in out["notes"])
        assert any("include_provisional no longer adds" in n for n in out["notes"]) is include


@pytest.fixture
def env_counts(tmp_path: Path) -> tuple[Registry, Engine]:
    return build(tmp_path)


def test_open_questions_and_enum_are_read_strictly(tmp_path: Path) -> None:
    from health_data_registry.registry import RegistryError

    for bad, match in (
        (OPEN_DEFINITION.replace("        question:", "        text:"), "openQuestions"),
        (CASES_RULES + "  - {property: openQuestions, value: {about: caseDefinitions}}\n", "openQuestions"),
    ):
        with pytest.raises(RegistryError, match=match):
            build(tmp_path / str(abs(hash(bad))), rules=bad)
    reg, _ = build(tmp_path / "ok", rules=OPEN_DEFINITION)
    c = reg.get("toy_weekly").contract
    assert len(c.open_questions) == 2 and [a for a, _ in c.open_questions_about] == ["caseDefinitions"]
    bad_enum = CASES_CONTRACT.replace(
        "customProperties: [{property: role, value: dimension},",
        "enum: [{name: Ohio}],\n         customProperties: [{property: role, value: dimension},",
    )
    with pytest.raises(RegistryError, match="enum"):
        _registry(tmp_path / "enum", {OTHER: _other(bad_enum)})


def test_the_heptracker_contract_marks_its_case_definition_question() -> None:
    """hepvax F12 on the real contract: the 2020 hepatitis C definition question is declared as about
    caseDefinitions, so a trend across it quotes it."""
    reg = load_registry(Path(__file__).resolve().parents[1])
    about = reg.get("cdc_heptracker").contract.open_questions_about
    assert [a for a, _ in about] == ["caseDefinitions"] and "2020 hepatitis C" in about[0][1]


# ---------------------------------------------------------------------------------- the NNDSS report


def test_a_rate_shows_next_years_restatement_beside_the_year_end_figure(
    env_counts: tuple[Registry, Engine],
) -> None:
    """NNDSS F2: 2022 US P&S syphilis was 13.3 per 100,000 from the year-end running total (44,563), while next
    year's table restates 2022 as 59,010. Both figures are worked out, each named by what it is (ADR 0018)."""
    reg, eng = env_counts
    out = analysis.get_rate(
        reg, eng, condition="legionellosis", year=2023, locations=["Michigan"], fmt="json"
    )
    rows = {r[out["columns"].index("observation_type")]: dict(zip(out["columns"], r, strict=True))
            for r in out["rows"]}  # fmt: skip
    assert set(rows) == {"year_end_ytd", "subsequent_year_restatement"}
    end, restated = rows["year_end_ytd"], rows["subsequent_year_restatement"]
    assert end["cases"] == restated["cases"] == annual("MICHIGAN", 2023)  # the toy's late reports are none
    assert restated["rate_per_100k"] == end["rate_per_100k"] and restated["lower_95"] is not None
    assert restated["period_status"].startswith("unverified_restatement")
    assert any("reporting lag" in n and "never merged" in n for n in out["notes"])
    # 2024 has no next-year table: one figure only, never an empty restatement row.
    later = analysis.get_rate(
        reg, eng, condition="legionellosis", year=2024, locations=["Michigan"], fmt="json"
    )
    assert [r[out["columns"].index("observation_type")] for r in later["rows"]] == ["year_end_ytd"]


def test_comparisons_and_trends_use_each_kind_of_figure_on_its_own(
    env_counts: tuple[Registry, Engine],
) -> None:
    reg, eng = env_counts
    out = analysis.compare_rates(reg, eng, condition="legionellosis", location="Michigan", year=2023,
                                 other_location="Ohio", fmt="json")  # fmt: skip
    ratios = [r[0] for r in out["rows"] if r[0].startswith("rate ratio")]
    assert ratios == [
        "rate ratio (Michigan 2023 (year_end_ytd) / Ohio 2023 (year_end_ytd))",
        "rate ratio (Michigan 2023 (subsequent_year_restatement) / Ohio 2023 (subsequent_year_restatement))",
    ]
    trend = analysis.get_trend(
        reg, eng, condition="legionellosis", location="Ohio", fit_on="counts", fmt="json"
    )
    kinds = [dict(zip(trend["columns"], r, strict=True)) for r in trend["rows"]]
    restated = [
        r for r in kinds if r["observation_type"] == "subsequent_year_restatement" and r["points_used"]
    ]
    assert [r["years"] for r in restated] == ["2015-2019", "2020-2023"]


def test_a_signal_uses_the_years_the_data_holds_and_says_so(env_counts: tuple[Registry, Engine]) -> None:
    """NNDSS F3: the data starts in 2022 and the check needed 5 past years, so it could never answer."""
    reg, eng = env_counts
    out = analysis.check_signal(reg, eng, condition="legionellosis", location="Michigan", year=2017, week=30,
                                fmt="json")  # fmt: skip
    assert "refused" not in out, out
    (note,) = [n for n in out["notes"] if n.startswith("Baseline:")]
    assert "2 past years (2015, 2016)" in note and "6 historical 4-week totals" in note and "CDC's 15" in note
    none = analysis.check_signal(reg, eng, condition="legionellosis", location="Michigan", year=2015, week=30,
                                 fmt="json")  # fmt: skip
    assert none["refused"] == "incomplete_history" and "no year before 2015" in none["message"]


US_WEEKLY = CASES_SEMANTIC.replace(
    "  - {name: weekly, description: Weekly cases, measure: wk, aggregation: sum}\n",
    "  - {name: weekly, description: Weekly cases, measure: wk, aggregation: sum}\n"
    "  - {name: us_weekly, description: US weekly, measure: wk, aggregation: sum, exclude_total_rows: false,\n"
    "     filters: [\"upper(area) = 'US RESIDENTS'\"]}\n",
) + (
    "  - {condition: legionellosis, label: Legionellosis, metric: us_weekly, measure: cases, location_dimension: "
    "state,\n     time_dimension: year, week_dimension: week}\n"
)


def test_a_signal_for_the_nation_reads_the_publishers_national_weekly_rows(tmp_path: Path) -> None:
    """NNDSS F3: check_signal(Legionellosis, United States) said the weeks were not in the data, though the US
    Residents weekly rows exist: every series of the one label is read, so the national series answers."""
    assert US_WEEKLY.count("us_weekly") == 2
    reg, eng = _registry(tmp_path, {OTHER: _other(semantic=US_WEEKLY)}, with_weekly=False)
    out = analysis.check_signal(reg, eng, condition="legionellosis", location="United States", year=2024, week=30,
                                fmt="json")  # fmt: skip
    assert "refused" not in out, out
    row = dict(zip(out["columns"], out["rows"][0], strict=True))
    assert row["location"] == "United States" and row["current_4_week_total"] == 200


def test_an_analysis_can_be_steered_to_one_source(one_unreadable: tuple[Registry, Engine]) -> None:
    """NNDSS F1: source_id="cdc_nndss_weekly" on get_rate gave the same Detroit refusal: get_rate had no
    source_id. Every analysis tool takes one now."""
    reg, eng = one_unreadable
    out = analysis.get_rate(reg, eng, condition="legionellosis", year=2023, locations=["Ohio"],
                            source_id="toy_weekly", fmt="json")  # fmt: skip
    assert not any(n.startswith("Not in this answer") for n in out["notes"])
    only = analysis.get_rate(reg, eng, condition="legionellosis", year=2023, locations=["Ohio"], source_id=OTHER,
                             fmt="json")  # fmt: skip
    assert only["refused"] == "publisher_unreachable"
    for call in (
        lambda: analysis.get_trend(reg, eng, condition="legionellosis", location="Ohio", source_id="toy_weekly",
                                   fmt="json"),
        lambda: analysis.compare_rates(reg, eng, condition="legionellosis", location="Ohio", year=2023,
                                       other_year=2022, source_id="toy_weekly", fmt="json"),
        lambda: analysis.check_signal(reg, eng, condition="legionellosis", location="Ohio", year=2023, week=30,
                                      source_id="toy_weekly", fmt="json"),
        lambda: analysis.age_adjust(reg, eng, condition="legionellosis", location="Ohio", year=2023,
                                    source_id="toy_weekly", fmt="json"),
    ):  # fmt: skip
        assert not any(str(n).startswith("Not in this answer") for n in call().get("notes", []))


@pytest.mark.parametrize(
    ("df", "expected"), [(1, 12.7062), (2, 4.3027), (3, 3.1824), (10, 2.2281), (30, 2.0423)]
)
def test_t_quantiles_match_published_tables(df: int, expected: float) -> None:
    """NNDSS set B item 4: with few years the trend interval uses Student's t on n - 2 degrees of freedom."""
    from health_data_registry import stats

    assert stats.t_quantile(0.975, df) == pytest.approx(expected, abs=1e-4)
    assert stats.t_cdf(0.0, df) == pytest.approx(0.5)


def test_an_overdispersed_trend_uses_t_and_says_so() -> None:
    from health_data_registry import stats

    years, counts = [2021, 2022, 2023, 2024], [100.0, 160.0, 90.0, 200.0]
    fit = stats.poisson_trend(years, counts)
    assert fit.dispersion > 1
    import math

    half = math.log1p(fit.upper / 100) - fit.slope
    assert half == pytest.approx(stats.t_quantile(0.975, 2) * fit.se, rel=1e-9)


def test_a_rate_over_a_range_of_years(env_counts: tuple[Registry, Engine]) -> None:
    """NNDSS set B item 5: get_rate took one year only."""
    reg, eng = env_counts
    out = analysis.get_rate(reg, eng, condition="legionellosis", year=2021, year_end=2023, locations=["Michigan"],
                            fmt="json")  # fmt: skip
    cols = out["columns"]
    own = [r for r in out["rows"] if r[cols.index("observation_type")] == "year_end_ytd"]
    assert [r[cols.index("year")] for r in own] == [2021, 2022, 2023]
    assert [r[cols.index("cases")] for r in own] == [annual("MICHIGAN", y) for y in (2021, 2022, 2023)]
