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
from health_data_registry.registry import AgeBand, Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.analysis_helpers import (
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
    prop,
    rows_by,
)
from tests.conftest import raw_fetch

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
    "terms don't allow us to republish a copy. Try again in a few minutes."
)


@pytest.fixture
def one_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> tuple[Registry, Engine]:
    code = getattr(request, "param", "publisher_unreachable")
    reg, eng = _registry(tmp_path, {OTHER: _other()})
    real = Engine.manifest

    def manifest(self: Engine, dataset_id: str) -> Any:
        if dataset_id == OTHER:
            raise QueryRefused(code, UNREACHABLE)
        return real(self, dataset_id)

    monkeypatch.setattr(Engine, "manifest", manifest)
    return reg, eng


@pytest.mark.parametrize("one_unreadable", ["publisher_unreachable", "live_models_stale"], indirect=True)
def test_one_unreadable_source_never_sinks_a_rate(one_unreadable: tuple[Registry, Engine]) -> None:
    """hepvax F3: get_rate("Hepatitis C", 2022, ["West Virginia"]) failed on an unrelated source."""
    reg, eng = one_unreadable
    out = analysis.get_rate(
        reg, eng, condition="legionellosis", year=2023, locations=["Michigan"], fmt="json"
    )
    assert "refused" not in out
    mi = rows_by(out, "location")["Michigan"]
    assert mi["cases"] == annual("MICHIGAN", 2023) and mi["case_source"] == "toy_weekly"
    unread = [n for n in out["notes"] if "was left out of this answer" in n]
    assert len(unread) == 1 and OTHER in unread[0] and "could not be reached" in unread[0]


def test_one_unreadable_source_never_sinks_a_comparison(one_unreadable: tuple[Registry, Engine]) -> None:
    """hepvax F3: compare_rates("Hepatitis C", West Virginia vs Ohio) failed twice on unrelated sources."""
    reg, eng = one_unreadable
    out = analysis.compare_rates(reg, eng, condition="legionellosis", location="Michigan", year=2023,
                                 other_location="Ohio", fmt="json")  # fmt: skip
    assert "refused" not in out and any(r[0].startswith("rate ratio") for r in out["rows"])
    assert any("was left out of this answer" in n and OTHER in n for n in out["notes"])


def test_one_unreadable_source_never_sinks_a_trend(one_unreadable: tuple[Registry, Engine]) -> None:
    """resp F9: a flu trend refused with an unrelated source's hub-release message."""
    reg, eng = one_unreadable
    out = analysis.get_trend(reg, eng, condition="legionellosis", location="Ohio", fmt="json")
    at = out["columns"].index("source_id")
    assert "refused" not in out and {r[at] for r in out["rows"]} == {"toy_weekly"}
    assert any("was left out of this answer" in n and OTHER in n for n in out["notes"])


@pytest.fixture
def no_population(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Registry, Engine]:
    reg, eng = _registry(tmp_path, {})
    real = Engine.manifest

    def manifest(self: Engine, dataset_id: str) -> Any:
        if dataset_id == "toy_pop":
            raise QueryRefused("publisher_unreachable", "The population file could not be reached.")
        return real(self, dataset_id)

    monkeypatch.setattr(Engine, "manifest", manifest)
    return reg, eng


def test_an_unreadable_population_still_leaves_the_counts(no_population: tuple[Registry, Engine]) -> None:
    reg, eng = no_population
    out = analysis.get_rate(
        reg, eng, condition="legionellosis", year=2023, locations=["Michigan"], fmt="json"
    )
    mi = rows_by(out, "location")["Michigan"]
    assert mi["cases"] == annual("MICHIGAN", 2023) and "population couldn't be read just now" in mi["flags"]
    assert any("was left out of this answer" in n and "toy_pop" in n for n in out["notes"])


def test_a_place_no_source_has_is_not_blamed_on_the_population(
    no_population: tuple[Registry, Engine],
) -> None:
    """A tuberculosis trend for India was refused as an unreadable Census file; WHO simply has no row for India."""
    reg, eng = no_population
    out = analysis.get_trend(reg, eng, condition="legionellosis", location="India", fmt="json")
    assert out["refused"] == "too_few_points" and "population file" not in str(out)
    known = analysis.get_trend(reg, eng, condition="legionellosis", location="Ohio", fmt="json")
    assert known["refused"] == "publisher_unreachable"  # here the counts do need it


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


LISTED = CASES_CONTRACT.replace(
    "customProperties: [{property: role, value: dimension},",
    'enum: [{value: "Detroit Case Rate"}, {value: "Michigan Case Rate"}],\n'
    "         customProperties: [{property: role, value: dimension},",
)


def _live(monkeypatch: pytest.MonkeyPatch, dataset_id: str) -> None:
    """Make one toy source read live from the publisher (catalog tier live), as the Detroit dashboard is."""
    from health_data_registry.registry import CatalogEntry

    real = CatalogEntry.__dict__["tier"]
    monkeypatch.setattr(
        CatalogEntry, "tier", property(lambda self: "live" if self.id == dataset_id else real.fget(self))
    )


def test_a_live_source_that_lists_its_places_is_never_fetched_for_another(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """hepvax F3: the Detroit dashboard (places 'Detroit Case Rate', 'Michigan Case Rate', read live) was fetched
    for a West Virginia question. Its contract lists every place it holds, so it is never fetched for another."""
    assert LISTED != CASES_CONTRACT
    reg, eng = _registry(tmp_path, {OTHER: _other(LISTED)})
    _live(monkeypatch, OTHER)
    s = reg.get(OTHER).semantic.series[0]
    assert not tools.may_hold_places(reg.get(OTHER), s, ["Ohio"])  # from the contract alone, nothing read
    assert tools.may_hold_places(reg.get(OTHER), s, ["Ohio", "Detroit Case Rate"]) and tools.may_hold_places(
        reg.get(OTHER), s, []
    )
    read: list[str] = []
    real = Engine.manifest

    def manifest(self: Engine, dataset_id: str) -> Any:
        read.append(dataset_id)
        return real(self, dataset_id)

    monkeypatch.setattr(Engine, "manifest", manifest)
    assert tools._match_places(eng, reg.get(OTHER), s, ["Ohio"]) == ({}, ["Ohio"])
    assert OTHER not in read
    # Without places asked, the source is read as before (its enum never hides its rows).
    tools._match_places(eng, reg.get(OTHER), s, [])
    assert OTHER in read


def test_a_stored_source_is_read_whatever_its_enum_says(tmp_path: Path) -> None:
    """using-dbt review on #400: nothing tests a contract enum against the data, so a stored copy is always read;
    a place the publisher added after the contract was written is never hidden."""
    reg, eng = _registry(tmp_path, {OTHER: _other(LISTED)})
    out = analysis.get_rate(reg, eng, condition="legionellosis", year=2023, locations=["Ohio"], fmt="json")
    assert {r[out["columns"].index("case_source")] for r in out["rows"]} == {"toy_weekly", OTHER}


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


def test_a_nation_only_source_covering_part_of_the_nation_is_never_its_rate(tmp_path: Path) -> None:
    """code-review and using-dbt review on #400: CDC's EIP C. difficile count covers the EIP sites only, though its
    catalog's geography is [nation]. Its figure is never keyed to the United States or divided by its population;
    a whole-area series that declares no narrower coverage is."""
    from tests.analysis_helpers import catalog as toy_catalog

    sites = NATIONWIDE.replace(
        "the publisher's nationwide row", "the surveillance sites combined, not by state"
    )
    for semantic, nation in (
        (sites, False),
        (NATIONWIDE.replace(',\n     place_coverage: "the publisher\'s nationwide row"', ""), True),
    ):
        root = tmp_path / str(nation)
        root.mkdir()
        assert semantic != NATIONWIDE
        only = CASES_SEMANTIC.split("series:\n")[0] + "series:\n" + semantic
        reg, eng = _registry(root, {OTHER: _other(semantic=only)}, with_weekly=False)
        (root / "reg" / "catalog" / f"{OTHER}.yaml").write_text(toy_catalog(OTHER, geography="[nation]"))
        reg = load_registry(root / "reg")
        eng = Engine(registry=reg, lake=root / "lake")
        ds = reg.get(OTHER)
        assert (analysis._unlocated_place(ds, ds.semantic.series[0]) == "United States") is nation
        if not nation:
            out = analysis.get_rate(reg, eng, condition="legionellosis", year=2023, locations=["United States"],
                                    fmt="json")  # fmt: skip
            assert not out["rows"] and "No rows for: United States." in out["notes"]
            assert any("the surveillance sites combined" in n for n in out["notes"])


def test_only_a_source_that_cant_be_read_just_now_is_left_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """code-review on #400: too many rows is about the question, so it is the answer's own refusal with its own
    next step, never "couldn't be read just now"."""
    reg, eng = _registry(tmp_path, {OTHER: _other()})
    real = Engine.manifest

    def manifest(self: Engine, dataset_id: str) -> Any:
        if dataset_id == OTHER:
            raise QueryRefused("too_many_rows", "Too many rows (toy).")
        return real(self, dataset_id)

    monkeypatch.setattr(Engine, "manifest", manifest)
    for out in (
        analysis.get_rate(reg, eng, condition="legionellosis", year=2023, locations=["Ohio"], fmt="json"),
        analysis.get_trend(reg, eng, condition="legionellosis", location="Ohio", fmt="json"),
        analysis.check_signal(reg, eng, condition="legionellosis", location="Ohio", year=2023, week=30, source_id=OTHER,
                              fmt="json"),
    ):  # fmt: skip
        assert out["refused"] == "too_many_rows" and "fewer places" in out["next_step"]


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
    assert not any("assumes the case definition stayed the same" in n for n in out["notes"])
    (note,) = [n for n in out["notes"] if "may span a change of case definition" in n]
    assert note == out["notes"][0] and "year of change isn't stated here" in note
    cmp = analysis.compare_rates(reg, eng, condition="legionellosis", location="Ohio", year=2023, other_year=2016,
                                 fmt="json")  # fmt: skip
    assert "refused" not in cmp and "may span a change of case definition" in cmp["notes"][0]
    assert analysis._open_definition_notes(reg.get("toy_weekly"), [2016, 2023]) == [cmp["notes"][0]]
    plain_reg, _ = build(tmp_path / "plain")
    assert analysis._open_definition_notes(plain_reg.get("toy_weekly"), [2016, 2023]) == []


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
        (OPEN_DEFINITION.replace("about: caseDefinitions", "about: caseDefinition"), "caseDefinitions, not"),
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
    assert any("late reports" in n and "never merged" in n for n in out["notes"])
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
    method = out["notes"][0]
    assert "mean of 6 historical 4-week totals" in method and "each past year the data holds" in method
    none = analysis.check_signal(reg, eng, condition="legionellosis", location="Michigan", year=2015, week=30,
                                 fmt="json")  # fmt: skip
    # No past year: no baseline, so no signal; the weekly counts held come back with a next question (ADR 0018).
    assert "refused" not in none and "no year before 2015 is in the data" in " ".join(none["notes"])
    assert none["columns"][:4] == ["location", "condition", "year", "week"]


def test_a_signal_never_skips_a_year_missing_inside_its_baseline(tmp_path: Path) -> None:
    """code-review on #400: with 2018 missing between 2016 and 2019, the baseline is never quietly 3 years: the
    missing year's periods are named as left out of the baseline (ADR 0018)."""
    gap = [r for r in case_records() if r["year"] != 2018]
    assert len(gap) < len(case_records())
    reg, eng = _registry(tmp_path, {OTHER: (*_other()[:2], gap)}, with_weekly=False)
    out = analysis.check_signal(reg, eng, condition="legionellosis", location="Michigan", year=2020, week=30,
                                fmt="json")  # fmt: skip
    assert "refused" not in out, out
    (left,) = [n for n in out["notes"] if "historical 4-week periods have no week with a number" in n]
    assert left.startswith("3 of the 15 historical") and "2018 weeks" in left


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
    assert not any("was left out of this answer" in n for n in out["notes"])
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
        assert not any("was left out of this answer" in str(n) for n in call().get("notes", []))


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


def test_a_deaths_series_is_named_as_deaths_beside_cases(tmp_path: Path) -> None:
    """code-review, using-dbt and better-writing reviews on #400: count_series chooses deaths too (HepTracker's
    NVSS deaths), so each row says what it counts and a death rate is never read as a case rate."""
    deaths = CASES_SEMANTIC.replace("label: Legionellosis,", "label: Legionellosis deaths,").replace(
        "measure: cases,", "measure: deaths,"
    )
    assert deaths.count("measure: deaths,") == 3
    reg, eng = _registry(tmp_path, {OTHER: _other(semantic=deaths)})
    out = analysis.get_rate(reg, eng, condition="legionellosis", year=2023, locations=["Ohio"], fmt="json")
    rows = [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
    assert {(r["condition"], r["measure"]) for r in rows} == {
        ("Legionellosis", "cases"),
        ("Legionellosis deaths", "deaths"),
    }
    assert any(n.startswith("'Legionellosis deaths' counts deaths, not cases") for n in out["notes"])
    assert not any("No case counts" in n for n in out["notes"])
    cmp = analysis.compare_rates(reg, eng, condition="legionellosis", location="Ohio", year=2023,
                                 other_location="Michigan", fmt="json")  # fmt: skip
    assert cmp["refused"] == "ambiguous_condition" and f"Legionellosis deaths from {OTHER}" in cmp["message"]


def test_a_hospitalized_series_is_named_as_hospitalized_beside_cases(tmp_path: Path) -> None:
    """#699: a count of hospitalized patients is its own series measure, so its rate is said to be a rate of
    hospitalized patients, never read as a case rate or an admission rate."""
    hosp = CASES_SEMANTIC.replace(
        "label: Legionellosis,", "label: Legionellosis hospitalized patients,"
    ).replace("measure: cases,", "measure: hospitalized,")
    assert hosp.count("measure: hospitalized,") == 3
    reg, eng = _registry(tmp_path, {OTHER: _other(semantic=hosp)})
    out = analysis.get_rate(reg, eng, condition="legionellosis", year=2023, locations=["Ohio"], fmt="json")
    rows = [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
    assert ("Legionellosis hospitalized patients", "hospitalized") in {
        (r["condition"], r["measure"]) for r in rows
    }
    assert any(
        n.startswith("'Legionellosis hospitalized patients' counts only the patients who were hospitalized")
        and "not a case rate or an admission rate" in n
        for n in out["notes"]
    )


def test_a_comparison_of_two_kinds_of_figure_blames_neither_side(
    env_counts: tuple[Registry, Engine], monkeypatch: pytest.MonkeyPatch
) -> None:
    """code-review on #400: one year has a rate only as a restatement and the other only as a year-end figure.
    Neither side lacks a rate, so the answer says the kinds differ, never that one side's rate can't be worked out;
    it gives no ratio and returns each side's rate as held (ADR 0018)."""
    reg, eng = env_counts
    real = analysis._rate_rows

    def rate_rows(*args: Any, **kwargs: Any) -> Any:
        rows, missing, used = real(*args, **kwargs)
        year = args[4]
        keep = analysis.RESTATEMENT if year == 2022 else analysis.YEAR_END
        return [r for r in rows if r.observation == keep], missing, used

    monkeypatch.setattr(analysis, "_rate_rows", rate_rows)
    out = analysis.compare_rates(reg, eng, condition="legionellosis", location="Michigan", year=2022,
                                 other_year=2023, fmt="json")  # fmt: skip
    assert "refused" not in out
    notes = " ".join(out["notes"])
    assert "No rate ratio or difference is worked out" in notes
    assert "Michigan in 2022 has a rate only as subsequent_year_restatement" in notes
    assert "Michigan in 2023 only as year_end_ytd" in notes
    assert "can't be worked out" not in notes
    assert not any(str(r[0]).startswith("rate ratio") for r in out["rows"])


def test_an_isolate_series_says_its_rate_counts_isolates_not_cases(tmp_path: Path) -> None:
    """code-review on #346: BEAM's series say cases (so the rate tools read them), but their measure counts
    isolates, and one patient can give more than one. Every rate tool still works the figure out (hard rule 2) and
    says plainly, from the measure's declared unit and description, that it is not a case rate."""
    isolates = CASES_SEMANTIC.replace(
        "{name: ytd, column: ytd, kind: running_count}",
        '{name: ytd, column: ytd, kind: running_count, unit: "isolates", description: "Isolates, not people."}',
    )
    reg, eng = _registry(tmp_path, {OTHER: _other(semantic=isolates)}, with_weekly=False)
    want = (
        "'Legionellosis' counts isolates, not cases (Isolates, not people), so its rate is isolates per 100,000 "
        f"people, not a case rate. describe_dataset and list_caveats for {OTHER} say how they relate to cases."
    )
    rate = analysis.get_rate(reg, eng, condition="legionellosis", year=2023, locations=["Ohio"], fmt="json")
    assert rate["notes"].count(want) == 1 and rate["rows"]
    cmp = analysis.compare_rates(reg, eng, condition="legionellosis", location="Ohio", year=2023,
                                 other_location="Michigan", fmt="json")  # fmt: skip
    assert want in cmp["notes"]
    trend = analysis.get_trend(reg, eng, condition="legionellosis", location="Ohio", fmt="json")
    assert trend["notes"].count(want) == 1


def test_a_case_series_or_one_whose_unit_is_cases_gets_no_isolate_note(tmp_path: Path) -> None:
    reg, eng = _registry(tmp_path, {})
    ds = reg.get("toy_weekly")
    assert [analysis.unit_note(ds, s) for s in ds.semantic.series] == [None, None, None]
    out = analysis.get_rate(reg, eng, condition="legionellosis", year=2023, locations=["Ohio"], fmt="json")
    assert not any("not a case rate" in n for n in out["notes"])
    for i, unit in enumerate(("cases", "cases or deaths")):
        sem = CASES_SEMANTIC.replace(
            "{name: ytd, column: ytd, kind: running_count}",
            f'{{name: ytd, column: ytd, kind: running_count, unit: "{unit}"}}',
        )
        (tmp_path / str(i)).mkdir()
        reg_u, _ = _registry(tmp_path / str(i), {OTHER: _other(semantic=sem)}, with_weekly=False)
        other = reg_u.get(OTHER)
        assert [analysis.unit_note(other, s) for s in other.semantic.series] == [None, None, None], unit
    beam = load_registry(Path(__file__).resolve().parents[1]).get("cdc_beam_report")
    notes = [analysis.unit_note(beam, s) for s in beam.semantic.series]
    assert all(n and "counts isolates, not cases" in n and "more than one isolate" in n for n in notes)


# ---------------------------------------------------------------------------------- a count of some ages (#817)

BAND = "toy_pop13"
BAND_POP = {"Michigan": 8_000_000}  # people aged 13 and over, Michigan 2021-2023 only


def _band_model(metric_filters: str = '["age >= 13"]') -> tuple[str, str]:
    """toy_pop13's contract and semantic model: one row per state, year and single year of age, and a population
    series of people aged 13 and over whose metric reads `metric_filters`."""
    contract = POP_CONTRACT.replace("toy_pop", BAND) + prop("age", "INTEGER", "dimension", required=True)
    sem = (
        POP_SEMANTIC.replace("toy_pop", BAND)
        .replace(
            "  - {name: year, column: year,",
            "  - {name: age, column: age, type: categorical, non_additive: false}\n  - {name: year, column: year,",
        )
        .replace("aggregation: sum}", f"aggregation: sum, filters: {metric_filters}}}")
        .replace(
            "measure: population, location_dimension",
            "measure: population, ages: {min: 13}, location_dimension",
        )
        .replace(
            "measure: population, time_dimension", "measure: population, ages: {min: 13}, time_dimension"
        )
    )
    assert sem.count("ages: {min: 13}") == 2 and metric_filters in sem
    return contract, sem


def _aged(tmp: Path, band_pop: dict[str, int] = BAND_POP) -> tuple[Registry, Engine]:
    """A count of people aged 13 and over (OTHER), the all-ages population (toy_pop) and a population of people
    aged 13 and over loaded for Michigan 2021-2023 only (toy_pop13; one row below 13, which the metric leaves out)."""
    sem = CASES_SEMANTIC.replace("measure: cases,", "measure: cases, ages: {min: 13},")
    assert sem.count("ages: {min: 13}") == 3
    band_contract, band_sem = _band_model()
    band_rows = [
        {"state": s, "year": y, "age": a, "population": p if a == 13 else 1_000_000}
        for s, p in band_pop.items()
        for y in (2021, 2022, 2023)
        for a in (12, 13)
    ]
    return _registry(
        tmp,
        {OTHER: _other(semantic=sem), BAND: (band_contract, band_sem, band_rows)},
        with_weekly=False,
    )


def _rows(out: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {r["location"]: r for r in (dict(zip(out["columns"], x, strict=True)) for x in out["rows"])}


def test_a_count_of_people_13_and_over_is_divided_by_the_population_of_those_ages(tmp_path: Path) -> None:
    reg, eng = _aged(tmp_path)
    out = analysis.get_rate(
        reg, eng, condition="legionellosis", year=2023, locations=["Michigan"], fmt="json"
    )
    mi = _rows(out)["Michigan"]
    assert mi["population"] == BAND_POP["Michigan"] and mi["population_source"] == BAND
    assert mi["rate_per_100k"] == pytest.approx(mi["cases"] / BAND_POP["Michigan"] * 1e5, rel=1e-3)
    assert (
        "divided by the Census population of people aged 13 and over, the ages the count covers"
        in mi["flags"]
    )


def test_where_no_population_of_those_ages_is_loaded_the_rate_is_given_and_says_so(tmp_path: Path) -> None:
    """ADR 0018: qualify, don't refuse. Ohio has no population aged 13 and over here, so the rate is set against
    the whole population, and the row says so and that it is lower than the rate among people aged 13 and over."""
    reg, eng = _aged(tmp_path)
    out = analysis.get_rate(reg, eng, condition="legionellosis", year=2023, locations=["Ohio"], fmt="json")
    oh = _rows(out)["Ohio"]
    assert oh["population_source"] == "toy_pop" and oh["rate_per_100k"] is not None
    assert "no Census population of those ages is loaded for Ohio in 2023" in oh["flags"]
    assert "lower than the rate among people aged 13 and over" in oh["flags"]


def test_a_comparison_says_when_its_two_rates_have_different_denominators(tmp_path: Path) -> None:
    reg, eng = _aged(tmp_path)
    out = analysis.compare_rates(reg, eng, condition="legionellosis", location="Michigan", year=2023,
                                 other_location="Ohio", fmt="json")  # fmt: skip
    assert any(
        "divided by different populations" in n and "people aged 13 and over" in n for n in out["notes"]
    )
    same = analysis.compare_rates(reg, eng, condition="legionellosis", location="Michigan", year=2023,
                                  other_year=2022, fmt="json")  # fmt: skip
    assert not any("divided by different populations" in n for n in same["notes"])


def test_a_trend_never_mixes_the_two_denominators(tmp_path: Path) -> None:
    reg, eng = _aged(tmp_path)
    inside = analysis.get_trend(reg, eng, condition="legionellosis", location="Michigan", year_start=2021,
                                year_end=2023, fmt="json")  # fmt: skip
    assert any("divided by the Census population of people aged 13 and over" in n for n in inside["notes"])
    # 2020-2023 for Michigan (the toy's case definition changes in 2020, so the fit starts there): 2020 has no
    # population of those ages, so every year of the fit uses everyone's.
    across = analysis.get_trend(reg, eng, condition="legionellosis", location="Michigan", year_start=2019,
                                year_end=2023, fmt="json")  # fmt: skip
    note = next(n for n in across["notes"] if "no Census population of those ages" in n)
    assert "for Michigan in 2020," in note and "the fit uses the whole population for every year" in note
    assert all(r[across["columns"].index("years")] == "2020-2023" for r in across["rows"])


def _michigan_rate(reg: Registry, eng: Engine) -> tuple[dict[str, Any], dict[str, Any]]:
    """get_rate's answer for Michigan in 2023, and its Michigan row."""
    out: dict[str, Any] = analysis.get_rate(
        reg, eng, condition="legionellosis", year=2023, locations=["Michigan"], fmt="json"
    )
    return out, _rows(out)["Michigan"]


def _births(tmp: Path) -> tuple[Registry, Engine]:
    sem = CASES_SEMANTIC.replace("measure: cases,", "measure: cases, per_live_births: true,")
    return _registry(tmp, {OTHER: _other(semantic=sem)}, with_weekly=False)


def test_a_count_rated_per_live_births_is_shown_with_no_rate_per_residents(tmp_path: Path) -> None:
    """#1288: with no rate of the publisher's own, get_rate keeps the count, gives no rate and says why."""
    reg, eng = _births(tmp_path)
    _, mi = _michigan_rate(reg, eng)
    assert mi["cases"] is not None and mi["rate_per_100k"] is None and not mi["population"]
    assert "rated per 100,000 live births, and no live births are loaded, so no rate" in mi["flags"]
    assert "get_series" not in mi["flags"]


@pytest.mark.parametrize("tool", ["compare_rates", "get_trend"])
def test_a_count_rated_per_live_births_is_never_compared_or_fitted_per_resident(
    tmp_path: Path, tool: str
) -> None:
    reg, eng = _births(tmp_path)
    where: dict[str, Any] = {
        "compare_rates": {"location": "Michigan", "year": 2023, "other_year": 2022},
        "get_trend": {"location": "Michigan", "year_start": 2021, "year_end": 2023},
    }[tool]
    out = getattr(analysis, tool)(reg, eng, condition="legionellosis", fmt="json", **where)
    assert out["refused"] == "no_population_by_group"
    assert "rated per 100,000 live births" in out["message"]
    assert "rate per 100,000 live births" in out["next_step"]
    if tool == "get_trend":
        counts = analysis.get_trend(reg, eng, condition="legionellosis", fit_on="counts", fmt="json", **where)
        assert counts["rows"]


@pytest.mark.parametrize(
    ("series", "expect"),
    [
        ("measure: rate, ages: {min: 13}", "ages is for a count or a population"),
        ("measure: cases, ages: {min: 13, max: 5}", "is below min"),
    ],
)
def test_ages_is_checked_when_the_model_loads(tmp_path: Path, series: str, expect: str) -> None:
    sem = CASES_SEMANTIC.replace("measure: cases,", f"{series},", 1)
    with pytest.raises(Exception, match=expect):
        _registry(tmp_path, {OTHER: _other(semantic=sem)}, with_weekly=False)


def test_a_comparison_with_different_denominators_also_sets_both_against_the_whole_population(
    tmp_path: Path,
) -> None:
    """ADR 0018: beside the mixed ratio, the same comparison with both counts over the whole population."""
    reg, eng = _aged(tmp_path)
    out = analysis.compare_rates(reg, eng, condition="legionellosis", location="Michigan", year=2023,
                                 other_location="Ohio", fmt="json")  # fmt: skip
    what = [r[out["columns"].index("what")] for r in out["rows"]]
    whole = [w for w in what if "(both on the whole population)" in w]
    # Two kinds of figure here (a year-end running total and its restatement), each with its 4 rows.
    assert len(whole) == 8 and sum(w.startswith("rate ratio") for w in whole) == 2
    mi = next(
        r
        for r in out["rows"]
        if r[0].startswith("rate per 100,000: Michigan 2023")
        and r[0].endswith("(both on the whole population)")
    )
    assert mi[out["columns"].index("population")] != BAND_POP["Michigan"]
    assert "divided here by the whole population, as the other side's is" in mi[out["columns"].index("flags")]
    assert any("both on the whole population' set both counts against the whole population" in n
               for n in out["notes"])  # fmt: skip
    same = analysis.compare_rates(reg, eng, condition="legionellosis", location="Michigan", year=2023,
                                  other_year=2022, fmt="json")  # fmt: skip
    assert not any("whole population" in r[0] for r in same["rows"])


def test_a_population_of_those_ages_that_cant_be_read_never_sinks_the_rate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing or unreadable Census copy of those ages leaves the rate on the whole population, with its flag
    and a note naming the source left out; before #817 that rate was given, and it still is."""
    reg, eng = _aged(tmp_path)
    real = Engine.manifest

    def manifest(self: Engine, dataset_id: str) -> Any:
        if dataset_id == BAND:
            raise QueryRefused("no_snapshot", "No copy of toy_pop13 is loaded.")
        return real(self, dataset_id)

    monkeypatch.setattr(Engine, "manifest", manifest)
    out, mi = _michigan_rate(reg, eng)
    assert mi["population_source"] == "toy_pop" and mi["rate_per_100k"] is not None
    assert "the Census population of those ages couldn't be read just now for Michigan in 2023" in mi["flags"]
    assert any(BAND in n and "left out" in n for n in out["notes"])
    trend = analysis.get_trend(reg, eng, condition="legionellosis", location="Michigan", year_start=2021,
                               year_end=2023, fmt="json")  # fmt: skip
    assert "refused" not in trend and any("the fit uses the whole population" in n for n in trend["notes"])


def test_a_population_of_0_counts_as_none_loaded_in_get_rate_and_get_trend_alike(tmp_path: Path) -> None:
    reg, eng = _aged(tmp_path, {"Michigan": 0})
    _, mi = _michigan_rate(reg, eng)
    assert mi["population_source"] == "toy_pop" and mi["rate_per_100k"] is not None
    assert "no Census population of those ages is loaded for Michigan in 2023" in mi["flags"]
    trend = analysis.get_trend(reg, eng, condition="legionellosis", location="Michigan", year_start=2021,
                               year_end=2023, fmt="json")  # fmt: skip
    assert any("the fit uses the whole population" in n for n in trend["notes"])


@pytest.mark.parametrize("filters", ['["age > 13"]', '["age >= 15"]', '["age >= 13", "age <= 64"]', "[]"])
def test_a_population_series_ages_must_match_its_metrics_age_filter(tmp_path: Path, filters: str) -> None:
    """The band a population series declares and the SQL that reads it are written apart: a model whose metric
    doesn't bound one column to exactly those ages is refused, so 'aged 13 and over' never names another band."""
    contract, sem = _band_model(filters)
    with pytest.raises(Exception, match="doesn't bound one age column to exactly those ages"):
        _registry(tmp_path, {BAND: (contract, sem, [])}, with_weekly=False)


@pytest.mark.parametrize(
    ("band", "words"),
    [
        ((13, None), "people aged 13 and over"),
        ((13, 64), "people aged 13 to 64"),
        ((0, 4), "people aged under 5"),
    ],
)
def test_an_age_band_in_plain_words(band: tuple[int, int | None], words: str) -> None:
    assert AgeBand(min=band[0], max=band[1]).words() == words
