"""What the server suggests asking is asked back: names in a decline, coverage words, pointers (#1373)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from health_data_registry import tools
from health_data_registry.query import Engine
from tests.fixture_lake_helpers import registry


def _reads(words: str) -> set[tuple[str, str]]:
    """What get_series, or age_adjust or check_signal, would read for these words."""
    reg = registry().served()
    found = list(tools._series_asked(reg, words, {}, None, None)[0])
    for kind in ("age", "weekly"):
        found += tools.series_for(reg, words, kind=kind)
    return {(d.id, s.label) for d, s in found}


def _offered(tmp_path: Path, condition: str) -> list[str]:
    engine = Engine(registry=registry().served(), lake=tmp_path, hub=None, fetch_at_run_time=False)
    out = tools.get_series(engine.registry, engine, condition=condition, fmt="json")
    assert isinstance(out, dict) and out["refused"] == "unknown_condition"
    return list(out.get("nearest_served", []))


@pytest.mark.parametrize(
    "name", ["WIC 4313314 series", "1+ MenB", "Zoster (Shingles)", "\u22651 Dose MenACWY", "CLABSI"]
)
def test_a_decline_never_offers_a_bare_name_it_would_decline(tmp_path: Path, name: str) -> None:
    offered = _offered(tmp_path, name)
    assert name not in offered
    assert [
        x for x in offered if x in tools._all_labels(registry().served()).values() and not _reads(x)
    ] == []


def test_a_publishers_markup_is_never_offered(tmp_path: Path) -> None:
    offered = _offered(tmp_path, "salmonella outbreak thing")
    assert "Salmonella" in offered and not [x for x in offered if "<" in x]
    reg = registry().served()
    assert not [x for x in tools._all_labels(reg).values() if "<" in x and re.search(r"</?[a-z]+>", x)]
    assert not [x for x in _offered(tmp_path, "Salmonela") if "<" in x]


@pytest.mark.parametrize(
    "source",
    [
        "cdc_hcp_flu_vax_coverage",
        "cdc_iis_flu_doses",
        "cdc_nursing_home_vax_coverage",
        "cdc_vsd_pregnancy_flu_vax",
    ],
)
def test_the_coverage_words_for_a_source_reach_that_source(source: str) -> None:
    reg = registry().served()
    ds = reg.get(source)
    said = {w for s in ds.semantic.series for w in tools.norm_label(s.condition).split()}
    line = tools._coverage_ask(reg, ds, said)
    asks = re.findall(r"'([^']*)'", line.partition(": it holds ")[0])
    assert asks and all(source in {sid for sid, _ in _reads(a)} for a in asks)


@pytest.mark.parametrize("asked", ["death", "HIV", "COVID-19"])
def test_each_pointer_reads_what_it_promises_in_the_tool_it_names(asked: str) -> None:
    reg = registry().served()
    lines = tools.gated_hints(reg, asked)
    assert lines
    for line in lines:
        m = re.search(r" \((\w+), a \w+\)(?: and \d+ more)?: ask (age_adjust )?for '(.*)' to see", line)
        assert m, line
        source, by_age, ask = m[1], m[2], m[3]
        found = tools.series_for(reg, ask, kind="age" if by_age else "plain")
        assert source in {d.id for d, _ in found}, line


def test_a_publishers_indicator_code_is_never_the_words_to_ask(tmp_path: Path) -> None:
    reg = registry().served()
    engine = Engine(registry=reg, lake=tmp_path, hub=None, fetch_at_run_time=False)
    coded = [d for d in reg if any(tools._is_code(s.condition) for s in d.semantic.series)]
    assert coded
    for ds in coded:
        text = str(tools.describe_dataset(reg, ds.id, engine=engine))
        asks = re.findall(r"- condition='(.*?)'", text)
        assert asks and not [a for a in asks if tools._is_code(a)], ds.id
        assert all(ds.id in {sid for sid, _ in _reads(a)} for a in asks), ds.id


@pytest.mark.parametrize("said", ["coverage", "vaccination coverage", "immunization", "vaccine"])
def test_the_declared_alias_mmr_reaches_the_district_sources(said: str) -> None:
    reached = {sid for sid, _ in _reads(f"MMR {said}")}
    assert {"mdhhs_senate_district_immunization", "mdhhs_house_district_immunization"} <= reached


def test_mmr_alone_reaches_no_district_figure() -> None:
    assert not {sid for sid, _ in _reads("MMR")} & {"mdhhs_senate_district_immunization"}
