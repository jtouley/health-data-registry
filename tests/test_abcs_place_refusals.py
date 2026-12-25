"""The ABCs count series' one figure may be for the surveillance areas or CDC's national estimate (#683), so a
question for the United States or a state is answered in one sentence that never contradicts itself (#747)."""

from __future__ import annotations

from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from health_data_registry import analysis, published, tools
from health_data_registry.query import Engine, QueryRefused
from health_data_registry.registry import Registry, Series, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests import source_cdc_abcs_group_a_strep_helpers as gas
from tests import source_cdc_abcs_meningococcal_helpers as imd
from tests import source_cdc_abcs_pneumococcal_helpers as ipd
from tests.conftest import raw_fetch
from tests.fixture_lake_helpers import without_confirmed_years

ROOT = Path(__file__).resolve().parents[1]
SOURCES = {ipd: "en3s-hzsr", gas: "9y49-tura", imd: "8bda-nhxv"}


def _place(mod: ModuleType, measure: str = "cases") -> str:
    """The count series' place in words: group A's 2020 case count differs from CDC's report, so its cases start in
    2021."""
    years = "2021 to 2024" if mod is gas and measure == "cases" else "2020 to 2024"
    return (
        "the ABCs surveillance areas or the United States "
        f"(CDC's reports call the {years} figures national estimates; for other years it does not say which)"
    )


def _engine(tmp_path: Path, mod: ModuleType) -> tuple[Registry, Engine]:
    reg = load_registry(ROOT)
    # These tests are of a place no year is confirmed for; the years CDC does call national estimates
    # (place_confirmed_years) are in test_abcs_national_estimates.py.
    without_confirmed_years(reg, mod.DS)
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "r.ndjson"
    write_ndjson(f, mod.RECORDS)
    url = f"https://data.cdc.gov/resource/{SOURCES[mod]}.json"
    build_snapshot(lake, reg.get(mod.DS), [raw_fetch(url, mod.RECORDS)], [f])
    return reg, Engine(registry=reg, lake=lake)


def _refusal(out: Any) -> str:
    assert isinstance(out, dict) and out.get("refused") == "no_place_breakdown", out
    return str(out["message"])


WHOLE = "is served here only as one figure for the publisher's whole area, not by place, so "
UNSAID = "since the publisher does not say that it is."


@pytest.mark.parametrize("mod", list(SOURCES), ids=lambda m: m.DS)
@pytest.mark.parametrize("measure", ["cases", "deaths"])
def test_a_united_states_question_is_never_told_nothing_is_shown_for_the_united_states(
    tmp_path: Path, mod: ModuleType, measure: str
) -> None:
    reg, eng = _engine(tmp_path, mod)
    out = tools.get_series(
        reg,
        eng,
        condition=mod.BUG,
        measure=measure,
        locations=["United States"],
        source_id=mod.DS,
        fmt="json",
    )
    text = _refusal(out)
    assert f"{WHOLE}it is not shown as the figure for the United States, {UNSAID}" in text, text
    assert "not for United States" not in text and "nothing is shown for United States" not in text, text
    # The series it points to names both places once, in its own words.
    assert isinstance(out, dict)
    assert any(_place(mod, measure) in n for n in out["nearest_served"]), out["nearest_served"]


@pytest.mark.parametrize("mod", list(SOURCES), ids=lambda m: m.DS)
def test_a_state_and_the_nation_asked_together_read_as_one_sentence(tmp_path: Path, mod: ModuleType) -> None:
    reg, eng = _engine(tmp_path, mod)
    text = _refusal(
        tools.get_series(
            reg,
            eng,
            condition=mod.BUG,
            measure="cases",
            locations=["Michigan", "US"],
            source_id=mod.DS,
            fmt="json",
        )
    )
    assert (
        f"{WHOLE}nothing is shown for Michigan, and it is not shown as the figure for the United States, {UNSAID}"
        in text
    ), text


@pytest.mark.parametrize("mod", list(SOURCES), ids=lambda m: m.DS)
def test_with_no_measure_the_rate_known_not_to_be_the_nations_keeps_nothing_is_shown(
    tmp_path: Path, mod: ModuleType
) -> None:
    """With no measure the surveillance-area rate (not the United States, its coverage says) is matched beside the
    counts, so the answer never says the publisher doesn't say which (review of #770)."""
    reg, eng = _engine(tmp_path, mod)
    out = tools.get_series(
        reg, eng, condition=mod.BUG, locations=["United States"], source_id=mod.DS, fmt="json"
    )
    # One figure for the whole catchment is never shown as the nation's: a decline that names it, no rows (#424).
    assert isinstance(out, dict) and "rows" not in out
    text = _refusal(out)
    assert text.endswith(f"{WHOLE}nothing is shown for the United States."), text
    assert "does not say" not in text, text


@pytest.mark.parametrize("mod", list(SOURCES), ids=lambda m: m.DS)
def test_a_state_question_is_still_told_nothing_is_shown_for_it(tmp_path: Path, mod: ModuleType) -> None:
    reg, eng = _engine(tmp_path, mod)
    text = _refusal(
        tools.get_series(
            reg, eng, condition=mod.BUG, measure="cases", locations=["Michigan"], source_id=mod.DS, fmt="json"
        )
    )
    assert text.endswith(f"{WHOLE}nothing is shown for Michigan."), text


@pytest.mark.parametrize("mod", list(SOURCES), ids=lambda m: m.DS)
@pytest.mark.parametrize(
    ("asked", "said"),
    [
        (["United States"], f"so it is not shown as the figure for the United States, {UNSAID} Ask again without places to see the figure as the publisher gives it."),
        (["Michigan"], "so nothing is shown for Michigan."),
        (["Michigan", "United States"], f"so nothing is shown for Michigan, and it is not shown as the figure for the United States, {UNSAID} Ask again without places to see the combined figures"),
        (["Michigan", "Ohio", "US", "United States"], f"so nothing is shown for Michigan or Ohio, and it is not shown as the figure for the United States, {UNSAID}"),
    ],
)  # fmt: skip
def test_one_count_series_refusal_never_says_not_for_the_united_states(
    tmp_path: Path, mod: ModuleType, asked: list[str], said: str
) -> None:
    reg, eng = _engine(tmp_path, mod)
    ds = reg.get(mod.DS)
    for s in (s for s in ds.semantic.series if s.place_unconfirmed):
        with pytest.raises(QueryRefused) as e:
            tools.series_rows(eng, ds, s, asked, None, None)
        assert f"is one figure for {_place(mod, s.measure)}, {said}" in str(e.value), e.value
        assert "not for United States" not in str(e.value)


@pytest.mark.parametrize("mod", list(SOURCES), ids=lambda m: m.DS)
def test_no_count_label_repeats_what_its_place_says(mod: ModuleType) -> None:
    reg = load_registry(ROOT)
    series = [s for s in reg.get(mod.DS).semantic.series if s.place_unconfirmed]
    assert {s.measure for s in series} == {"cases", "deaths"}
    for s in series:
        assert s.place_coverage == _place(mod, s.measure) and s.place_unconfirmed == ["United States"]
        assert "not stated" not in s.label and "US estimate" not in s.label, s.label


def test_the_nation_note_says_only_that_the_figure_is_not_used_as_the_nations() -> None:
    reg = load_registry(ROOT)
    ds = reg.get(ipd.DS)
    s = next(s for s in ds.semantic.series if s.measure == "cases")
    (note,) = analysis._whole_area_notes(
        [(ds, s.model_copy(update={"place_confirmed_years": None}))], ["United States"]
    )
    assert (
        f"is published as one figure for {_place(ipd)}, so it is not used as the figure for the United States, {UNSAID}"
        in note
    )
    assert "doesn't yet treat as" not in note


def test_place_unconfirmed_needs_a_one_figure_series_and_real_places() -> None:
    base: dict[str, Any] = {
        "condition": "x", "label": "x", "metric": "m", "measure": "cases", "time_dimension": "year",
        "place_coverage": _place(ipd),
    }  # fmt: skip
    assert Series(**base, place_unconfirmed=["United States"]).place_unconfirmed == ["United States"]
    with pytest.raises(ValueError, match="geo can't read"):
        Series(**base, place_unconfirmed=["Atlantis"])
    with pytest.raises(ValueError, match="no location_dimension"):
        Series(**{**base, "location_dimension": "state"}, place_unconfirmed=["United States"])
    with pytest.raises(ValueError, match="no location_dimension"):
        Series(**{**base, "place_coverage": None}, place_unconfirmed=["United States"])
    with pytest.raises(ValueError, match="doesn't mention"):
        Series(
            **{**base, "place_coverage": "the ABCs surveillance areas"}, place_unconfirmed=["United States"]
        )


def test_a_published_rate_with_an_unconfirmed_place_says_it_is_not_shown_as_that_places(
    tmp_path: Path,
) -> None:
    """published.read (get_rate, compare_rates, get_trend on a publisher's own figures) words it the same way, for
    any one-figure series that declares the place; a place it doesn't declare is still told 'not for' it."""
    reg, eng = _engine(tmp_path, ipd)
    ds = reg.get(ipd.DS)
    rate = next(s for s in ds.semantic.series if s.measure == "rate")
    s = rate.model_copy(update={"place_unconfirmed": ["United States"]})
    points, why = published.read(eng, ds, s, ["United States", "Michigan"], None, None)
    assert points == []
    assert why == [
        f"United States ({ipd.DS} gives one figure for {s.place_coverage}, so it is not shown as the figure for "
        f"the United States, {UNSAID[:-1]})",
        f"Michigan ({ipd.DS} gives one figure for {s.place_coverage}, not for Michigan)",
    ]
