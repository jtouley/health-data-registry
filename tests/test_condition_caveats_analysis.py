"""#805: the analysis tools carry the caveats about the condition they answer for (#763), end to end through each
tool and each of its call sites: get_rate, compare_rates (two places, two years), get_trend, age_adjust and
check_signal from counts, and the same tools on a publisher's own rates (published.py). An answer about one
condition never carries another condition's caveats.

Synthetic records only (hard rule 5): the toy lakes of tests/test_analysis.py and tests/test_published_measures.py.
"""

from __future__ import annotations

from typing import Any

import pytest
import yaml

from health_data_registry import analysis, published
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from tests import test_analysis as counts
from tests import test_published_measures as rates

LEGIONELLOSIS = "Toy legionellosis caveat: read the year-end figure, never a sum of weeks."
SALMONELLOSIS = "Toy salmonellosis caveat: the age groups follow the publisher's own bands."
FLU = "Toy FluSurv-NET caveat: rates cover the catchment counties only."
RSV = "Toy RSV-NET caveat: never shown beside a flu figure."


@pytest.fixture(scope="module")
def toy(tmp_path_factory: pytest.TempPathFactory) -> tuple[Registry, Engine]:
    """The counts toy lake, with each case source's caveats filed under the condition its series answers."""
    tmp = tmp_path_factory.mktemp("condition_caveats")
    counts.build(tmp)
    root = tmp / "reg"
    for ds, by_condition in (
        ("toy_weekly", {"legionellosis": [LEGIONELLOSIS]}),
        ("toy_age", {"salmonellosis": [SALMONELLOSIS]}),
    ):
        path = root / "catalog" / f"{ds}.yaml"
        entry = yaml.safe_load(path.read_text())
        path.write_text(yaml.safe_dump({**entry, "condition_caveats": by_condition}))
    reg = load_registry(root)
    return reg, Engine(registry=reg, lake=tmp / "lake")


def _notes(out: Any) -> str:
    """The notes of an answer with rows, as JSON (a dict) or as the Result published.py's tools return."""
    rows, notes = (out.get("rows"), out.get("notes")) if isinstance(out, dict) else (out.rows, out.notes)
    assert rows, out
    return " ".join(notes)


def test_count_answers_carry_their_conditions_caveats(toy: tuple[Registry, Engine]) -> None:
    reg, eng = toy
    legionellosis = [
        analysis.get_rate(reg, eng, condition="legionellosis", year=2023, fmt="json"),
        analysis.compare_rates(
            reg,
            eng,
            condition="legionellosis",
            location="Ohio",
            year=2023,
            other_location="Michigan",
            fmt="json",
        ),
        analysis.compare_rates(
            reg, eng, condition="legionellosis", location="Ohio", year=2023, other_year=2019, fmt="json"
        ),
        analysis.get_trend(reg, eng, condition="legionellosis", location="Michigan", fmt="json"),
        analysis.check_signal(
            reg, eng, condition="legionellosis", location="Michigan", year=2024, week=20, fmt="json"
        ),
    ]
    for out in legionellosis:
        said = _notes(out)
        assert f"toy_weekly: {LEGIONELLOSIS}" in said, said
        assert SALMONELLOSIS not in said  # another source's condition never comes with it
    said = _notes(
        analysis.age_adjust(reg, eng, condition="salmonellosis", location="Michigan", year=2023, fmt="json")
    )
    assert f"toy_age: {SALMONELLOSIS}" in said and LEGIONELLOSIS not in said, said


@pytest.fixture(scope="module")
def flu(tmp_path_factory: pytest.TempPathFactory) -> tuple[Registry, Engine]:
    """The publisher's-rates toy lake (RespNET), with a caveat filed under each of its two conditions."""
    tmp = tmp_path_factory.mktemp("condition_caveats_flu")
    (tmp / "lake").mkdir()
    reg = load_registry(rates.ROOT)
    rates._lake(tmp, reg, rates.RESP, "https://data.cdc.gov/resource/kvib-3txy.json", rates.RESP_RECORDS)
    eng = Engine(registry=reg, lake=tmp / "lake", hub=None, fetch_at_run_time=False)
    entry = reg.get(rates.RESP).entry
    object.__setattr__(entry, "condition_caveats", {"FluSurv-NET": [FLU], "RSV-NET": [RSV]})
    return reg, eng


def test_published_rate_answers_carry_their_conditions_caveats(flu: tuple[Registry, Engine]) -> None:
    reg, eng = flu
    answers = [
        published.get_rate(reg, eng, condition="FluSurv-NET", year=2025, locations=["Overall"], fmt="json"),
        analysis.compare_rates(
            reg, eng, condition="FluSurv-NET", location="Overall", year=2025, other_year=2024, fmt="json"
        ),
        analysis.get_trend(reg, eng, condition="FluSurv-NET", location="Overall", weeks=4, fmt="json"),
        analysis.check_signal(
            reg, eng, condition="FluSurv-NET", location="Overall", year=2026, week=46, fmt="json"
        ),
    ]
    for out in answers:
        said = _notes(out)
        assert f"{rates.RESP}: {FLU}" in said, said
        assert RSV not in said, said  # a flu answer never carries the RSV caveat
