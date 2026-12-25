"""#805: the analysis tools carry the caveats about the condition they answer for (#763), end to end through each
tool and each of its call sites: get_rate, compare_rates (two places, two years), get_trend, age_adjust and
check_signal, from counts and on a publisher's own rates (published.py). An answer about one condition never
carries another condition's caveats, even from the same source, and the general caveats still come, each once.

Synthetic records only (hard rule 5): the toy lakes of tests/test_analysis.py and tests/test_published_measures.py.
Every condition caveat is written into a catalog file and loaded, so the registry's cross-check sees each key.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from health_data_registry import analysis
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from tests import analysis_helpers as counts
from tests import published_measures_helpers as rates

LEGIONELLOSIS = "Toy legionellosis caveat: read the year-end figure, never a sum of weeks."
PERTUSSIS = "Toy pertussis caveat: never shown beside a legionellosis figure."
SALMONELLOSIS = "Toy salmonellosis caveat: the age groups follow the publisher's own bands."
FLU = "Toy FluSurv-NET caveat: rates cover the catchment counties only."
RSV = "Toy RSV-NET caveat: never shown beside a flu figure."


def _with_caveats(path: Path, by_condition: dict[str, list[str]]) -> None:
    entry = yaml.safe_load(path.read_text(encoding="utf-8"))
    path.write_text(yaml.safe_dump({**entry, "condition_caveats": by_condition}), encoding="utf-8")


@pytest.fixture(scope="module")
def toy(tmp_path_factory: pytest.TempPathFactory) -> tuple[Registry, Engine]:
    """The counts toy lake. toy_weekly answers a second condition (pertussis, over the same toy rows) so that a
    source a legionellosis answer reads has another condition's caveat to leave out."""
    tmp = tmp_path_factory.mktemp("condition_caveats")
    counts.build(tmp)
    root = tmp / "reg"
    semantic = root / "semantic" / "toy_weekly.yaml"
    model = yaml.safe_load(semantic.read_text(encoding="utf-8"))
    model["series"].append({**model["series"][0], "condition": "pertussis", "label": "Pertussis"})
    semantic.write_text(yaml.safe_dump(model), encoding="utf-8")
    _with_caveats(
        root / "catalog" / "toy_weekly.yaml", {"legionellosis": [LEGIONELLOSIS], "pertussis": [PERTUSSIS]}
    )
    _with_caveats(root / "catalog" / "toy_age.yaml", {"salmonellosis": [SALMONELLOSIS]})
    reg = load_registry(root)
    return reg, Engine(registry=reg, lake=tmp / "lake")


def _notes(out: Any) -> list[str]:
    """The notes of an answer with rows, as JSON (a dict) or as the Result published.py's tools return."""
    assert not isinstance(out, str), out  # a plain-words refusal: show it
    rows, notes = (out.get("rows"), out.get("notes")) if isinstance(out, dict) else (out.rows, out.notes)
    assert rows, out
    return list(notes)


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
        said = " ".join(_notes(out))
        assert f"toy_weekly: {LEGIONELLOSIS}" in said, said
        assert PERTUSSIS not in said, said  # the same source's other condition
        assert SALMONELLOSIS not in said, said  # another source's condition
    said = " ".join(
        _notes(
            analysis.age_adjust(
                reg, eng, condition="salmonellosis", location="Michigan", year=2023, fmt="json"
            )
        )
    )
    assert f"toy_age: {SALMONELLOSIS}" in said and LEGIONELLOSIS not in said, said


@pytest.fixture(scope="module")
def flu(tmp_path_factory: pytest.TempPathFactory) -> tuple[Registry, Engine, str]:
    """The publisher's-rates toy lake (RespNET), from a copy of the repo whose RespNET catalog entry files a caveat
    under each of its two conditions, and its first general caveat under FluSurv-NET too."""
    tmp = tmp_path_factory.mktemp("condition_caveats_flu")
    root = tmp / "repo"
    for d in ("catalog", "contracts", "semantic", "control_plane", "transform"):
        shutil.copytree(rates.ROOT / d, root / d)
    path = root / "catalog" / f"{rates.RESP}.yaml"
    general = yaml.safe_load(path.read_text(encoding="utf-8"))["caveats"][0]
    _with_caveats(path, {"FluSurv-NET": [FLU, general], "RSV-NET": [RSV]})
    reg = load_registry(root)
    (tmp / "lake").mkdir()
    rates._lake(tmp, reg, rates.RESP, "https://data.cdc.gov/resource/kvib-3txy.json", rates.RESP_RECORDS)
    return reg, Engine(registry=reg, lake=tmp / "lake", hub=None, fetch_at_run_time=False), general


def test_published_rate_answers_carry_their_conditions_caveats(flu: tuple[Registry, Engine, str]) -> None:
    reg, eng, general = flu
    c, place = "FluSurv-NET", "Overall"
    answers = [
        analysis.get_rate(reg, eng, condition=c, year=2025, locations=[place], fmt="json"),
        analysis.compare_rates(reg, eng, condition=c, location=place, year=2025, other_year=2024, fmt="json"),
        analysis.compare_rates(
            reg, eng, condition=c, location=place, year=2025, other_location="Georgia", fmt="json"
        ),
        analysis.get_trend(reg, eng, condition=c, location=place, weeks=4, fmt="json"),
        analysis.age_adjust(reg, eng, condition=c, location=place, year=2025, fmt="json"),
        analysis.check_signal(reg, eng, condition=c, location=place, year=2026, week=46, fmt="json"),
    ]
    for out in answers:
        notes = _notes(out)
        said = " ".join(notes)
        assert f"{rates.RESP}: {FLU}" in said, said
        assert RSV not in said, said  # a flu answer never carries the RSV caveat
        # A caveat filed both as general and under the condition is said once (#792's said=general).
        assert notes.count(f"{rates.RESP}: {general}") == 1, notes
