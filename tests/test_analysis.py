"""The analysis tools end to end on a synthetic registry and lake (no public data).

Three toy sources: weekly notifiable-disease counts with a running year-to-date total (the NNDSS shape), a
Census-like population by state and year, and age-specific counts with age-specific populations. Expected
numbers are worked out here from the generated records, independently of the tools' SQL.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, stats, tools
from health_data_registry.period_status import PART_YEAR
from health_data_registry.query import Engine, QueryRefused
from health_data_registry.registry import Registry, load_registry
from tests import analysis_helpers
from tests.analysis_helpers import (
    AGE_CASES,
    AGE_POPS,
    CASES_CONTRACT,
    CASES_RULES,
    CASES_SEMANTIC,
    POP,
    annual,
    build,
    case_records,
    pop_records,
    rows_by,
    weekly_count,
)

NONE_RULE = '  - {property: unreliableRule, value: {kind: none, description: "None stated (toy)."}}\n'


@pytest.fixture
def env(tmp_path: Path) -> tuple[Registry, Engine]:
    return build(tmp_path)


def fits(out: dict[str, Any]) -> list[dict[str, Any]]:
    """A trend's fitted rows of the year's own figure (year_end_ytd); a year in progress is a row of its own."""
    rows = [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
    return [r for r in rows if r["observation_type"] == "year_end_ytd" and r["points_used"]]


# ---------------------------------------------------------------------------------- get_rate


def test_rate_matches_hand_computation_and_garwood(env: tuple[Registry, Engine]) -> None:
    reg, eng = env
    out = analysis.get_rate(reg, eng, condition="legionellosis", year=2023, fmt="json")
    rows = rows_by(out, "location")
    mi = rows["Michigan"]
    cases, pop = annual("MICHIGAN", 2023), POP["Michigan"] + 80_000
    assert (mi["cases"], mi["population"]) == (cases, pop)
    lo, hi = stats.poisson_exact_ci(cases)
    assert mi["rate_per_100k"] == pytest.approx(cases / pop * 1e5, rel=1e-3)
    assert mi["lower_95"] == pytest.approx(lo / pop * 1e5, rel=1e-3)
    assert mi["upper_95"] == pytest.approx(hi / pop * 1e5, rel=1e-3)
    # The year's own running total at year end: provisional, never swapped for next year's restatement.
    assert mi["period_status"].startswith("provisional: as published at year end")
    assert mi["flags"] == "provisional: may change"
    assert any("year_end_ytd" in n and "never merged" in n for n in out["notes"])
    # The national rate uses the US RESIDENTS row and the sum of the state populations.
    us = rows["United States"]
    assert us["cases"] == annual("US RESIDENTS", 2023)
    assert us["population"] == sum(POP.values()) + len(POP) * 80_000
    assert any("Garwood" in n for n in out["notes"]) and any(
        "not age-standardised" in n for n in out["notes"]
    )
    assert any("toy_weekly: unreliable rates are flagged by the source's own rule" in n for n in out["notes"])
    assert any(n.startswith("Provenance for toy_pop: ") and "raw file sha256 " in n for n in out["notes"])


def test_rate_flags_unreliable_partial_and_suppressed_never_zero(env: tuple[Registry, Engine]) -> None:
    reg, eng = env
    rows = rows_by(analysis.get_rate(reg, eng, condition="legionellosis", year=2023, fmt="json"), "location")
    assert "unreliable by the source's own rule" in rows["Wyoming"]["flags"]
    assert rows["Wyoming"]["rate_per_100k"] is not None
    ny = rows["New York"]
    # A count that covers part of the place: worked out, labelled, citing the contract (ADR 0018; was no rate).
    assert ny["rate_per_100k"] is not None and "excludes New York City" in ny["flags"]
    assert "catchment area only" in ny["flags"] and "partialPlaces" in ny["flags"]
    assert "unreliable" not in rows["Michigan"]["flags"]


def test_rate_for_a_suppressed_count_is_empty_not_zero(tmp_path: Path) -> None:
    # A whole year suppressed for one place: the annual total is NULL, so no rate.
    reg, eng = build(tmp_path)
    out = analysis.get_rate(
        reg, eng, condition="legionellosis", year=2024, locations=["Michigan"], fmt="json"
    )
    mi = rows_by(out, "location")["Michigan"]
    assert mi["rate_per_100k"] is None and "no Census population estimate for 2024" in mi["flags"]
    assert "provisional" in mi["flags"]


def test_rate_without_a_rule_says_so_and_never_hard_codes_one(tmp_path: Path) -> None:
    reg, eng = build(tmp_path, rules="customProperties:\n" + NONE_RULE)
    out = analysis.get_rate(reg, eng, condition="legionellosis", year=2023, fmt="json")
    assert "unreliable" not in rows_by(out, "location")["Wyoming"]["flags"]
    assert any("no rate worked out here is flagged as unreliable" in n for n in out["notes"])


def test_relative_width_rule_and_bad_rule(tmp_path: Path) -> None:
    rule = CASES_RULES.replace(
        "{kind: min_count, threshold: 20,", "{kind: max_relative_ci_width, threshold: 1.6,"
    )
    reg, eng = build(tmp_path / "a", rules=rule)
    rows = rows_by(analysis.get_rate(reg, eng, condition="legionellosis", year=2023, fmt="json"), "location")
    wy = rows["Wyoming"]  # 13 cases: (upper - lower) / rate = 1.10, under 1.6
    assert (wy["upper_95"] - wy["lower_95"]) / wy["rate_per_100k"] < 1.6 and "unreliable" not in wy["flags"]
    reg2, eng2 = build(tmp_path / "b", rules=rule.replace("threshold: 1.6", "threshold: 1.0"))
    rows2 = rows_by(
        analysis.get_rate(reg2, eng2, condition="legionellosis", year=2023, fmt="json"), "location"
    )
    assert "unreliable" in rows2["Wyoming"]["flags"] and "unreliable" not in rows2["Michigan"]["flags"]
    from health_data_registry.registry import RegistryError

    for bad in (
        CASES_RULES.replace("kind: min_count", "kind: guess"),
        CASES_RULES.replace("threshold: 20,", "threshold: -1,"),
        CASES_RULES.replace("kind: min_count, threshold: 20,", "kind: none, threshold: 20,"),
        'customProperties:\n  - {property: unreliableRule, value: "fewer than 20 cases"}\n',
        "",
    ):
        with pytest.raises(RegistryError, match="unreliableRule"):
            build(tmp_path / str(abs(hash(bad))), rules=bad)


def test_rate_refusals_are_plain(tmp_path: Path, env: tuple[Registry, Engine]) -> None:
    reg, eng = env
    assert "as counts of cases, deaths or hospitalized patients" in str(
        analysis.get_rate(reg, eng, condition="mumps", year=2023)
    )
    reg2, eng2 = build(tmp_path / "nopop", with_pop=False, with_age=False)
    assert "aren't loaded yet" in str(analysis.get_rate(reg2, eng2, condition="legionellosis", year=2023))
    # tools.get_rate is the same tool
    assert tools.get_rate(reg, eng, condition="legionellosis", year=2023) == analysis.get_rate(
        reg, eng, condition="legionellosis", year=2023
    )
    nothing = analysis.get_rate(
        reg, eng, condition="legionellosis", year=2023, locations=["Texas"], fmt="json"
    )
    assert nothing["rows"] == [] and any("No rows for: Texas" in n for n in nothing["notes"])


# ---------------------------------------------------------------------------------- compare_rates


def test_compare_two_places_two_ways(env: tuple[Registry, Engine]) -> None:
    reg, eng = env
    out = analysis.compare_rates(
        reg, eng, condition="legionellosis", location="Ohio", year=2023, other_location="Michigan", fmt="json"
    )
    by = {r[0].split(" (")[0]: r for r in out["rows"]}
    a, pa = annual("OHIO", 2023), POP["Ohio"] + 80_000
    b, pb = annual("MICHIGAN", 2023), POP["Michigan"] + 80_000
    rr, rd = stats.rate_ratio(a, pa, b, pb), stats.rate_difference(a, pa, b, pb)
    assert by["rate ratio"][1:4] == [pytest.approx(rr.value, rel=1e-3), pytest.approx(rr.lower, rel=1e-3),
                                     pytest.approx(rr.upper, rel=1e-3)]  # fmt: skip
    assert by["rate difference per 100,000"][1] == pytest.approx((a / pa - b / pb) * 1e5, rel=1e-3)
    assert by["rate difference per 100,000"][2] == pytest.approx(rd.lower, rel=1e-3)
    assert any("log method" in n for n in out["notes"])


def test_compare_two_years_notes_definition_change(env: tuple[Registry, Engine]) -> None:
    reg, eng = env
    out = analysis.compare_rates(
        reg, eng, condition="legionellosis", location="Michigan", year=2021, other_year=2018, fmt="json"
    )
    assert out["notes"][0].startswith("The case definition changed in 2020")
    same_side = analysis.compare_rates(
        reg, eng, condition="legionellosis", location="Michigan", year=2022, other_year=2021, fmt="json"
    )
    assert not any("definition changed" in n for n in same_side["notes"])


def test_compare_refusals(env: tuple[Registry, Engine]) -> None:
    reg, eng = env
    same = analysis.compare_rates(reg, eng, condition="legionellosis", location="Michigan", year=2023,
                                  other_location="MI")  # fmt: skip
    assert "Say what to compare with" in str(same)
    ny = analysis.compare_rates(reg, eng, condition="legionellosis", location="New York", year=2023,
                                other_location="Ohio")  # fmt: skip
    assert "catchment area only" in str(ny) and "New York City" in str(ny)  # compared, with the note
    later = analysis.compare_rates(
        reg, eng, condition="legionellosis", location="Ohio", year=2023, other_year=2024
    )
    assert "Ohio in 2024" in str(later) and "no Census population estimate for 2024" in str(later)
    assert "as counts of cases, deaths or hospitalized patients" in str(analysis.compare_rates(reg, eng, condition="mumps", location="Ohio", year=2023,
                                                          other_year=2022))  # fmt: skip


def _compare(reg: Registry, eng: Engine, loc: str, year: int, other: str) -> dict[str, list[Any]]:
    out = analysis.compare_rates(reg, eng, condition="legionellosis", location=loc, year=year, other_location=other,
                                 fmt="json")  # fmt: skip
    return {r[0].split(" (")[0]: r for r in out["rows"]}


def test_compare_sparse_counts_use_exact_ratio_and_no_difference_interval(
    env: tuple[Registry, Engine],
) -> None:
    reg, eng = env
    pv, po = POP["Vermont"] + 80_000, POP["Ohio"] + 80_000
    two = _compare(reg, eng, "Vermont", 2023, "Ohio")  # 2 cases against Ohio's hundreds
    exact = stats.rate_ratio_exact(2, pv, annual("OHIO", 2023), po)
    assert two["rate ratio"][1:4] == [pytest.approx(exact.value, rel=1e-3), pytest.approx(exact.lower, rel=1e-3),
                                      pytest.approx(exact.upper, rel=1e-3)]  # fmt: skip
    assert "exact conditional" in two["rate ratio"][7]
    assert two["rate difference per 100,000"][2:4] == [None, None]
    assert "not trustworthy" in two["rate difference per 100,000"][7]
    zero = _compare(reg, eng, "Vermont", 2022, "Ohio")  # no cases: ratio 0 with a finite exact upper limit
    assert zero["rate ratio"][1] == 0 and zero["rate ratio"][2] == 0 and zero["rate ratio"][3] > 0
    reverse = _compare(reg, eng, "Ohio", 2022, "Vermont")  # no cases in the comparison group: no ratio
    assert reverse["rate ratio"][1] is None and "no upper limit" in reverse["rate ratio"][7]
    big = _compare(reg, eng, "Ohio", 2023, "Michigan")
    assert big["rate ratio"][7] == "" and big["rate difference per 100,000"][2] is not None


# ---------------------------------------------------------------------------------- get_trend


def test_trend_splits_at_definition_change_and_leaves_out_provisional(env: tuple[Registry, Engine]) -> None:
    reg, eng = env
    out = analysis.get_trend(reg, eng, condition="legionellosis", location="Michigan", fmt="json")
    rows = {r["case_definition_from"]: r for r in fits(out)}
    assert set(rows) == {"", 2020}
    before, after = rows[""], rows[2020]
    assert before["years"] == "2015-2019" and before["points_used"] == 5
    assert after["years"] == "2020-2023" and "2024 still in progress" in after["left_out"]
    years = list(range(2020, 2024))
    fit = stats.poisson_trend(
        years,
        [annual("MICHIGAN", y) for y in years],
        [POP["Michigan"] + 10_000 * (y - 2015) for y in years],
    )
    assert after["annual_percent_change"] == pytest.approx(fit.apc, rel=1e-3)
    assert after["lower_95"] == pytest.approx(fit.lower, rel=1e-3)
    assert after["fit_on"].startswith("rates")
    assert any("split there" in n for n in out["notes"])


def test_trend_never_falls_back_from_rates_to_counts(env: tuple[Registry, Engine]) -> None:
    reg, eng = env
    # New York's counts cover part of the state: the trend in rates is fitted on rates, never on counts in its
    # place, and says the population overstates the denominator (partialPlaces, ADR 0018).
    on_rates = analysis.get_trend(reg, eng, condition="legionellosis", location="New York", fmt="json")
    assert fits(on_rates) and all(r["fit_on"].startswith("rates") for r in fits(on_rates))
    assert any("catchment area only" in n and "partialPlaces" in n for n in on_rates["notes"])
    out = analysis.get_trend(reg, eng, condition="legionellosis", location="Michigan", year_start=2020,
                             include_provisional=True, fit_on="counts", fmt="json")  # fmt: skip
    (row,) = fits(out)
    assert row["years"] == "2020-2023" and row["fit_on"].startswith("counts")  # 2024 is still in progress
    years = list(range(2020, 2024))
    fit = stats.poisson_trend(years, [annual("MICHIGAN", y) for y in years])
    assert row["annual_percent_change"] == pytest.approx(fit.apc, rel=1e-3)
    assert any("population growth or decline is not taken into account" in n for n in out["notes"])
    assert "rates" in str(analysis.get_trend(reg, eng, condition="legionellosis", location="Ohio",
                                             fit_on="odds"))  # type: ignore[arg-type]  # fmt: skip
    ny = analysis.get_trend(
        reg, eng, condition="legionellosis", location="New York", fit_on="counts", fmt="json"
    )
    assert ny["rows"] and any("cover only part" in n for n in ny["notes"])


def test_trend_without_definition_changes_says_it_assumes_none(tmp_path: Path) -> None:
    reg, eng = build(tmp_path, rules="customProperties:\n" + NONE_RULE)
    out = analysis.get_trend(reg, eng, condition="legionellosis", location="Ohio", fmt="json")
    fitted = fits(out)  # 2024, still in progress, is a row of its own
    assert len(fitted) == 1 and fitted[0]["years"] == "2015-2023"
    assert any("assumes the case definition stayed the same" in n for n in out["notes"])


def test_trend_refuses_too_few_points(env: tuple[Registry, Engine]) -> None:
    reg, eng = env
    text = analysis.get_trend(reg, eng, condition="legionellosis", location="Michigan", year_start=2022)
    assert "at least 3 usable years" in str(text) and "A year still in progress is never fitted" in str(text)
    ny = analysis.get_trend(reg, eng, condition="legionellosis", location="New York")
    assert "catchment area only" in str(ny) and "partialPlaces" in str(ny)  # fitted, with the note
    assert "as counts of cases, deaths or hospitalized patients" in str(
        analysis.get_trend(reg, eng, condition="mumps", location="Ohio")
    )


# ---------------------------------------------------------------------------------- age_adjust


def test_age_adjust_two_ways(env: tuple[Registry, Engine]) -> None:
    reg, eng = env
    out = analysis.age_adjust(reg, eng, condition="salmonellosis", location="Michigan", year=2023, fmt="json")
    row = dict(zip(out["columns"], out["rows"][0], strict=True))
    std = [w for *_, w in stats.US2000_STD_11]
    by_hand = sum(d / n * w / 1e6 for d, n, w in zip(AGE_CASES, AGE_POPS, std, strict=True)) * 1e5
    assert row["age_adjusted_rate_per_100k"] == pytest.approx(by_hand, rel=1e-3)
    est = stats.direct_standardize(AGE_CASES, AGE_POPS, std)
    assert (row["lower_95"], row["upper_95"]) == (
        pytest.approx(est.lower, rel=1e-3),
        pytest.approx(est.upper, rel=1e-3),
    )
    assert row["crude_rate_per_100k"] == pytest.approx(sum(AGE_CASES) / sum(AGE_POPS) * 1e5, rel=1e-3)
    assert "11 age groups" in row["standard"]
    assert any("Never compare this with GBD" in n for n in out["notes"])


def test_age_adjust_says_a_part_year_is_part_of_a_year(
    env: tuple[Registry, Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Counts for only part of a year (a contract's periodThrough) set against the whole year's population: the rate
    is still worked out, and the answer says it is not comparable with a whole year's (ADR 0018)."""
    reg, eng = env
    real = analysis.read_series

    def part_year(engine: Engine, ds: Any, s: Any, *args: Any, **kwargs: Any) -> Any:
        rows, missing = real(engine, ds, s, *args, **kwargs)
        if s.measure == "population":
            return rows, missing
        through = f"{PART_YEAR} 2023-09-23, not the whole year"
        return [dataclasses.replace(o, status=through) for o in rows], missing

    monkeypatch.setattr(analysis, "read_series", part_year)
    out = analysis.age_adjust(reg, eng, condition="salmonellosis", location="Michigan", year=2023, fmt="json")
    assert isinstance(out, dict) and out.get("rows"), out
    assert any("covers only part of the year" in n and "2023-09-23" in n for n in out["notes"]), out["notes"]


def test_age_adjust_refuses_plainly(tmp_path: Path, env: tuple[Registry, Engine]) -> None:
    reg, eng = env
    suppressed = str(analysis.age_adjust(reg, eng, condition="salmonellosis", location="Michigan", year=2022))
    assert "suppressed or missing" in suppressed
    assert "get_rate(condition='salmonellosis', year=2022, locations=['Michigan'])" in suppressed  # #1302
    assert "don't match the 2000 US standard population's" in str(
        analysis.age_adjust(reg, eng, condition="salmonellosis", location="Ohio", year=2023)
    )
    assert "No age-specific case counts" in str(
        analysis.age_adjust(reg, eng, condition="salmonellosis", location="Michigan", year=2019)
    )
    no_age = analysis.age_adjust(reg, eng, condition="legionellosis", location="Michigan", year=2023)
    assert "case counts by age group" in str(no_age) and "get_rate" in str(no_age)
    reg2, eng2 = build(tmp_path / "noage", with_age=False)
    assert "by age group" in str(analysis.age_adjust(reg2, eng2, condition="salmonellosis", location="Ohio",
                                                    year=2023))  # fmt: skip


@pytest.mark.parametrize(
    "label,expected",
    [("<1", (0, 0)), ("Under 1 year", (0, 0)), ("00 years", (0, 0)), ("01-04 years", (1, 4)),
     ("1–4 years", (1, 4)), ("85+", (85, None)), ("85 years and over", (85, None)), ("85+ years", (85, None)),
     ("65 and older", (65, None)), ("unknown", None), ("1, 4", None)],
)  # fmt: skip
def test_parse_age_group(label: str, expected: tuple[int, int | None] | None) -> None:
    assert analysis.parse_age_group(label) == expected


# ---------------------------------------------------------------------------------- check_signal


def test_signal_flags_the_outbreak_by_hand(env: tuple[Registry, Engine]) -> None:
    reg, eng = env
    out = analysis.check_signal(reg, eng, condition="legionellosis", location="Michigan", year=2024, week=20,
                                fmt="json")  # fmt: skip
    row = dict(zip(out["columns"], out["rows"][0], strict=True))
    current = sum(weekly_count("MICHIGAN", 2024, w) or 0 for w in range(17, 21))
    hist = [
        float(sum(weekly_count("MICHIGAN", y, w) or 0 for w in range(first, first + 4)))
        for y in range(2019, 2024)
        for first in (13, 17, 21)
    ]
    sig = stats.historical_limits(current, hist)
    assert row["current_4_week_total"] == current and row["weeks"] == "17-20"
    assert row["ratio"] == pytest.approx(sig.ratio, rel=1e-3)
    assert row["signal"] == "above historical limits"
    assert any("Stroup" in n for n in out["notes"]) and any("not an outbreak" in n for n in out["notes"])
    calm = analysis.check_signal(reg, eng, condition="legionellosis", location="Michigan", year=2023, week=20,
                                 fmt="json")  # fmt: skip
    assert calm["rows"][0][calm["columns"].index("signal")] == "within limits"


def test_signal_refusals(env: tuple[Registry, Engine]) -> None:
    reg, eng = env
    gap = analysis.check_signal(reg, eng, condition="legionellosis", location="Ohio", year=2024, week=30)
    assert "never counted as 0" in str(gap) and "2022 weeks" in str(gap)
    short = analysis.check_signal(
        reg, eng, condition="legionellosis", location="Michigan", year=2015, week=20
    )
    assert "no year before 2015 is in the data" in str(short)
    assert "turn of the year" in str(analysis.check_signal(reg, eng, condition="legionellosis",
                                                           location="Michigan", year=2024, week=3))  # fmt: skip
    assert "turn of the year" in str(analysis.check_signal(reg, eng, condition="legionellosis",
                                                           location="Michigan", year=2024, week=50))  # fmt: skip
    assert "weekly counts" in str(analysis.check_signal(reg, eng, condition="mumps", location="Ohio", year=2024,
                                                        week=20))  # fmt: skip


def test_weekly_series_never_reach_get_series(env: tuple[Registry, Engine]) -> None:
    reg, eng = env
    out = tools.get_series(reg, eng, condition="legionellosis", locations=["Michigan"], year_start=2023,
                           year_end=2023, fmt="json")  # fmt: skip
    # One annual value per observation type, not weekly sums: the year's own total and next year's restatement.
    cols = out["columns"]
    by_type = {r[cols.index("observation_type")]: r[cols.index("value")] for r in out["rows"]}
    assert by_type == {
        "year_end_ytd": annual("MICHIGAN", 2023),
        "subsequent_year_restatement": annual("MICHIGAN", 2023),
    }
    assert len(tools.series_for(reg, "legionellosis", kind="weekly")) == 1


def test_no_snapshot_is_a_plain_refusal(tmp_path: Path) -> None:
    reg, _ = build(tmp_path)
    empty = Engine(registry=reg, lake=tmp_path / "empty")
    for text in (
        analysis.get_rate(reg, empty, condition="legionellosis", year=2023),
        analysis.get_trend(reg, empty, condition="legionellosis", location="Ohio"),
        analysis.compare_rates(
            reg, empty, condition="legionellosis", location="Ohio", year=2023, other_year=2022
        ),
        analysis.check_signal(reg, empty, condition="legionellosis", location="Ohio", year=2023, week=20),
        analysis.age_adjust(reg, empty, condition="salmonellosis", location="Michigan", year=2023),
    ):
        assert "has reading data turned off" in str(text)


def test_cli_and_mcp_give_identical_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import asyncio

    from health_data_registry import cli
    from health_data_registry.server import build_server

    reg, eng = build(tmp_path)
    monkeypatch.setenv("HDR_REGISTRY", str(reg.root))
    monkeypatch.setenv("HDR_LAKE", str(eng.lake))
    calls = [
        (["get-rate", "legionellosis", "--year", "2023", "--location", "Ohio"],
         "get_rate", {"condition": "legionellosis", "year": 2023, "locations": ["Ohio"]}),
        (["check-signal", "legionellosis", "--location", "Michigan", "--year", "2024", "--week", "20"],
         "check_signal", {"condition": "legionellosis", "location": "Michigan", "year": 2024, "week": 20}),
        (["age-adjust", "legionellosis", "--location", "Michigan", "--year", "2023"],
         "age_adjust", {"condition": "legionellosis", "location": "Michigan", "year": 2023}),
    ]  # fmt: skip
    server = build_server(reg, eng)
    for argv, tool, args in calls:
        assert cli.main(argv) == 0
        printed = capsys.readouterr().out
        mcp = asyncio.run(server.call_tool(tool, args)).content[0].text  # type: ignore[union-attr]
        assert printed == mcp
    assert cli.main(["get-trend", "legionellosis", "--location", "Ohio", "--json"]) == 0
    assert '"annual_percent_change"' in capsys.readouterr().out


def test_exactly_five_cases_uses_the_large_sample_methods(env: tuple[Registry, Engine]) -> None:
    reg, eng = env
    five = _compare(reg, eng, "Maine", 2023, "Ohio")
    assert five["rate ratio"][7] == "" and five["rate difference per 100,000"][2] is not None


def test_definition_change_note_at_the_boundary_years(env: tuple[Registry, Engine]) -> None:
    reg, eng = env

    def notes(y1: int, y2: int) -> list[str]:
        out = analysis.compare_rates(reg, eng, condition="legionellosis", location="Ohio", year=y1, other_year=y2,
                                     fmt="json")  # fmt: skip
        return [n for n in out["notes"] if "definition changed" in n]

    assert notes(2020, 2019) and notes(2019, 2020)  # the 2020 change lies between them
    assert not notes(2020, 2022) and not notes(2022, 2020)  # both years under the 2020 definition


REFUSALS = [
    (lambda r, e: analysis.get_rate(r, e, condition="mumps", year=2023, fmt="json"), "unknown_condition"),
    (lambda r, e: analysis.compare_rates(r, e, condition="legionellosis", location="Ohio", year=2023,
                                         fmt="json"), "nothing_to_compare"),
    (lambda r, e: analysis.compare_rates(r, e, condition="mumps", location="Ohio", year=2023, other_year=2022,
                                         fmt="json"), "unknown_condition"),
    (lambda r, e: analysis.compare_rates(r, e, condition="mumps", location="Ohio", year=2023,
                                         other_location="Michigan", fmt="json"), "unknown_condition"),
    (lambda r, e: analysis.get_trend(r, e, condition="mumps", location="Ohio", fmt="json"), "unknown_condition"),
    (lambda r, e: analysis.get_trend(r, e, condition="legionellosis", location="Michigan", year_start=2022,
                                     fmt="json"), "too_few_points"),
    # New York's counts cover part of the state: its trend on rates is fitted with a note now (ADR 0018), so this
    # case asks a comparison with nothing to compare instead.
    (lambda r, e: analysis.compare_rates(r, e, condition="legionellosis", location="New York", year=2023,
                                         fmt="json"), "nothing_to_compare"),
    (lambda r, e: analysis.get_trend(r, e, condition="legionellosis", location="Ohio", fit_on="x",
                                     fmt="json"), "bad_fit_on"),
    (lambda r, e: analysis.age_adjust(r, e, condition="legionellosis", location="Ohio", year=2023, fmt="json"),
     "no_age_groups"),
    (lambda r, e: analysis.age_adjust(r, e, condition="salmonellosis", location="Michigan", year=2022,
                                      fmt="json"), "suppressed_age_group"),
    (lambda r, e: analysis.age_adjust(r, e, condition="salmonellosis", location="Michigan", year=2019,
                                      fmt="json"), "no_rows"),
    (lambda r, e: analysis.check_signal(r, e, condition="mumps", location="Ohio", year=2024, week=20,
                                        fmt="json"), "no_weekly_series"),
    (lambda r, e: analysis.check_signal(r, e, condition="legionellosis", location="Ohio", year=2024, week=7,
                                        fmt="json"), "week_out_of_range"),
    (lambda r, e: analysis.check_signal(r, e, condition="legionellosis", location="Ohio", year=2024, week=49,
                                        fmt="json"), "week_out_of_range"),
]  # fmt: skip


def test_age_groups_off_the_standard_get_the_counts_and_the_crude_rate(env: tuple[Registry, Engine]) -> None:
    """Age groups that don't match the 2000 US standard's are no longer refused (ADR 0018): the answer says why
    there is no age-adjusted rate and shows each group's count as published beside the crude all-ages rate."""
    reg, eng = env
    out = analysis.age_adjust(reg, eng, condition="salmonellosis", location="Ohio", year=2023, fmt="json")
    assert isinstance(out, dict) and "refused" not in out, out
    assert any("don't match the 2000 US standard population's" in n for n in out["notes"])
    rows = [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
    assert {r["age_group"] for r in rows} >= {"0-17 years", "18-64 years", "65 years and over"}
    assert all(r["rate_per_100k"] is None for r in rows if r["age_group"] != "all ages")


@pytest.mark.parametrize("n", range(len(REFUSALS)))
def test_refusals_in_json_carry_their_code(env: tuple[Registry, Engine], n: int) -> None:
    reg, eng = env
    call, code = REFUSALS[n]
    out = call(reg, eng)
    assert isinstance(out, dict) and out["refused"] == code and out["message"]


def test_refusal_without_population_in_json(tmp_path: Path) -> None:
    reg, eng = build(tmp_path, with_pop=False, with_age=False)
    out = analysis.get_rate(reg, eng, condition="legionellosis", year=2023, fmt="json")
    assert out["refused"] == "no_denominator"
    out2 = analysis.compare_rates(reg, eng, condition="legionellosis", location="Ohio", year=2023, other_year=2022,
                                  fmt="json")  # fmt: skip
    assert out2["refused"] == "no_denominator"


def test_rate_for_the_nation_reads_a_population_without_places(env: tuple[Registry, Engine]) -> None:
    """Regression: the national population series has no place breakdown, and must not be place-matched."""
    reg, eng = env
    out = analysis.get_rate(
        reg, eng, condition="legionellosis", year=2023, locations=["United States"], fmt="json"
    )
    rows = rows_by(out, "location")
    us = rows["United States"]
    assert us["cases"] == annual("US RESIDENTS", 2023)
    assert us["population"] == sum(POP.values()) + len(POP) * 80_000
    pop = next(
        s for d in reg for s in d.semantic.series if s.measure == "population" and not s.location_dimension
    )
    got, unmatched = analysis.read_series(eng, reg.get("toy_pop"), pop, ["Michigan"], 2023, 2023)
    assert (got, unmatched) == ([], ["Michigan"])  # a combined figure is never one place's


def test_a_running_total_that_stops_early_is_never_a_year_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Michigan 2022's running total has no number after week 40: not the year's total, so never counted."""
    original = case_records()

    def stopped() -> list[dict[str, Any]]:
        return [
            {**r, "ytd": None} if (r["area"], r["year"]) == ("MICHIGAN", 2022) and r["week"] > 40 else r
            for r in original
        ]

    monkeypatch.setattr(analysis_helpers, "case_records", stopped)
    reg, eng = build(tmp_path)
    out = analysis.get_rate(
        reg, eng, condition="legionellosis", year=2022, locations=["Michigan"], fmt="json"
    )
    mi = rows_by(out, "location")["Michigan"]
    assert mi["rate_per_100k"] is None and mi["lower_95"] is None
    assert mi["period_status"].startswith("incomplete: running total last published at week 40 of 52")
    assert mi["flags"].endswith("; no rate")
    trend = analysis.get_trend(
        reg, eng, condition="legionellosis", location="Michigan", fit_on="counts", fmt="json"
    )
    after = {r["case_definition_from"]: r for r in fits(trend)}[2020]
    assert after["years"] == "2020-2023" and after["points_used"] == 3
    assert "2022 not the year's total (incomplete" in after["left_out"]


def test_compare_refuses_a_condition_that_matches_two_series(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both sides must come from one series: never one kind of count against another."""
    extra = (
        "  - {condition: legionellosis_travel, label: 'Legionellosis, travel-associated', metric: annual, "
        "measure: cases,\n     location_dimension: state, time_dimension: year}\n"
    )
    monkeypatch.setattr(analysis_helpers, "CASES_SEMANTIC", CASES_SEMANTIC + extra)
    reg, eng = build(tmp_path)
    out = analysis.compare_rates(reg, eng, condition="legionellosis", location="Ohio", year=2023,
                                 other_location="Michigan", fmt="json")  # fmt: skip
    assert out["refused"] == "ambiguous_condition"
    assert "Legionellosis from toy_weekly" in out["message"]
    assert "Legionellosis, travel-associated from toy_weekly" in out["message"]
    one = analysis.compare_rates(reg, eng, condition="travel-associated", location="Ohio", year=2023,
                                 other_location="Michigan", fmt="json")  # fmt: skip
    assert "rows" in one and len(one["rows"]) == 8  # each kind of figure (year end, restatement) on its own


def test_a_zero_population_leaves_that_year_out_of_a_rate_trend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = pop_records()
    zero = [{**r, "population": 0} if (r["state"], r["year"]) == ("Michigan", 2016) else r for r in original]
    monkeypatch.setattr(analysis_helpers, "pop_records", lambda: zero)
    reg, eng = build(tmp_path)
    out = analysis.get_trend(reg, eng, condition="legionellosis", location="Michigan", fmt="json")
    assert "rows" in out, out  # not a StatsError refusal for the whole answer
    assert any("Michigan in 2016" in n for n in out["notes"])


def test_an_empty_population_never_hides_a_real_one(
    env: tuple[Registry, Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    reg, eng = env
    ds = reg.get("toy_pop")
    s = ds.semantic.series[0]
    answers = [None, 5000.0]

    def fake(*a: Any, **k: Any) -> tuple[list[analysis.Obs], list[str]]:
        return [analysis.Obs("Michigan", "MICHIGAN", 2023, answers.pop(0), "")], []

    monkeypatch.setattr(analysis, "read_series", fake)
    found, years = analysis.populations(eng, [(ds, s), (ds, s)], ["Michigan"], 2023, 2023)
    assert found[("Michigan", 2023)][0] == 5000.0 and years == {2023}


def test_a_schema_level_partial_areas_is_refused() -> None:
    import yaml

    from health_data_registry.registry import RegistryError, parse_contract

    bad = CASES_CONTRACT.replace(
        "      - {property: totalRows, value: \"upper(area) = 'US RESIDENTS'\"}\n",
        "      - {property: totalRows, value: \"upper(area) = 'US RESIDENTS'\"}\n"
        '      - {property: partialAreas, value: {"NEW YORK": "excludes New York City"}}\n',
    )
    assert bad != CASES_CONTRACT
    with pytest.raises(RegistryError, match="once, as partialPlaces"):
        parse_contract(yaml.safe_load(bad.replace("RULES_HERE\n", "")), expected_id="toy_weekly")


def test_a_negative_count_is_never_turned_into_a_rate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = case_records()
    bad = [{**r, "ytd": -5} if (r["area"], r["year"]) == ("OHIO", 2023) else r for r in original]
    monkeypatch.setattr(analysis_helpers, "case_records", lambda: bad)
    reg, eng = build(tmp_path)
    oh = rows_by(analysis.get_rate(reg, eng, condition="legionellosis", year=2023, fmt="json"), "location")[
        "Ohio"
    ]
    assert oh["rate_per_100k"] is None and "not a whole, non-negative number of cases" in oh["flags"]
    with pytest.raises(QueryRefused, match="not a whole, non-negative"):
        analysis._count(2.5, "a case count")
    assert analysis._count(3.0, "a case count") == 3 and not analysis.is_count(None)


def test_a_malformed_case_definition_is_a_plain_refusal(tmp_path: Path) -> None:
    """Since #919 a malformed caseDefinitions entry is refused when the contract loads (validate and CI), in plain
    words naming the field, so it never reaches an answer at all."""
    from health_data_registry.registry import RegistryError

    rules = CASES_RULES.replace("effectiveYear: 2020", "effectiveYear: soon")
    with pytest.raises(RegistryError, match="effectiveYear is a whole year"):
        build(tmp_path, rules=rules)


def test_nhsn_declares_the_publishers_suppression_rule() -> None:
    reg = load_registry(Path(__file__).resolve().parents[1])
    spec = reg.get("cdc_nhsn_ar_hai").contract.unreliable
    assert (spec.kind, spec.threshold) == ("publisher_suppressed", 20.0)
    assert "at least 20 isolates" in spec.description
    assert (
        analysis.unreliable_rule(reg.get("cdc_nhsn_ar_hai")) is None
    )  # the publisher blanks the cells itself
    assert all(ds.contract.unreliable.kind in ("none", "publisher_suppressed") for ds in reg)


# ---------------------------------------------------------------------------------- several labels (review round)

TOTAL_SERIES = (
    "  - {condition: legionellosis_total, label: 'Legionellosis, Total', metric: annual, measure: cases,\n"
    "     location_dimension: state, time_dimension: year}\n"
    "  - {condition: legionellosis_total, label: 'Legionellosis, Total', metric: weekly, measure: cases,\n"
    "     location_dimension: state, time_dimension: year, week_dimension: week}\n"
)


@pytest.fixture
def two_labels(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Registry, Engine]:
    """A total label beside its part (both read the same toy counts, so a sum would show as double)."""
    monkeypatch.setattr(analysis_helpers, "CASES_SEMANTIC", CASES_SEMANTIC + TOTAL_SERIES)
    return build(tmp_path)


def test_check_signal_refuses_several_labels_and_names_them(two_labels: tuple[Registry, Engine]) -> None:
    reg, eng = two_labels
    out = analysis.check_signal(reg, eng, condition="legionellosis", location="Michigan", year=2024, week=20,
                                fmt="json")  # fmt: skip
    assert out["refused"] == "ambiguous_condition"
    assert out["did_you_mean"] == ["Legionellosis (toy_weekly)", "Legionellosis, Total (toy_weekly)"]
    one = analysis.check_signal(reg, eng, condition="Legionellosis, Total", location="Michigan", year=2024,
                                week=20, fmt="json")  # fmt: skip
    assert "rows" in one


def test_total_label_never_added_to_its_part_in_rates_or_trends(two_labels: tuple[Registry, Engine]) -> None:
    reg, eng = two_labels
    rate = analysis.get_rate(
        reg, eng, condition="legionellosis", year=2023, locations=["Michigan"], fmt="json"
    )
    cols = rate["columns"]
    year_end = [r for r in rate["rows"] if r[cols.index("observation_type")] == "year_end_ytd"]
    got = sorted((r[cols.index("condition")], r[cols.index("cases")]) for r in year_end)
    assert got == [
        ("Legionellosis", annual("MICHIGAN", 2023)),
        ("Legionellosis, Total", annual("MICHIGAN", 2023)),
    ]
    trend = analysis.get_trend(reg, eng, condition="legionellosis", location="Michigan", fit_on="counts",
                               fmt="json")  # fmt: skip
    labels = [r[trend["columns"].index("condition")] for r in trend["rows"]]
    assert sorted(set(labels)) == ["Legionellosis", "Legionellosis, Total"]
    one = analysis.get_trend(reg, eng, condition="Legionellosis, Total", location="Michigan", fit_on="counts",
                             fmt="json")  # fmt: skip
    apc = trend["columns"].index("annual_percent_change")
    both = {r[apc] for r in trend["rows"] if r[1] == "Legionellosis, Total"}
    assert both == {r[apc] for r in one["rows"]}  # fitted on its own counts, not on the two added


def _animal(monkeypatch: pytest.MonkeyPatch) -> None:
    from health_data_registry.registry import Dataset

    monkeypatch.setattr(
        Dataset,
        "not_a_human_case_count",
        lambda self, label: "rabid animals, not people" if label == "Legionellosis, Total" else None,
    )


def test_rates_refuse_counts_that_are_not_people(
    two_labels: tuple[Registry, Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Counts that are not cases in people get a rate when asked (ADR 0018), labelled as not a rate of disease in
    people and citing the catalog's declaration; a human count beside them is unchanged."""
    reg, eng = two_labels
    _animal(monkeypatch)
    rate = analysis.get_rate(reg, eng, condition="Legionellosis, Total", year=2023, fmt="json")
    cols = rate["columns"]
    (row,) = [
        r
        for r in rate["rows"]
        if r[cols.index("location")] == "Michigan" and r[cols.index("observation_type")] == "year_end_ytd"
    ]
    assert row[cols.index("rate_per_100k")] is not None
    flags = row[cols.index("flags")]
    assert flags.startswith(
        "not a rate of disease in people: 'Legionellosis, Total' counts rabid animals, not people"
    )
    assert "the catalog's not_a_human_case_count" in flags
    compare = analysis.compare_rates(reg, eng, condition="Legionellosis, Total", location="Ohio", year=2023,
                                     other_location="Michigan", fmt="json")  # fmt: skip
    assert "rows" in compare and any("not a rate of disease in people" in n for n in compare["notes"])
    trend = analysis.get_trend(reg, eng, condition="Legionellosis, Total", location="Michigan", fmt="json")
    assert "rows" in trend and any("not a rate of disease in people" in n for n in trend["notes"])
    counts = analysis.get_trend(reg, eng, condition="Legionellosis, Total", location="Michigan", fit_on="counts",
                                fmt="json")  # fmt: skip
    assert "rows" in counts
    # Mixed with a human count: both rows get a rate, and only the animal one carries the note.
    mixed = analysis.get_rate(
        reg, eng, condition="legionellosis", year=2023, locations=["Michigan"], fmt="json"
    )
    cols = mixed["columns"]
    by = {
        r[cols.index("condition")]: r
        for r in mixed["rows"]
        if r[cols.index("observation_type")] == "year_end_ytd"
    }
    animal = by["Legionellosis, Total"]
    assert animal[cols.index("rate_per_100k")] is not None and animal[cols.index("cases")] == annual(
        "MICHIGAN", 2023
    )
    assert "not a rate of disease in people" in animal[cols.index("flags")]
    assert by["Legionellosis"][cols.index("rate_per_100k")] is not None
    assert "not a rate of disease" not in by["Legionellosis"][cols.index("flags")]
    trend = analysis.get_trend(reg, eng, condition="legionellosis", location="Michigan", fmt="json")
    assert {r[1] for r in trend["rows"]} == {"Legionellosis", "Legionellosis, Total"}


# ---------------------------------------------------------------------------------- not a case rate (#753)


def _counting(reg: Registry, measure: str) -> None:
    """The fixture's case series, re-declared as counting deaths or hospitalized patients (same rows, same SQL)."""
    for ds in reg:
        for i, s in enumerate(ds.semantic.series):
            if s.measure == "cases":
                ds.semantic.series[i] = s.model_copy(update={"measure": measure})


@pytest.mark.parametrize(
    ("measure", "said"),
    [
        ("deaths", "'Salmonellosis' counts deaths, not cases, so both its rates, age-adjusted and crude, are death rates"),
        ("hospitalized", "'Salmonellosis' counts only the patients who were hospitalized, so both its rates, "
                         "age-adjusted and crude, are rates of hospitalized patients"),
    ],
)  # fmt: skip
def test_age_adjust_says_a_death_or_hospitalized_rate_is_not_a_case_rate(
    env: tuple[Registry, Engine], measure: str, said: str
) -> None:
    reg, eng = env
    _counting(reg, measure)
    out = analysis.age_adjust(reg, eng, condition="salmonellosis", location="Michigan", year=2023, fmt="json")
    assert out.get("rows"), out
    [note] = [n for n in out["notes"] if n.startswith(said)]
    assert "not case rates" in note


@pytest.mark.parametrize(
    ("measure", "said"),
    [
        ("deaths", "'Legionellosis' counts deaths, not cases, so the reports a flag is about are deaths: more "
                   "(or fewer) deaths than usual"),
        ("hospitalized", "'Legionellosis' counts only the patients who were hospitalized, so the reports a flag is "
                         "about are hospitalized patients: more (or fewer) hospitalized patients than usual"),
    ],
)  # fmt: skip
def test_check_signal_says_what_a_death_or_hospitalized_flag_means(
    env: tuple[Registry, Engine], measure: str, said: str
) -> None:
    reg, eng = env
    _counting(reg, measure)
    out = analysis.check_signal(reg, eng, condition="legionellosis", location="Michigan", year=2024, week=20,
                                fmt="json")  # fmt: skip
    assert out.get("rows"), out
    assert any(n.startswith(said) and "not more (or fewer) cases" in n for n in out["notes"]), out["notes"]
    # check_signal compares counts and computes no rate, so it never calls its figure a rate.
    assert not any("rate" in n for n in out["notes"] if n.startswith("'Legionellosis'"))


def test_a_case_series_gets_no_not_a_case_note(env: tuple[Registry, Engine]) -> None:
    reg, eng = env
    out = analysis.age_adjust(reg, eng, condition="salmonellosis", location="Michigan", year=2023, fmt="json")
    sig = analysis.check_signal(reg, eng, condition="legionellosis", location="Michigan", year=2024, week=20,
                                fmt="json")  # fmt: skip
    assert not any("not cases" in n or "were hospitalized" in n for n in out["notes"] + sig["notes"])


def test_check_signal_reads_the_measure_of_every_series_under_its_label(env: tuple[Registry, Engine]) -> None:
    # A source can keep some rows in a second series of the same label (NNDSS's US Residents rows beside the
    # states); when that series counts deaths, the answer says so even though the first series counts cases.
    reg, eng = env
    for ds in reg:
        for s in list(ds.semantic.series):
            if s.label == "Legionellosis" and s.measure == "cases":
                ds.semantic.series.append(s.model_copy(update={"measure": "deaths"}))
    out = analysis.check_signal(reg, eng, condition="legionellosis", location="Michigan", year=2024, week=20,
                                fmt="json")  # fmt: skip
    assert out.get("rows"), out
    assert any(n.startswith("'Legionellosis' counts deaths, not cases") for n in out["notes"]), out["notes"]


# ---------------------------------------------------------------------------------- age_adjust names the count (#759)


@pytest.mark.parametrize(
    ("measure", "counts"),
    [("deaths", "counts of deaths"), ("hospitalized", "counts of hospitalized patients")],
)
def test_age_adjust_names_what_a_series_counts(
    env: tuple[Registry, Engine], measure: str, counts: str
) -> None:
    """A deaths or hospitalized series is never called case counts: the refusals name what it counts, and the
    `measure` column says what `cases` holds."""
    reg, eng = env
    _counting(reg, measure)
    out = analysis.age_adjust(reg, eng, condition="salmonellosis", location="Michigan", year=2023, fmt="json")
    rows = [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
    assert rows and {r["measure"] for r in rows} == {measure}
    method = next(n for n in out["notes"] if n.startswith("Method:"))
    assert "its count over its population" in method and "its cases" not in method
    none = str(analysis.age_adjust(reg, eng, condition="salmonellosis", location="Michigan", year=2019))
    assert f"No age-specific {counts}" in none and "case counts" not in none
    mismatch = str(analysis.age_adjust(reg, eng, condition="salmonellosis", location="Ohio", year=2023))
    # Groups that don't match the standard: the counts by age are shown instead (ADR 0018: a qualified answer, not a
    # refusal), and its `measure` column and notes name what they count, never "case counts".
    shown = analysis.age_adjust(reg, eng, condition="salmonellosis", location="Ohio", year=2023, fmt="json")
    assert {r[shown["columns"].index("measure")] for r in shown["rows"]} == {measure}
    assert "case counts" not in mismatch
    no_age = str(analysis.age_adjust(reg, eng, condition="legionellosis", location="Michigan", year=2023))
    assert f"needs {counts} and population" in no_age and f"has {counts} by age group" in no_age
    assert "case counts" not in no_age


def test_age_adjust_says_case_counts_and_measure_cases_for_a_case_series(
    env: tuple[Registry, Engine],
) -> None:
    reg, eng = env
    out = analysis.age_adjust(reg, eng, condition="salmonellosis", location="Michigan", year=2023, fmt="json")
    assert {r[out["columns"].index("measure")] for r in out["rows"]} == {"cases"}
    no_age = str(analysis.age_adjust(reg, eng, condition="legionellosis", location="Michigan", year=2023))
    assert "needs case counts and population" in no_age


def test_counts_of_names_one_measure_or_all_three() -> None:
    assert analysis._counts_of(["deaths", "deaths"]) == "counts of deaths"
    assert analysis._counts_of(["cases"]) == "case counts"
    assert analysis._counts_of(["cases", "deaths"]) == "counts of cases, deaths or hospitalized patients"
    assert analysis._counts_of([]) == "counts of cases, deaths or hospitalized patients"


# ---------------------------------------------------------------------------------- not a human case count (#645)


@pytest.fixture(scope="module")
def smoke_registry() -> Registry:
    from tests.smoke.fixtures import ROOT

    return load_registry(ROOT)


def test_not_a_human_count_is_read_by_the_series_condition_as_well_as_its_label(
    smoke_registry: Registry,
) -> None:
    """The catalog keys not_a_human_case_count by the publisher's condition label, and a series' label is often a
    longer description: the declaration applies through the series' condition too, as notIncidence does (#645)."""
    ds = smoke_registry.get("cdc_arln_cauris")
    declared = ds.not_a_human_case_count("Candida auris")
    assert declared and "isolates" in declared
    s = ds.semantic.series[0]
    assert s.condition == "Candida auris" and s.label != s.condition  # the label alone never matched
    assert analysis.not_a_human_count(ds, s) == declared
    # A label that is itself the declared condition label still matches, whatever the condition says.
    by_label = s.model_copy(update={"condition": "something else", "label": "Candida auris"})
    assert analysis.not_a_human_count(ds, by_label) == declared
    # Neither declared: no reason, never a guess from the label's words.
    other = s.model_copy(
        update={"condition": "Candida auris, clinical", "label": "C. auris isolates, not cases"}
    )
    assert analysis.not_a_human_count(ds, other) is None
    note = analysis.not_incidence_note(ds, s)
    assert note and note.startswith("not a rate of disease in people:") and declared in note


def test_not_a_human_count_reads_the_pinned_label_and_a_limit_by_its_figure(smoke_registry: Registry) -> None:
    """CMS's series condition adds ' SIR' to the publisher's label, so the label its filter pins is the catalog's
    key; a pin may be a list of labels; and a confidence-limit series (limit_of) carries its SIR's reason (#645)."""
    cms = smoke_registry.get("cms_hai_state")
    dim = cms.entry.conditions.dimension
    assert dim is not None
    mrsa = [x for x in cms.semantic.series if x.condition.startswith("MRSA")]
    (sir,) = [x for x in mrsa if x.metric == "sir"]
    assert cms.not_a_human_case_count(sir.condition) is None and cms.not_a_human_case_count(sir.label) is None
    reason = analysis.not_a_human_count(cms, sir)
    assert reason and "standardized infection ratio" in reason
    pinned = sir.filters[dim]
    as_list = sir.model_copy(update={"filters": {dim: ["not a label", pinned]}})
    assert analysis.not_a_human_count(cms, as_list) == reason
    limits = [x for x in mrsa if x.limit_of == "sir"]
    assert len(limits) == 2 and all(cms.not_a_human_case_count(str(x.filters[dim])) is None for x in limits)
    assert all(analysis.not_a_human_count(cms, x) == reason for x in limits)


def test_a_series_with_both_declarations_gets_both_notes(
    smoke_registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """not_a_human_case_count and notIncidence on one label: the answer carries both notes, never only the first."""
    from health_data_registry.registry import Dataset

    ds = smoke_registry.get("cdc_arln_cauris")
    s = ds.semantic.series[0]
    monkeypatch.setattr(
        Dataset, "not_incidence", lambda self, label: "screening finds" if label == s.condition else None
    )
    monkeypatch.setattr(Dataset, "not_incidence_label", lambda self, label: "colonisation, not infection")
    note = analysis.not_incidence_note(ds, s)
    assert note and note.startswith("not a rate of disease in people:")
    assert "colonisation, not infection" in note and "notIncidence" in note
    notes = analysis._qualified_notes([(ds, s)])
    assert len(notes) == 2 and "not_a_human_case_count" in notes[0] and "notIncidence" in notes[1]


def test_rates_carry_the_not_a_human_note_for_a_series_matched_by_condition_only(
    two_labels: tuple[Registry, Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end: a declaration keyed by the series' condition (not its label) reaches get_rate's flags and
    compare_rates' notes (#645)."""
    from health_data_registry.registry import Dataset

    reg, eng = two_labels
    monkeypatch.setattr(
        Dataset,
        "not_a_human_case_count",
        lambda self, label: "rabid animals, not people" if label == "legionellosis_total" else None,
    )
    rate = analysis.get_rate(reg, eng, condition="Legionellosis, Total", year=2023, fmt="json")
    cols = rate["columns"]
    (row,) = [
        r
        for r in rate["rows"]
        if r[cols.index("location")] == "Michigan" and r[cols.index("observation_type")] == "year_end_ytd"
    ]
    assert row[cols.index("flags")].startswith("not a rate of disease in people: 'Legionellosis, Total'")
    compare = analysis.compare_rates(reg, eng, condition="Legionellosis, Total", location="Ohio", year=2023,
                                     other_location="Michigan", fmt="json")  # fmt: skip
    assert any("not a rate of disease in people" in n for n in compare["notes"])


def test_the_analysis_tools_carry_the_open_questions_note(tmp_path: Path) -> None:
    """#289: a question with a physician's wording reaches every analysis answer as that fact; no other is shown."""
    asked = (
        CASES_RULES
        + '  - {property: openQuestions, value: [{question: "Did CDC change the case definition in 2020?", '
        'plain: "CDC has not said whether 2020 counts are comparable."}]}\n'
    )
    reg, eng = build(tmp_path, rules=asked)
    one = "CDC has not said whether 2020 counts are comparable."
    answers = {
        "get_rate": analysis.get_rate(reg, eng, condition="legionellosis", year=2023, locations=["Michigan"],
                                      fmt="json"),
        "compare_rates": analysis.compare_rates(reg, eng, condition="legionellosis", location="Ohio", year=2023,
                                                other_location="Michigan", fmt="json"),
        "get_trend": analysis.get_trend(reg, eng, condition="legionellosis", location="Michigan", fmt="json"),
    }  # fmt: skip
    for tool, out in answers.items():
        assert isinstance(out, dict), out
        assert any(n.startswith(f"toy_weekly: {one}") for n in out["notes"]), (tool, out["notes"])
