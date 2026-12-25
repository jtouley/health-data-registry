"""Routing and answers from the 4 Dec 2026 go-live baselines: the GBD hand-off, deaths and vaccination coverage
questions, the nearest place a source reports, and declines that check the whole catalog."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import coverage, tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from tests.conftest import CATALOG, write_registry

NO_CAUSE = "GBD 2023 has no cause for this toy condition (checked with lookup_term, synthetic)"


@pytest.fixture
def registry(tmp_path: Path) -> Registry:
    """The toy registry with syphilis unmapped to GBD, and the reason recorded in its catalog entry."""
    catalog = CATALOG.replace("    - {condition: syphilis, cause: Syphilis}\n", "").replace(
        "  location_column: reporting_area\n",
        f'  location_column: reporting_area\n  no_cause: "{NO_CAUSE}"\n',
    )
    assert "no_cause" in catalog and "cause: Syphilis" not in catalog
    return load_registry(write_registry(tmp_path / "reg", catalog=catalog))


def _json(out: Any) -> dict[str, Any]:
    assert isinstance(out, dict), out
    return out


def _rows(out: dict[str, Any]) -> dict[str, tuple[str, str]]:
    return {r[0]: (r[1], r[2]) for r in out["rows"]}


# ------------------------------------------------------------------------------------- get_aligned_with_gbd


def test_aligned_shows_the_observed_rows_when_gbd_has_no_cause(registry: Registry, lake: Path) -> None:
    eng = Engine(registry=registry, lake=lake)
    out = _json(tools.get_aligned_with_gbd(registry, eng, condition="syphilis", fmt="json"))
    rows = [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]
    rows = [r for r in rows if r["condition"] == "Syphilis"]
    assert rows, out  # the observed rows are never dropped for want of a GBD cause
    # no GBD cause and no made-up call
    assert all(r["gbd_cause"] == "" and r["suggested_gbd_call"] == "" for r in rows)
    assert all(r["gbd_relationship"] == "context_only" and r["gbd_reasons"] == "no_gbd_cause" for r in rows)
    assert any(f"has no GBD cause here ({NO_CAUSE})" in n for n in out["notes"])


# ------------------------------------------------------------------------------------- suggest_datasets


def test_vaccination_coverage_reaches_the_coverage_sources(catalogue: Registry) -> None:
    got = _rows(_json(tools.suggest_datasets(catalogue, "vaccination coverage in Michigan", fmt="json")))
    assert got["cdc_covid_adult_coverage"][0] != "no", got["cdc_covid_adult_coverage"]
    assert "answers only a question that asks about" not in got["cdc_covid_adult_coverage"][1]


def test_a_deaths_question_hands_off_first_and_says_which_sources_hold_no_deaths(catalogue: Registry) -> None:
    out = _json(
        tools.suggest_datasets(catalogue, "How many people died of RSV in the US in 2023?", fmt="json")
    )
    got = _rows(out)
    assert got["nchs_resp_deaths_pct"][0] != "no", got["nchs_resp_deaths_pct"]  # "died" asks for deaths
    assert "not deaths" in got["cdc_respnet"][1]  # RSV hospitalisation rates, never deaths
    assert out["notes"][0].startswith("Modelled deaths come from the Global Burden of Disease study")
    assert out["notes"][1].startswith("This registry holds observed figures only; for this condition:")
    assert "nchs_resp_deaths_pct" in out["notes"][1]
    assert out["outside_registry"] and "get_" in out["outside_registry"][0]


def test_a_burden_question_with_no_gbd_cause_says_so_and_makes_up_no_call(catalogue: Registry) -> None:
    out = _json(tools.suggest_datasets(catalogue, "DALYs from Lyme disease in Connecticut", fmt="json"))
    assert out["notes"][0].startswith("DALYs come from the Global Burden of Disease study")
    assert "there is no IHME call to run" in out["notes"][0]
    [why] = out["outside_registry"]
    assert "GBD 2023 has no Lyme disease cause" in why and "get_cause_burden" not in why
    assert "cdc_lyme_county" in out["notes"][1]  # what this registry does hold: the observed case counts


def test_a_city_names_the_nearest_place_a_source_reports() -> None:
    cov = coverage.Coverage(frozenset({"US-26"}), "Michigan", frozenset({"measles"}), 2020, None)
    assert tools._nearest_held(cov, ["US-26163/detroit"]) == "; the nearest place it reports is Michigan"
    assert tools._nearest_held(cov, ["US-39"]) == ""  # Ohio: nothing it reports holds it


# ------------------------------------------------------------------------------------- declines


def test_a_source_id_decline_names_the_sources_that_do_report_it(catalogue: Registry, tmp_path: Path) -> None:
    out = _json(
        tools.get_series(
            catalogue,
            Engine(registry=catalogue, lake=tmp_path),
            condition="Lyme disease",
            source_id="cdc_respnet",
            fmt="json",
        )
    )
    assert out["refused"] == "unknown_condition"
    assert any("cdc_lyme_county" in x for x in out["served_elsewhere"])
    assert (
        out["next_step"]
        == "Ask again without source_id to get the other sources that report it, listed below."
    )


def test_a_figure_other_sources_hold_is_never_called_a_gap(catalogue: Registry) -> None:
    ask: dict[str, Any] = {
        "condition": "COVID-19", "source_id": "detroit_dhd_covid_archive_daily", "locations": ["Detroit"],
        "measure": "deaths", "year_start": 2021, "year_end": 2021, "sex": None, "age_group": None,
        "race_ethnicity": None,
    }  # fmt: skip
    held = tools._gap_or_held(catalogue, ask, "these are not deaths")
    assert len(held) == 1 and "nchs_covid_deaths_age_state" in held[0] and tools.GAP_NOTE not in held
    # The figure itself, read from another source, needs neither note.
    assert tools._gap_or_held(catalogue, ask, "these come from another source, X") == []
    # Nothing here has it: a possible gap, with where to check, and no claim about publishing.
    assert tools._gap_or_held(catalogue, {**ask, "condition": "RSV", "measure": "deaths"}, "x") == [
        tools.GAP_NOTE
    ]
    assert "find_unloaded_data" in tools.GAP_NOTE and "PubMed" in tools.GAP_NOTE


def test_the_nearest_asks_try_the_place_and_state_before_loosening_the_question(catalogue: Registry) -> None:
    ask: dict[str, Any] = {
        "condition": "COVID-19", "source_id": "detroit_dhd_covid_archive_daily", "locations": ["Detroit"],
        "measure": "deaths", "year_start": 2021, "year_end": 2022, "sex": None, "age_group": None,
        "race_ethnicity": None,
    }  # fmt: skip
    asked = list(tools._nearest_asks(catalogue, ask))
    assert asked[0][1]["locations"] == ["Michigan"] and asked[0][1]["source_id"] == ask["source_id"]
    assert asked[-2][1]["measure"] is None and asked[-1][1]["year_start"] is None
    assert len({a["source_id"] for _, a in asked}) <= 1 + tools._OTHER_SOURCES_TRIED


def test_a_bare_gate_word_hint_names_the_series_own_condition(catalogue: Registry) -> None:
    # "vaccination" alone is answered (test_covers_ages); "coverage" alone could be of anything, so it gets hints.
    hints = tools.gated_hints(catalogue, "coverage")
    assert hints and not any("'coverage coverage'" in h for h in hints)
