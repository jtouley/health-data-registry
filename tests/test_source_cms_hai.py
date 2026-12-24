"""cms_hai_state and cms_hai_national (CMS Provider Data Catalog, Care Compare HAI) through the real catalog.

Synthetic records only (hard rule 5): the values below are made up; the field names and labels are CMS's.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pytest

from health_data_registry import analysis, quality, tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch

ROOT = Path(__file__).resolve().parents[1]
STATE = "cms_hai_state"
NATIONAL = "cms_hai_national"
CDI = "Clostridium Difficile (C.Diff)"
CLABSI = "Central Line Associated Bloodstream Infection (ICU + select Wards)"
DOC = {"document_url": "https://example.invalid/s.csv", "document_sha256": "a" * 64,
       "document_retrieved_at": "2026-01-08T00:00:00+00:00"}  # fmt: skip


def _rows(state: str, name: str, n: int, sir: str, lo: str, hi: str) -> list[dict[str, str]]:
    out = []
    for suffix, label, value in (("SIR", name, sir), ("CILOWER", f"{name}: Lower Confidence Limit", lo),
                                 ("CIUPPER", f"{name}: Upper Confidence Limit", hi)):  # fmt: skip
        out.append({"State": state, "Measure ID": f"HAI_{n}_{suffix}", "Measure Name": label, "Score": value,
                    "Footnote": "5" if value == "Not Available" else "", "Start Date": "01/01/2025",
                    "End Date": "12/31/2025", **DOC})  # fmt: skip
    return out


RECORDS = [
    *_rows("MI", CDI, 6, "0.700", "0.650", "0.750"),  # fewer infections than predicted, interval below 1
    *_rows("OH", CDI, 6, "1.100", "0.950", "1.270"),  # interval spans 1
    *_rows("MI", CLABSI, 1, "Not Available", "Not Available", "Not Available"),
]
NATIONAL_RECORDS = [
    {"Measure ID": "HAI_6_SIR", "Measure Name": CDI, "Score": "1", "Footnote": "", "Start Date": "01/01/2025",
     "End Date": "12/31/2025", **DOC},
]  # fmt: skip


@pytest.fixture
def real(tmp_path: Path) -> tuple[Registry, Engine]:
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    for ds, recs in ((STATE, RECORDS), (NATIONAL, NATIONAL_RECORDS)):
        f = tmp_path / f"{ds}.ndjson"
        write_ndjson(f, recs)
        build_snapshot(lake, reg.get(ds), [raw_fetch(f"https://data.cms.gov/{ds}.csv", recs)], [f])
    return reg, Engine(registry=reg, lake=lake)


def _table(out: Any) -> list[dict[str, Any]]:
    assert isinstance(out, dict) and "rows" in out, out
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


@pytest.mark.parametrize("words", ["C. difficile", "C. diff", "Clostridium difficile", "MRSA", "CLABSI"])
def test_a_plain_infection_question_never_gets_a_ratio(words: str) -> None:
    """An SIR is not a rate or a count: a question that doesn't ask about SIRs, predicted infections, hospitals or
    CMS gets no series from these sources, unless it is pinned to one of them."""
    reg = load_registry(ROOT)
    assert not [ds for ds, _ in tools.series_for(reg, words) if ds.id in (STATE, NATIONAL)]


@pytest.mark.parametrize(
    "words",
    ["C. difficile SIR", "C. diff standardized infection ratio", "Clostridium Difficile (C.Diff) SIR",
     "C. difficile hospital", "Clostridioides difficile infection SIR"],
)  # fmt: skip
def test_an_sir_question_gets_the_sir_and_both_limits(words: str) -> None:
    """A declared alias beside a gate word names the gated series (tools.series_for), and the limit series share the
    SIR's condition and gate, so the SIR is never answered without its published limits."""
    found = [s for ds, s in tools.series_for(load_registry(ROOT), words) if ds.id == STATE]
    assert sorted(s.filters["measure"] for s in found) == sorted(
        [CDI, f"{CDI}: Lower Confidence Limit", f"{CDI}: Upper Confidence Limit"]
    ), words
    assert all(s.measure == "estimate" for s in found)  # a ratio, never labelled a rate or a percent


def test_an_alias_without_a_gate_word_is_not_enough() -> None:
    reg = load_registry(ROOT)
    assert not [ds for ds, _ in tools.series_for(reg, "C. difficile in hospital toilets") if ds.id == STATE]


def test_the_sir_and_its_limits_read_as_published_by_state(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    out = tools.get_series(reg, eng, condition="C. difficile SIR", locations=["Michigan", "Ohio"], fmt="json")
    rows = _table(out)
    got = {
        (r["location"], r["condition"].split(":")[1].strip()[:5]): r["value"]
        for r in rows
        if r["source_id"] == STATE
    }
    assert got == {
        ("Michigan", "stand"): 0.7, ("Michigan", "lower"): 0.65, ("Michigan", "upper"): 0.75,
        ("Ohio", "stand"): 1.1, ("Ohio", "lower"): 0.95, ("Ohio", "upper"): 1.27,
    }  # fmt: skip
    assert any(
        "not a rate per patient-day" in n.lower() or "Not a rate per patient-day" in n for n in out["notes"]
    )


def test_not_available_is_empty_never_zero(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    out = tools.get_series(
        reg, eng, condition="CLABSI SIR", locations=["Michigan"], source_id=STATE, fmt="json"
    )
    rows = _table(out)
    assert rows and all(r["value"] is None for r in rows)


def test_no_rate_per_100000_is_built_from_a_ratio(real: tuple[Registry, Engine]) -> None:
    """get_rate never turns an SIR into a rate: the period ending in the year asked gives CMS's SIR as published,
    and no Census population is applied to a ratio."""
    reg, eng = real
    out = analysis.get_rate(
        reg, eng, condition="C. difficile SIR", year=2025, locations=["Michigan"], source_id=STATE, fmt="json"
    )
    rows = _table(out)
    sir = [r for r in rows if "standardized infection ratio among" in str(r.get("condition", ""))]
    assert sir, rows
    assert all(str(r.get("computed", "")).startswith("as published") for r in rows), rows
    assert 0.7 in {r.get("rate", r.get("value")) for r in sir}, sir
    assert "is published as an estimate" in " ".join(out["notes"])


@pytest.mark.parametrize("ds,words", [(STATE, "C. difficile SIR"), (NATIONAL, "C. difficile SIR")])
def test_a_year_bound_finds_the_period_ending_in_that_year(
    real: tuple[Registry, Engine], ds: str, words: str
) -> None:
    """The period is a date read from CMS's MM/DD/YYYY text (dateFormat), so a year bound finds the 12-month
    period that ends in it; a year before it finds nothing, so the period held is given and said not to be asked."""
    reg, eng = real
    places = ["Michigan"] if ds == STATE else []  # the national file has one row per measure, no place
    hit = tools.get_series(reg, eng, condition=words, locations=places, source_id=ds, year_start=2025,
                           year_end=2025, fmt="json")  # fmt: skip
    assert [r for r in _table(hit) if r["value"] is not None], hit
    miss = tools.get_series(
        reg, eng, condition=words, locations=places, source_id=ds, year_end=2024, fmt="json"
    )
    assert isinstance(miss, dict) and "for the years held, not the years asked" in miss["notes"][0], miss


def test_a_comparison_reads_the_sir_and_never_a_ratio_of_limits(real: tuple[Registry, Engine]) -> None:
    """compare_rates compares the two published SIRs (period_end grain: the period ending in the year asked) and
    leaves out the limit series (limit_of), so no 'ratio' of two lower limits is ever shown."""
    reg, eng = real
    out = analysis.compare_rates(
        reg, eng, condition="C. difficile SIR", location="Michigan", year=2025, other_location="Ohio",
        source_id=STATE, fmt="json",
    )  # fmt: skip
    rows = _table(out)
    assert rows, out
    assert all("standardized infection ratio among" in r["condition"] for r in rows), rows
    assert not [r for r in rows if "confidence limit" in r["condition"]]


def test_a_trend_reads_the_sir_alone(real: tuple[Registry, Engine]) -> None:
    reg, eng = real
    out = analysis.get_trend(
        reg, eng, condition="C. difficile SIR", location="Michigan", source_id=STATE, fmt="json"
    )
    rows = _table(out)
    assert len(rows) == 1 and "standardized infection ratio among" in rows[0]["condition"], rows
    assert "can't be read" not in str(rows[0]["left_out"])  # the period reads as the year it ends in


def test_the_national_value_says_what_it_is_not() -> None:
    reg = load_registry(ROOT)
    pinned = tools.series_for(reg, "C. difficile SIR", None, NATIONAL)
    assert pinned and all(ds.id == NATIONAL for ds, _ in pinned)
    notes = tools.meaning_notes(reg, "C. difficile SIR", pinned)
    assert any("benchmark" in n for n in notes), notes


def test_rows_are_not_keyed_to_gbd_locations_while_whose_state_is_open() -> None:
    assert load_registry(ROOT).get(STATE).contract.geography_basis_unresolved


def test_the_resolver_is_scoped_to_cms_resource_files() -> None:
    from health_data_registry.source_config import match_whole

    for ds, name in ((STATE, "State"), (NATIONAL, "National")):
        src = load_registry(ROOT).get(ds).entry.source
        good = f"/provider-data/sites/default/files/resources/{'a' * 32}_1792599620/Healthcare_Associated_Infections-{name}.csv"
        assert any(match_whole(p, good) for p in src.scope_paths)
        for bad in (good.replace(name, "Hospital"), good.replace("resources", "private"), good + ".exe"):
            assert not any(match_whole(p, bad) for p in src.scope_paths), bad


_COLS = {"state": "VARCHAR", "measure_id": "VARCHAR", "score": "DOUBLE", "start_date": "DATE",
         "end_date": "DATE"}  # fmt: skip


def _status(rows: list[tuple[str, str, float | None]], rule_id: str, start: str = "2025-01-01") -> str:
    """The rule's status on `rows`; rows after the first three start on `start` (a second period ending the same
    day)."""
    rules = [r for r in quality.rules_for(load_registry(ROOT).get(STATE).contract) if r.id == rule_id]
    assert len(rules) == 1, rule_id
    con = duckdb.connect()
    con.execute(f"CREATE TABLE t ({', '.join(f'{c} {t}' for c, t in _COLS.items())})")
    for i, (state, mid, score) in enumerate(rows):
        first = "2025-01-01" if i < 3 else start
        con.execute(
            "INSERT INTO t VALUES (?, ?, ?, CAST(? AS DATE), DATE '2025-12-31')", [state, mid, score, first]
        )
    return str(quality.run_rules(con, "t", rules).results[0]["status"])


GOOD = [("MI", "HAI_6_SIR", 0.7), ("MI", "HAI_6_CILOWER", 0.65), ("MI", "HAI_6_CIUPPER", 0.75)]


def test_a_limit_outside_its_sir_warns() -> None:
    assert _status(GOOD, "limits_bracket_the_sir") == "pass"
    assert _status([*GOOD[:2], ("MI", "HAI_6_CIUPPER", 0.6)], "limits_bracket_the_sir") == "warn"


def test_a_repeated_state_measure_and_period_fails() -> None:
    assert _status(GOOD, "one_row_per_state_measure_and_period") == "pass"
    assert _status([*GOOD, GOOD[0]], "one_row_per_state_measure_and_period") == "fail"


def test_the_bracket_check_pairs_limits_within_one_period() -> None:
    """Two windows ending the same day never pair one window's SIR with the other's limits."""
    other = [("MI", "HAI_6_SIR", 2.0), ("MI", "HAI_6_CILOWER", 1.8), ("MI", "HAI_6_CIUPPER", 2.2)]
    assert _status([*GOOD, *other], "limits_bracket_the_sir", start="2024-07-01") == "pass"


def test_the_bracket_check_covers_a_new_measure_code() -> None:
    """A Measure ID CMS adds later (HAI_7) is checked too, as the fact's statistic reads it."""
    new = [("MI", "HAI_7_SIR", 0.7), ("MI", "HAI_7_CILOWER", 0.8), ("MI", "HAI_7_CIUPPER", 0.9)]
    assert _status(new, "limits_bracket_the_sir") == "warn"


@pytest.mark.parametrize("bad", ["no_such_metric", "sir_confidence_limit"])
def test_limit_of_names_another_metric(bad: str) -> None:
    import yaml

    from health_data_registry.registry import SemanticModel

    model = yaml.safe_load((ROOT / "semantic" / f"{STATE}.yaml").read_text())
    limit = next(s for s in model["series"] if s.get("limit_of"))
    limit["limit_of"] = bad
    with pytest.raises(ValueError, match="limit_of"):
        SemanticModel.model_validate(model)
