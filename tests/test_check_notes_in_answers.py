"""Every answer that works from a source's figures says which of that copy's data checks failed or warned, in the
words that fit the answer (ADR 0018). The analysis tools once showed the figures without them.

Synthetic sources and rows only (hard rule 5).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, revisions, tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from tests import analysis_helpers, published_measures_helpers
from tests.compare_publications_helpers import _cauris_2023

# The analysis tools, read from the module, so a new one can't be left out of the tests below.
ANALYSIS_TOOLS = sorted(
    name
    for name, f in vars(analysis).items()
    if hasattr(f, "__wrapped__") and f.__module__ == analysis.__name__
)
MICHIGAN = {"condition": "legionellosis", "location": "Michigan"}
# One question per analysis tool, and the made-up sources whose figures answer it.
ASKS: dict[str, tuple[dict[str, Any], tuple[str, ...]]] = {
    "get_rate": (
        {"condition": "legionellosis", "locations": ["Michigan"], "year": 2023},
        ("toy_weekly", "toy_pop"),
    ),
    "compare_rates": ({**MICHIGAN, "year": 2023, "other_location": "Ohio"}, ("toy_weekly", "toy_pop")),
    "get_trend": ({**MICHIGAN, "year_start": 2018, "year_end": 2023}, ("toy_weekly", "toy_pop")),
    "age_adjust": ({"condition": "salmonellosis", "location": "Michigan", "year": 2023}, ("toy_age",)),
    "check_signal": ({**MICHIGAN, "year": 2024, "week": 20}, ("toy_weekly",)),
}
FAILED = "A data check on this source failed: Made-up failing check of {}"
WARNED = "A data check on this source gave a warning: Made-up warning check of {}"
AS_RELEASED = "shown as the publisher released them"  # true of get_series, never of a figure worked out here


def _rules(ds: str, *, broken: bool) -> str:
    """One error rule and one warn rule on a toy contract; `broken` makes both find something."""
    bound = 0 if broken else 10**9
    return "    quality:\n" + "".join(
        f"      - {{id: {rid}, type: sql, dimension: accuracy, severity: {severity}, mustBeLessOrEqualTo: {bound}, "
        f'query: "SELECT COUNT(*) FROM {{object}}", description: Made-up {what} check of {ds}.}}\n'
        for rid, severity, what in (("toy_failing", "error", "failing"), ("toy_warning", "warn", "warning"))
    )


def _built(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, broken: bool) -> tuple[Registry, Engine]:
    for attr, ds in (
        ("CASES_CONTRACT", "toy_weekly"),
        ("POP_CONTRACT", "toy_pop"),
        ("AGE_CONTRACT", "toy_age"),
    ):
        text = getattr(analysis_helpers, attr)
        head = f"  - name: {ds}\n"
        assert head in text
        monkeypatch.setattr(analysis_helpers, attr, text.replace(head, head + _rules(ds, broken=broken)))
    return analysis_helpers.build(tmp_path)


def _notes(out: Any) -> list[str]:
    assert isinstance(out, dict) and out.get("rows"), out
    return [str(n) for n in out["notes"]]


def _said(notes: list[str], ds: str, start: str) -> int:
    return sum(n.startswith(f"{ds}: {start.format(ds)}") for n in notes)


def test_every_analysis_tool_has_a_question() -> None:
    assert set(ASKS) == set(ANALYSIS_TOOLS) and ANALYSIS_TOOLS


@pytest.mark.parametrize("tool", ANALYSIS_TOOLS)
def test_an_analysis_answer_says_each_sources_failed_and_warning_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    reg, engine = _built(tmp_path, monkeypatch, broken=True)
    ask, sources = ASKS[tool]
    notes = _notes(getattr(analysis, tool)(reg, engine, fmt="json", **ask))
    for ds in sources:  # a population source too, each with its own checks, said once
        assert (_said(notes, ds, FAILED), _said(notes, ds, WARNED)) == (1, 1), (ds, notes)
    said = [n for n in notes if "A data check on this source" in n]
    assert len(said) == 2 * len(sources), said  # and none of a source the answer didn't read
    assert all("The publisher's figures were used as released" in n for n in said), said
    assert not any(AS_RELEASED in n for n in notes), notes


def test_nothing_is_said_of_checks_that_passed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg, engine = _built(tmp_path, monkeypatch, broken=False)
    for tool, (ask, _sources) in ASKS.items():
        assert "A data check" not in json.dumps(
            _notes(getattr(analysis, tool)(reg, engine, fmt="json", **ask))
        )


@pytest.mark.parametrize(
    ("tool", "ask"),
    [
        ("get_rate", {"locations": ["Overall"], "year": 2025}),
        ("compare_rates", {"location": "Overall", "year": 2025, "other_location": "Georgia"}),
        ("get_trend", {"location": "Overall", "year_start": 2020, "year_end": 2025}),
        ("check_signal", {"location": "Overall", "year": 2026, "week": 46}),
    ],
)
def test_a_publishers_own_rate_carries_its_copys_checks(
    tmp_path: Path, tool: str, ask: dict[str, Any]
) -> None:
    """The other way an analysis answers: from the rates a publisher prints. The made-up rows' estimate_type is not
    one the contract lists, so its own check warns."""
    ds = published_measures_helpers.RESP
    reg = load_registry(published_measures_helpers.ROOT)
    published_measures_helpers._lake(
        tmp_path,
        reg,
        ds,
        "https://data.cdc.gov/resource/kvib-3txy.json",
        published_measures_helpers.RESP_RECORDS,
    )
    engine = Engine(registry=reg, lake=tmp_path / "lake", hub=None, fetch_at_run_time=False)
    out = getattr(analysis, tool)(reg, engine, condition="FluSurv-NET", fmt="json", **ask)
    warned = [n for n in _notes(out) if n.startswith(f"{ds}: A data check") and "estimate_type" in n]
    assert len(warned) == 1 and AS_RELEASED not in warned[0], _notes(out)


def test_get_series_and_compare_publications_say_them_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "toy").mkdir()
    reg, engine = _built(tmp_path / "toy", monkeypatch, broken=True)
    series = _notes(
        tools.get_series(reg, engine, condition="legionellosis", locations=["Michigan"], fmt="json")
    )
    assert _said(series, "toy_weekly", FAILED) and _said(series, "toy_weekly", WARNED)
    assert any(AS_RELEASED in n for n in series)
    reg, engine = _cauris_2023(
        tmp_path, []
    )  # its made-up tables leave a column empty, which a check warns of
    out = revisions.compare_publications(
        reg, engine, condition="Candida auris, clinical", year=2023, fmt="json"
    )
    assert any(
        n.startswith("cdc_nndss_weekly: ") and "Answers that need it will be blank" in n for n in _notes(out)
    )
