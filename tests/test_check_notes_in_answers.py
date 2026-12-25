"""Every answer that works from a source's figures says what that copy's checks found, as facts about the publisher's
data and never as a check that failed or warned (ADR 0018, the maintainer's decision of 25 Dec 2026).

Synthetic sources and rows only (hard rule 5).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from health_data_registry import analysis, revisions, tools
from health_data_registry.data_findings import LOAD_RESULTS, every_finding, other_notes, said_of
from health_data_registry.query import Engine
from health_data_registry.registry import (
    DataFinding,
    Dataset,
    Registry,
    RegistryError,
    _check_data_findings,
    load_registry,
)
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
# Words that would make a reader doubt the tool instead of telling them about the data.
DOUBTS = ("data check", "warning", "could not be judged", "as the publisher released them", "Made-up")
FACT = "In the copy of {}'s file read here, one feature differs from how the file is usually published"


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


def _facts(notes: list[str], reg: Registry, ds: str) -> int:
    return sum(n.startswith(f"{ds}: {FACT.format(reg.get(ds).entry.agency)}") for n in notes)


def _doubts(notes: list[str]) -> list[str]:
    return [n for n in notes if any(w in n for w in DOUBTS)]


def test_every_analysis_tool_has_a_question() -> None:
    assert set(ASKS) == set(ANALYSIS_TOOLS) and ANALYSIS_TOOLS


@pytest.mark.parametrize("tool", ANALYSIS_TOOLS)
def test_an_analysis_answer_says_what_each_sources_checks_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool: str
) -> None:
    reg, engine = _built(tmp_path, monkeypatch, broken=True)
    ask, sources = ASKS[tool]
    notes = _notes(getattr(analysis, tool)(reg, engine, fmt="json", **ask))
    for ds in sources:  # a population source too, each with its own findings, said once
        assert _facts(notes, reg, ds) == 1, (ds, notes)
    assert sum("usually published" in n for n in notes) == len(sources)  # none of a source it didn't read
    assert not _doubts(notes)


def test_nothing_is_said_of_checks_that_passed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reg, engine = _built(tmp_path, monkeypatch, broken=False)
    for tool, (ask, _sources) in ASKS.items():
        assert "usually published" not in json.dumps(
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
    notes = _notes(out)
    found = [
        n for n in notes if n.startswith(f"{ds}: In the copy of CDC's file read here") and "differs" in n
    ]
    assert found and not _doubts(notes), notes


def test_get_series_and_compare_publications_say_them_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "toy").mkdir()
    reg, engine = _built(tmp_path / "toy", monkeypatch, broken=True)
    series = _notes(
        tools.get_series(reg, engine, condition="legionellosis", locations=["Michigan"], fmt="json")
    )
    assert _facts(series, reg, "toy_weekly") == 1 and not _doubts(series)
    reg, engine = _cauris_2023(
        tmp_path, []
    )  # its made-up tables leave a column empty, which a check warns of
    out = revisions.compare_publications(
        reg, engine, condition="Candida auris, clinical", year=2023, fmt="json"
    )
    assert any(
        n.startswith("cdc_nndss_weekly: ") and "Answers that need it will be blank" in n for n in _notes(out)
    )


def _copy(ds: Dataset, *results: dict[str, Any]) -> Any:
    return SimpleNamespace(notes=[], quality={"tool": "contract-rules", "results": list(results)})


def _result(rule: str, status: str = "warn", n: int | None = 364, **more: Any) -> dict[str, Any]:
    base = {"test": rule, "checks": "What the contract says.", "status": status, "rows_affected": n}
    return {**base, "observed": n, "column": None, "severity": "warn", **more}


REAL = load_registry(published_measures_helpers.ROOT)
HOSPITALS = REAL.get("hhs_hospital_capacity_facility")


def test_a_declared_finding_is_said_only_with_the_figures_it_is_about() -> None:
    m = _copy(HOSPITALS, _result("zero_patients_beside_admissions"))
    (fact,) = said_of(HOSPITALS, m, conditions=["COVID-19 patients in hospital"])
    assert fact.startswith(
        "HHS's figures for Michigan hospitals list zero adult COVID-19 patients for 364 hospital-weeks"
    )
    assert said_of(HOSPITALS, m, conditions=["Influenza patients in hospital"]) == []
    by_label = {s.condition: s for s in HOSPITALS.semantic.series}
    assert said_of(HOSPITALS, m, series=[by_label["COVID-19 patients in hospital"]]) == [fact]
    assert said_of(HOSPITALS, m, series=[by_label["Influenza hospital admissions"]]) == []
    assert said_of(HOSPITALS, m) == [fact]  # a question put to the whole table


def test_a_finding_no_series_reads_is_said_of_the_whole_table_only() -> None:
    ds = REAL.get("cdc_nndss_weekly")
    m = _copy(ds, _result("sort_order_eleven_digits", n=420))
    assert said_of(ds, m, conditions=["Legionellosis"]) == []
    assert "420 rows" in said_of(ds, m)[0] and "420 rows" in every_finding(ds, m)[0]


def test_the_sources_description_lists_what_its_copy_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for broken in (True, False):
        (tmp_path / str(broken)).mkdir()
        with monkeypatch.context() as patch:
            reg, engine = _built(tmp_path / str(broken), patch, broken=broken)
            text = tools.describe_dataset(reg, "toy_weekly", engine)
        assert ("differs from how the source describes itself:\n- Differs from this" in text) is broken


def test_a_check_with_nothing_to_look_at_is_in_the_sources_description_only() -> None:
    m = _copy(HOSPITALS, _result("zero_patients_beside_admissions", "not_evaluated", None, column="city"))
    assert said_of(HOSPITALS, m) == []
    assert every_finding(HOSPITALS, m) == [
        "No row has a value in city to compare with this: What the contract says."
    ]


def test_a_check_of_the_table_made_here_is_never_put_on_the_publisher() -> None:
    live = next(ds for ds in REAL if ds.entry.models_in_memory)
    m = _copy(
        live, _result("fct_x_rows_match_int_x", "fail", 3, checks="Rows the answer table has more or fewer")
    )
    assert said_of(live, m) == ["Rows the answer table has more or fewer: 3."]


def test_a_rule_the_contract_no_longer_has_is_said_in_general_words() -> None:
    m = _copy(HOSPITALS, _result("renamed_rule", checks="Structural: 45 rows (open question 'X')"))
    (said,) = said_of(HOSPITALS, m)
    assert said.startswith("In the copy of HHS's file read here") and "Structural" not in said


def test_a_finding_can_be_about_a_condition_with_no_series_of_its_own() -> None:
    ds = REAL.get("cdc_nhsn_ar_hai")
    m = _copy(ds, _result("interval_filled_where_percent", n=66))
    assert said_of(ds, m, conditions=["Methicillin-resistant Staphylococcus aureus"]) == []
    assert len(said_of(ds, m, conditions=["Vancomycin-resistant Enterococcus faecium"])) == 1


def test_a_hub_copy_is_read_from_its_loads_results() -> None:
    m = SimpleNamespace(
        notes=["A data check on this source gave a warning: old words.", "The access policy."],
        quality={"tool": None, "results": [], LOAD_RESULTS: [_result("zero_patients_beside_admissions")]},
    )
    assert other_notes(m) == ["The access policy."]
    assert len(said_of(HOSPITALS, m)) == 1


def test_every_declared_finding_speaks_of_the_data_alone() -> None:
    said = [f.says for ds in REAL for f in ds.semantic.data_findings]
    assert said and not [s for s in said if re.search(r"check|warn|fail|judge|registry", s, re.IGNORECASE)]


@pytest.mark.parametrize(
    "bad",
    [
        {"says": "No count."},
        {"says": "{n} rows"},
        {"says": "{n} rows.", "in_series": False, "metrics": ["m"]},
    ],
)
def test_a_finding_needs_one_counted_sentence(bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="data_findings"):
        DataFinding(rule="r", **bad)


@pytest.mark.parametrize("wrong", [{"rule": "no_such_rule"}, {"metrics": ["no_such_metric"]}])
def test_a_finding_names_only_what_the_source_has(wrong: dict[str, Any]) -> None:
    f = DataFinding(**{"rule": "zero_patients_beside_admissions", "says": "{n} rows.", **wrong})
    model = HOSPITALS.semantic.model_copy(update={"data_findings": [f]})
    with pytest.raises(RegistryError, match="no_such"):
        _check_data_findings(HOSPITALS.id, HOSPITALS.entry, HOSPITALS.contract, model)
