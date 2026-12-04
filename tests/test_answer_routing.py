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


@pytest.fixture(scope="module")
def real() -> Registry:
    return load_registry()


def _json(out: Any) -> dict[str, Any]:
    assert isinstance(out, dict), out
    return out


def _rows(out: dict[str, Any]) -> dict[str, tuple[str, str]]:
    return {r[0]: (r[1], r[2]) for r in out["rows"]}


class _Unserved:
    """An engine stand-in that serves every source but the ones named."""

    def __init__(self, gone: set[str]) -> None:
        self.gone = gone
        self.manifests: dict[str, Any] = {}

    def connect(self) -> None:
        return None

    def not_served_reason(self, dataset_id: str) -> str | None:
        return (
            "isn't served by this server (it isn't in the open data release this server reads)"
            if (dataset_id in self.gone)
            else None
        )


# ------------------------------------------------------------------------------------- get_aligned_with_gbd


def test_aligned_shows_the_observed_rows_when_gbd_has_no_cause(registry: Registry, lake: Path) -> None:
    eng = Engine(registry=registry, lake=lake)
    out = _json(tools.get_aligned_with_gbd(registry, eng, condition="syphilis", fmt="json"))
    rows = [r for r in out["rows"] if r[4] == "Syphilis"]
    assert rows, out  # the observed rows are never dropped for want of a GBD cause
    assert all(r[15] == "" and r[17] == "" for r in rows)  # no GBD cause and no made-up call
    assert any(f"has no GBD cause here ({NO_CAUSE})" in n for n in out["notes"])


# ------------------------------------------------------------------------------------- suggest_datasets


def test_vaccination_coverage_reaches_the_coverage_sources(real: Registry) -> None:
    got = _rows(_json(tools.suggest_datasets(real, "vaccination coverage in Michigan", fmt="json")))
    assert got["cdc_covid_adult_coverage"][0] != "no", got["cdc_covid_adult_coverage"]
    assert "answers only a question that asks about" not in got["cdc_covid_adult_coverage"][1]


def test_a_deaths_question_hands_off_first_and_says_which_sources_hold_no_deaths(real: Registry) -> None:
    out = _json(tools.suggest_datasets(real, "How many people died of RSV in the US in 2023?", fmt="json"))
    got = _rows(out)
    assert got["nchs_resp_deaths_pct"][0] != "no", got["nchs_resp_deaths_pct"]  # "died" asks for deaths
    assert "not deaths" in got["cdc_respnet"][1]  # RSV hospitalisation rates, never deaths
    assert out["notes"][0].startswith(
        "Next step: Modelled deaths come from the Global Burden of Disease study"
    )
    assert out["notes"][1].startswith("This registry holds observed figures only; for this condition:")
    assert "nchs_resp_deaths_pct" in out["notes"][1]
    assert out["outside_registry"] and "get_" in out["outside_registry"][0]


def test_a_burden_question_with_no_gbd_cause_says_so_and_makes_up_no_call(real: Registry) -> None:
    out = _json(tools.suggest_datasets(real, "DALYs from Lyme disease in Connecticut", fmt="json"))
    assert out["notes"][0].startswith("Next step: DALYs come from the Global Burden of Disease study")
    assert "there is no IHME call to run" in out["notes"][0]
    [why] = out["outside_registry"]
    assert "GBD 2023 has no Lyme disease cause" in why and "get_cause_burden" not in why
    assert "cdc_lyme_county" in out["notes"][1]  # what this registry does hold: the observed case counts


def test_a_city_names_the_nearest_place_a_source_reports() -> None:
    cov = coverage.Coverage(frozenset({"US-26"}), "Michigan", frozenset({"measles"}), 2020, None)
    assert tools._nearest_held(cov, ["US-26163/detroit"]) == "; the nearest place it reports is Michigan"
    assert tools._nearest_held(cov, ["US-39"]) == ""  # Ohio: nothing it reports holds it


# ------------------------------------------------------------------------------------- declines


def test_a_source_id_decline_names_the_sources_that_do_report_it(real: Registry) -> None:
    eng: Any = _Unserved(set())
    out = _json(tools.unknown_condition(real, "Lyme disease", "json", source_id="cdc_respnet", engine=eng))
    assert out["refused"] == "unknown_condition"
    assert any("cdc_lyme_county" in x for x in out["served_elsewhere"])
    assert out["next_step"] == "Ask again without source_id to get the sources listed in served_elsewhere."


def test_a_bare_gate_word_hint_names_the_series_own_condition(real: Registry) -> None:
    hints = tools.gated_hints(real, "vaccination")
    assert hints and not any("'vaccination vaccination'" in h for h in hints)


# ------------------------------------------------------------------------------------- 4 Dec, NSSP and HepTracker


def test_a_decline_never_names_a_source_this_server_cant_read(real: Registry) -> None:
    eng: Any = _Unserved({"cdc_lyme_county"})
    lines = ["Lyme disease cases (cdc_lyme_county)", "Lyme disease cases (cdc_lyme_county_2008_2021)"]
    assert tools.served_only(real, eng, lines) == ["Lyme disease cases (cdc_lyme_county_2008_2021)"]
    assert tools.served_only(real, None, lines) == lines  # no engine: nothing is known to be unserved


def test_search_matches_a_state_against_declared_places_not_words(real: Registry) -> None:
    out = _json(tools.search_datasets(real, topic="hepatitis Michigan", limit=20, fmt="json"))
    ids = [r[0] for r in out["rows"]]
    assert "cdc_heptracker" in ids  # "Michigan" is a place, never a word its title must hold
    why = {r[0]: r[5] for r in out["rows"]}
    assert "doesn't declare its places yet, so not whether it covers Michigan" in why["cdc_heptracker"]


def test_search_and_suggest_rank_a_source_missing_from_the_release_last(real: Registry) -> None:
    eng: Any = _Unserved({"cdc_heptracker"})
    out = _json(tools.search_datasets(real, topic="hepatitis", limit=20, engine=eng, fmt="json"))
    assert out["rows"][-1][0] == "cdc_heptracker" and "unavailable here" in out["rows"][-1][5]
    sug = _json(tools.suggest_datasets(real, "hepatitis A in Ohio", engine=eng, fmt="json"))
    assert sug["rows"][-1][0] == "cdc_heptracker" and "isn't served by this server" in sug["rows"][-1][2]


def test_what_it_supports_is_never_cut(real: Registry) -> None:
    out = _json(tools.suggest_datasets(real, "hepatitis B deaths in Ohio", fmt="json"))
    row = next(r for r in out["rows"] if r[0] == "cdc_heptracker")
    assert row[3].count(";") + 1 >= len(real.get("cdc_heptracker").semantic.series)


def test_a_burden_question_names_the_nearest_observed_series_and_its_call(real: Registry) -> None:
    out = _json(tools.suggest_datasets(real, "DALYs from Lyme disease in Connecticut", fmt="json"))
    assert "The nearest observed series:" in out["notes"][1] and "get_series(condition=" in out["notes"][1]
