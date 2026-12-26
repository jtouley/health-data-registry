"""#903, first slice: one year's NNDSS running total as two weekly tables printed it, paired by reporting area at one
MMWR week. Synthetic rows only (hard rule 5); the CDC figures quoted in the issue are never in git."""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import revisions, transform_gen
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from tests.compare_publications_helpers import (
    ANNUAL,
    DIVISION,
    _annual,
    _cauris_2023,
    _printed,
    _serve,
    _serve_with_annual,
    _table,
)
from tests.release_blockers_helpers import CLIN, LEGIO, _lake, rows
from tests.smoke.fixtures import ROOT, nndss


def _ask(served: tuple[Registry, Engine], **kw: Any) -> dict[str, Any]:
    reg, eng = served
    out = revisions.compare_publications(reg, eng, fmt="json", **kw)
    assert isinstance(out, dict) and "rows" in out, out
    return out


def _by_area(out: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {r["reporting_area"]: r for r in rows(out)}


def test_offsetting_local_changes_give_a_small_national_change(tmp_path: Path) -> None:
    served = _serve(tmp_path, [
        *_table(2023, 52, {"OHIO": ("500", None), "MICHIGAN": ("100", None), "INDIANA": ("40", None)},
                national=("640", None)),
        *_table(2024, 52, {"OHIO": (None, "400"), "MICHIGAN": (None, "198"), "INDIANA": (None, "44")},
                national=(None, "642")),
    ])  # fmt: skip
    out = _ask(served, condition=LEGIO, year=2023)
    got = _by_area(out)
    assert got["OHIO"]["difference"] == -100 and got["MICHIGAN"]["difference"] == 98
    assert got["INDIANA"]["direction"] == "up" and got["OHIO"]["absolute_difference"] == 100
    us = got["US RESIDENTS"]
    assert us["row_role"] == "national row" and us["difference"] == 2
    assert got[DIVISION]["row_role"] == "summary row"
    summary = " ".join(out["pairing_summary"])
    assert "3 reporting areas" in summary and "both tables have a figure 3" in summary
    assert "2 up, 1 down, 0 unchanged" in summary and "changes come to 202 cases in size" in summary
    assert "national row (US RESIDENTS)" in summary and "a change of 2" in summary
    assert {r["through_week"] for r in rows(out)} == {52}
    assert all(r["covers"] == "the whole MMWR year (weeks 1-52 of 52)" for r in rows(out))
    method = next(n for n in out["notes"] if "neither is final" in n)
    assert "never counted as zero" in method and "direction doesn't say why it changed" in method


def test_a_dash_becoming_a_number_is_its_own_transition(tmp_path: Path) -> None:
    served = _serve(tmp_path, [
        *_table(2025, 10, {"OHIO": (None, None), "MICHIGAN": ("5", None), "IOWA": (None, None)}),
        *_table(2026, 10, {"OHIO": (None, "3"), "MICHIGAN": (None, "6"), "IOWA": (None, None)}),
    ])  # fmt: skip
    got = _by_area(_ask(served, condition=LEGIO, year=2025, week=10))
    assert got["OHIO"]["what_changed"] == "no number ('-': no reported cases), then a number"
    assert got["OHIO"]["original_value"] is None and got["OHIO"]["difference"] is None  # never read as 0
    assert (
        got["IOWA"]["what_changed"]
        == "no number ('-': no reported cases), then no number ('-': no reported cases)"
    )
    assert got["MICHIGAN"]["what_changed"] == "a number, then a number" and got["MICHIGAN"]["difference"] == 1


def test_an_ambiguous_key_never_multiplies_rows(tmp_path: Path) -> None:
    served = _serve(tmp_path, [
        *_table(2023, 52, {"OHIO": ("10", None), "MICHIGAN": ("20", None)}),
        *_table(2024, 52, {"OHIO": (None, "11"), "MICHIGAN": (None, "21")}),
        nndss("Michigan", LEGIO, 2024, 52, m4="99"),  # the same area twice in one table (case differs)
    ])  # fmt: skip
    out = _ask(served, condition=LEGIO, year=2023)
    mich = [r for r in rows(out) if r["reporting_area"].upper() == "MICHIGAN"]
    assert len(mich) == 1  # one row per area, never one per row of the other side
    (m,) = mich
    assert m["pairing_status"].startswith("the area appears more than once") and m["difference"] is None
    assert m["later_state"] == "2 rows" and m["trace"].count("2024 table row") == 2
    assert _by_area(out)["OHIO"]["difference"] == 1


def test_a_53_week_total_and_a_week_45_pair_are_told_apart(tmp_path: Path) -> None:
    assert revisions.weeks_in_mmwr_year(2025) == 53 and revisions.weeks_in_mmwr_year(2026) == 52
    served = _serve(tmp_path, [
        *_table(2025, 45, {"MICHIGAN": ("147", None), "OHIO": ("342", None)}),
        *_table(2025, 53, {"MICHIGAN": ("170", None), "OHIO": ("380", None)}),
        *_table(2026, 45, {"MICHIGAN": (None, "217"), "OHIO": (None, "335")}),
    ])  # fmt: skip
    whole = _by_area(_ask(served, condition=LEGIO, year=2025))
    assert whole["MICHIGAN"]["through_week"] == 53
    assert whole["MICHIGAN"]["covers"] == "the whole MMWR year (weeks 1-53 of 53)"
    assert whole["MICHIGAN"]["pairing_status"] == "the later year has no such week"
    assert whole["MICHIGAN"]["later_value"] is None and whole["MICHIGAN"]["difference"] is None
    # The week to ask for instead is one the 2026 tables hold, not the last week 2026 will have.
    method = " ".join(_ask(served, condition=LEGIO, year=2025)["notes"])
    assert "ask for week=45 for a same-week pair" in method and "week=52" not in method, method
    out = _ask(served, condition=LEGIO, year=2025, week=45, locations=["Michigan", "Ohio"])
    w45 = _by_area(out)
    assert set(w45) == {"Michigan", "Ohio"}  # asked places only
    assert w45["Michigan"]["covers"] == "part of the MMWR year (weeks 1-45 of 53)"
    assert (w45["Michigan"]["original_value"], w45["Michigan"]["later_value"]) == (147, 217)
    assert (w45["Ohio"]["original_value"], w45["Ohio"]["later_value"], w45["Ohio"]["difference"]) == (
        342,
        335,
        -7,
    )


def test_a_week_the_year_does_not_have_is_refused_with_a_next_step(tmp_path: Path) -> None:
    reg, eng = _serve(tmp_path, _table(2024, 52, {"OHIO": ("1", None)}))
    out = revisions.compare_publications(reg, eng, condition=LEGIO, year=2024, week=53, fmt="json")
    assert isinstance(out, dict) and out["refused"] == "no_such_week" and out["next_step"]


def test_new_york_and_new_york_city_stay_apart(tmp_path: Path) -> None:
    served = _serve(tmp_path, [
        *_table(2023, 52, {"NEW YORK": ("30", None), "NEW YORK CITY": ("70", None)}),
        *_table(2024, 52, {"NEW YORK": (None, "31"), "NEW YORK CITY": (None, "68")}),
    ])  # fmt: skip
    got = _by_area(_ask(served, condition=LEGIO, year=2023))
    assert got["NEW YORK"]["difference"] == 1 and got["NEW YORK CITY"]["difference"] == -2
    assert (
        got["NEW YORK"]["place_level"] == "part of a state" and got["NEW YORK CITY"]["place_level"] == "city"
    )


def test_across_the_2023_definition_boundary_the_statuses_are_said(tmp_path: Path) -> None:
    served = _serve(tmp_path, [
        *_table(2022, 52, {"ILLINOIS": ("165", None)}, label=CLIN),
        *_table(2023, 52, {"ILLINOIS": (None, "403")}, label=CLIN),
    ])  # fmt: skip
    out = _ask(served, condition=CLIN, year=2022)
    il = _by_area(out)["ILLINOIS"]
    assert il["original_case_status"] == "confirmed and probable cases"
    assert il["later_case_status"].startswith("not stated")
    assert il["difference"] == 238 and il["direction"] == "up"
    assert any("case statuses differ" in n for n in out["notes"])


def test_pages_keep_every_pair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    states = ["OHIO", "MICHIGAN", "INDIANA", "ILLINOIS", "WISCONSIN", "IOWA", "MINNESOTA", "MISSOURI"]
    served = _serve(tmp_path, [
        *_table(2023, 52, {s: (str(10 + i), None) for i, s in enumerate(states)}),
        *_table(2024, 52, {s: (None, str(12 + i)) for i, s in enumerate(states)}),
    ])  # fmt: skip
    whole = rows(_ask(served, condition=LEGIO, year=2023))
    reg, eng = served
    monkeypatch.setenv("HDR_PAGE_CHARS", "2000")
    first = revisions.compare_publications(reg, eng, condition=LEGIO, year=2023, fmt="json")
    assert isinstance(first, dict) and first["page"]["pages"] > 1, first
    got, page, pin = rows(first), 2, first["page"]["pin"]
    while page <= first["page"]["pages"]:
        nxt = revisions.compare_publications(
            reg, eng, condition=LEGIO, year=2023, page=page, pin=pin, fmt="json"
        )
        got += rows(nxt)
        page += 1
    assert got == whole and all(r["difference"] == 2 for r in got if r["row_role"] == "reporting area")


def test_a_condition_with_no_second_printing_is_declined(tmp_path: Path) -> None:
    reg, eng = _serve(tmp_path, _table(2024, 52, {"OHIO": ("1", None)}))
    out = revisions.compare_publications(
        reg, eng, condition="no such condition at all", year=2024, fmt="json"
    )
    assert isinstance(out, dict) and "refused" in out and out["next_step"]


# ---------------------------------------------------------------------------------- #932's review round


def test_a_group_of_patients_that_is_not_a_place_is_not_counted_as_an_area(tmp_path: Path) -> None:
    """code-review 3: NON-US RESIDENTS is its own heading row but adds up nothing: shown, never an area."""
    served = _serve(tmp_path, [
        *_table(2023, 52, {"OHIO": ("10", None)}),
        nndss("NON-US RESIDENTS", LEGIO, 2023, 52, m3="5", summary=True),
        *_table(2024, 52, {"OHIO": (None, "11")}),
        nndss("NON-US RESIDENTS", LEGIO, 2024, 52, m4="9", summary=True),
    ])  # fmt: skip
    out = _ask(served, condition=LEGIO, year=2023)
    got = _by_area(out)
    assert got["NON-US RESIDENTS"]["row_role"] == "group of patients, not a place"
    assert got["NON-US RESIDENTS"]["difference"] == 4  # shown with its pair
    summary = " ".join(out["pairing_summary"])
    assert "1 reporting areas" in summary and "changes come to 1 cases in size" in summary


def test_a_label_the_later_tables_do_not_print_is_never_called_not_loaded(tmp_path: Path) -> None:
    """code-review 4: the 2024 tables are in the copy but print the condition under new labels (labelCrosswalk)."""
    old, new = "Hepatitis B, acute", "Hepatitis B, acute, Confirmed"
    served = _serve(tmp_path, [
        *_table(2023, 52, {"OHIO": ("10", None)}, label=old),
        *_table(2024, 52, {"OHIO": (None, "12")}, label=new),
    ])  # fmt: skip
    out = _ask(served, condition=old, year=2023)
    ohio = _by_area(out)["OHIO"]
    assert ohio["pairing_status"] == "the later tables print this condition under another name"
    assert ohio["later_value"] is None and ohio["difference"] is None  # never paired with the new label
    note = next(n for n in out["notes"] if "print no row" in n)
    assert repr(new) in note and "not compared" in note


def test_the_label_is_read_from_the_condition_filter_whatever_its_order(tmp_path: Path) -> None:
    """code-review 1: a series that pins its place first still binds the condition label."""
    reg = load_registry(ROOT)
    ds = reg.get("cdc_nndss_weekly")
    s = next(x for x in ds.semantic.series if x.condition == CLIN and x.metric == "annual_cases")
    pinned = s.model_copy(update={"filters": {"reporting_area": "OHIO", "condition": CLIN}})
    r = revisions.roles(ds, pinned)
    assert r is not None and r.label_key == "condition" and pinned.filters[r.label_key] == CLIN


def test_the_place_kind_comes_from_the_weekly_mart_and_reads_only_this_querys_columns() -> None:
    """dbt review 3: a mart edit that reads a column this read doesn't build would fail here, not go quiet."""
    from health_data_registry.transform_gen import derived_columns

    reg = load_registry(ROOT)
    ds = reg.get("cdc_nndss_weekly")
    sql = revisions._place_level_sql(reg.root, ds.id)
    assert sql is not None and "census division" in sql
    names = {n for n, *_ in derived_columns(ds.contract)} | ds.contract.column_names
    assert revisions._reads_only(sql, names)


def test_the_copys_data_checks_and_a_partial_copy_reach_the_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """dbt review 1: the notes every answer from a source carries, as get_series's."""
    from dataclasses import replace

    reg, eng = _serve(tmp_path, [
        *_table(2023, 52, {"OHIO": ("10", None)}), *_table(2024, 52, {"OHIO": (None, "11")}),
    ])  # fmt: skip
    real = eng.manifest
    monkeypatch.setattr(
        eng,
        "manifest",
        lambda ds_id: replace(real(ds_id), partial=True, notes=["data check X warned: synthetic"]),
    )
    out = revisions.compare_publications(reg, eng, condition=LEGIO, year=2023, fmt="json")
    assert isinstance(out, dict)
    notes = " ".join(out["notes"])
    assert "partial sample" in notes and "data check X warned" in notes
    assert "not a correction" in notes  # neither printing is called final or the corrected one


def test_the_default_week_is_the_latest_in_the_copy_and_says_it_can_differ_from_get_series(
    tmp_path: Path,
) -> None:
    """dbt review 2: week 52 is flagged in the 2023 table; the default pairs at it and says so."""
    served = _serve(tmp_path, [
        nndss("OHIO", LEGIO, 2023, 51, m3="120"),
        nndss("OHIO", LEGIO, 2023, 52, flag="U"),
        nndss("OHIO", LEGIO, 2024, 52, m4="130"),
    ])  # fmt: skip
    out = _ask(served, condition=LEGIO, year=2023)
    ohio = _by_area(out)["OHIO"]
    assert ohio["through_week"] == 52 and ohio["original_state"] == "no number ('U': unavailable)"
    assert ohio["difference"] is None
    assert any(
        "latest week of 2023's tables in the registry's copy" in n and "can differ" in n for n in out["notes"]
    )


def test_a_renamed_area_asked_by_name_still_pairs(tmp_path: Path) -> None:
    """dbt review 5: the 2025 tables rename the Northern Mariana Islands (renamedLabels)."""
    served = _serve(tmp_path, [
        nndss("NORTHERN MARIANA ISLANDS", LEGIO, 2024, 52, m1="1", m3="2"),
        nndss("Commonwealth of Northern Mariana Islands", LEGIO, 2025, 52, m1="1", m4="3"),
        nndss("OHIO", LEGIO, 2024, 52, m1="1", m3="1"),
    ])  # fmt: skip
    (row,) = rows(_ask(served, condition=LEGIO, year=2024, locations=["Northern Mariana Islands"]))
    assert row["pairing_status"] == "both tables have a figure" and row["difference"] == 1


def test_no_reporting_area_asked_for_is_a_refusal_with_a_next_step(tmp_path: Path) -> None:
    """better-writing HIGH: never an empty table with no way forward."""
    reg, eng = _serve(tmp_path, [*_table(2023, 52, {"OHIO": ("1", None)})])
    out = revisions.compare_publications(
        reg, eng, condition=LEGIO, year=2023, locations=["Atlantis"], fmt="json"
    )
    assert isinstance(out, dict) and out["refused"] == "no_rows" and out["next_step"]
    assert "has no reporting area for: Atlantis" in out["message"] and "describe_dataset" in out["message"]


def test_csv_shows_doctors_no_engineering_codes(tmp_path: Path) -> None:
    """The user's standing rule (#932): plain sentences in CSV; codes, column names and row keys in JSON only."""
    reg, eng = _serve(tmp_path, [
        *_table(2023, 52, {"OHIO": ("10", None)}), *_table(2024, 52, {"OHIO": (None, "11")}),
    ])  # fmt: skip
    csv_out = revisions.compare_publications(reg, eng, condition=LEGIO, year=2023)
    assert isinstance(csv_out, str)
    header = csv_out.splitlines()[0]
    for code in (
        "pairing_code",
        "trace",
        "source_column",
        "matched,",
        "(m3)",
        "require_domain_review",
        " -> ",
    ):
        assert code not in header and code not in csv_out.split("\n\n")[0], code
    js = _ask((reg, eng), condition=LEGIO, year=2023)
    ohio = _by_area(js)["OHIO"]
    assert ohio["pairing_code"] == "matched" and ohio["original_source_column"] == "m3"
    assert ohio["later_source_column"] == "m4" and "2024 table row" in ohio["trace"]


# ------------------------------------------------- #903 slice 2: CDC's finalized annual table beside the weekly ones


def test_the_finalized_figure_sits_beside_both_weekly_printings(tmp_path: Path) -> None:
    served = _cauris_2023(tmp_path, [
        _annual("California", "560"), _annual("Nevada", "600"),
        _annual("New York (excluding New York City)", "51"), _annual("New York City", "195"),
        _annual("U.S. Residents, excluding U.S. Territories", "3200"),
    ])  # fmt: skip
    out = _ask(served, condition=CLIN, year=2023)
    got = _by_area(out)
    ca = got["CALIFORNIA"]
    assert (ca["original_value"], ca["later_value"], ca["final_value"]) == (1275, 551, 560)
    assert ca["final_minus_original"] == -715 and ca["final_minus_later"] == 9
    assert ca["final_state"] == "a number" and ca["final_table"].endswith("finalized annual table for 2023")
    # New York without New York City matched through the same declared partial-place words; NYC by its name.
    assert got["NEW YORK"]["final_value"] == 51 and got["NEW YORK CITY"]["final_value"] == 195
    # Never in place of a weekly figure, and a weekly figure is never called final for matching.
    assert ca["difference"] == -724 and ca["final_source_id"] == ANNUAL and ca["final_retrieved_at"]
    assert ca["final_in_words"] == "715 fewer than the first printing; 9 more than the later printing"
    assert any(
        "never in place of either" in n and "still a provisional weekly figure" in n for n in out["notes"]
    )
    # The national row, through the declared link between the two tables' names (finalizes.areas).
    us = got["US RESIDENTS"]
    assert (us["original_value"], us["later_value"], us["final_value"]) == (3161, 3200, 3200)
    assert us["final_minus_original"] == 39 and us["final_minus_later"] == 0


def test_a_part_year_comparison_never_shows_the_whole_year_figure(tmp_path: Path) -> None:
    served = _serve_with_annual(tmp_path, [
        *_table(2023, 45, {"CALIFORNIA": ("900", None)}, label=CLIN),
        *_table(2023, 52, {"CALIFORNIA": ("1275", None)}, label=CLIN),
        *_table(2024, 45, {"CALIFORNIA": (None, "800")}, label=CLIN),
    ], [_annual("California", "560")])  # fmt: skip
    ca = _by_area(_ask(served, condition=CLIN, year=2023, week=45))["CALIFORNIA"]
    assert ca["final_value"] is None and ca["final_state"].startswith("not shown: the finalized table counts")
    out = _ask(served, condition=CLIN, year=2023, week=45)
    assert any("ask for week=52 to see it" in n for n in out["notes"])


def test_a_finalized_code_is_never_a_zero_and_an_unmatched_name_is_said(tmp_path: Path) -> None:
    served = _cauris_2023(tmp_path, [_annual("California", "U"), _annual("Nevada", "600")])
    got = _by_area(_ask(served, condition=CLIN, year=2023))
    assert got["CALIFORNIA"]["final_value"] is None and got["CALIFORNIA"]["final_flag"] == "U"
    assert got["CALIFORNIA"]["final_state"].startswith("no number ('U'")
    assert got["CALIFORNIA"]["final_minus_original"] is None
    assert got["NEW YORK"]["final_state"].startswith(
        "not matched: the finalized table names its areas differently"
    )


def test_a_year_the_finalized_table_does_not_hold_is_said(tmp_path: Path) -> None:
    served = _serve_with_annual(tmp_path, [
        *_table(2024, 52, {"CALIFORNIA": ("700", None)}, label=CLIN),
        *_table(2025, 52, {"CALIFORNIA": (None, "720")}, label=CLIN),
    ], [_annual("California", "560")])  # fmt: skip
    out = _ask(served, condition=CLIN, year=2024)
    assert _by_area(out)["CALIFORNIA"]["final_state"] == "the registry's copy has no finalized table for 2024"
    assert any("it holds CDC's finalized table for 2023. Ask for year=2023" in n for n in out["notes"])


@pytest.mark.parametrize(
    ("label", "state", "note"),
    [
        # The annual table prints it and no link is declared: the answer says so and names where to look.
        (LEGIO, "not shown: the finalized table is not linked", "prints a column 'Legionellosis'"),
        # The same words but for a footnote mark.
        ("Gonorrhea", "not shown: the finalized table is not linked", "prints a column 'Gonorrhea\u2021'"),
        # No column has these words.
        ("Cronobacter invasive infection, infants, Confirmed", "not shown: no column", "or not at all"),
        # The annual table splits it into two columns: neither is offered as this condition.
        ("Arboviral diseases, West Nile virus disease", "not shown: no column", "under other words"),
    ],
)
def test_an_unlinked_condition_never_reads_as_having_no_finalized_table(
    tmp_path: Path, label: str, state: str, note: str
) -> None:
    served = _serve_with_annual(tmp_path, [
        *_table(2023, 52, {"MICHIGAN": ("376", None)}, label=label),
        *_table(2024, 52, {"MICHIGAN": (None, "420")}, label=label),
    ], [_annual("Michigan", "420", header="Legionellosis")])  # fmt: skip
    out = _ask(served, condition=label, year=2023)
    michigan = _by_area(out)["MICHIGAN"]
    assert michigan["final_value"] is None and michigan["final_state"].startswith(state)
    assert michigan["final_state"].endswith(f"look in {ANNUAL}")
    assert any(n.startswith(f"{ANNUAL}: ") and note in n for n in out["notes"])
    assert "no finalized table" not in f"{michigan['final_state']} {' '.join(out['notes'])}"


def test_an_unlinked_condition_in_a_year_the_finalized_table_lacks_says_the_year(tmp_path: Path) -> None:
    served = _serve(
        tmp_path, [*_table(2024, 52, {"OHIO": ("10", None)}), *_table(2025, 52, {"OHIO": (None, "11")})]
    )
    out = _ask(served, condition=LEGIO, year=2024)
    assert _by_area(out)["OHIO"]["final_state"] == "no finalized table for 2024 is in the registry"
    assert any("annual table for 2023, not for 2024" in n for n in out["notes"])


def test_the_finalized_link_is_checked_when_the_registry_loads(tmp_path: Path) -> None:
    import shutil

    import yaml

    from health_data_registry.registry import RegistryError

    for d in ("catalog", "contracts", "semantic"):
        shutil.copytree(ROOT / d, tmp_path / d)
    path = tmp_path / "semantic" / f"{ANNUAL}.yaml"
    doc = yaml.safe_load(path.read_text())
    doc["metrics"][0]["finalizes"]["labels"][0]["finalized"] = "Candida auris, clinical (not a header)"
    path.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True))
    with pytest.raises(RegistryError, match="not one of its condition labels"):
        load_registry(tmp_path)


def test_areas_spelled_alike_are_never_paired_without_a_declaration(tmp_path: Path) -> None:
    """#955's data review 1: Total and the census divisions are spelled alike in both tables but not declared the
    same; they stay unmatched, and the finalized table's rows no area claimed are named, never dropped."""
    served = _serve_with_annual(tmp_path, [
        *_table(2023, 52, {"CALIFORNIA": ("10", None)}, label=CLIN),
        nndss("TOTAL", CLIN, 2023, 52, m3="99", summary=True),
        *_table(2024, 52, {"CALIFORNIA": (None, "11")}, label=CLIN),
        nndss("TOTAL", CLIN, 2024, 52, m4="98", summary=True),
    ], [_annual("California", "12"), _annual("Total", "100"), _annual("East North Central", "7")])  # fmt: skip
    out = _ask(served, condition=CLIN, year=2023)
    got = _by_area(out)
    assert got["TOTAL"]["final_value"] is None and got["TOTAL"]["final_state"].startswith("not matched")
    assert got[DIVISION]["final_value"] is None  # EAST NORTH CENTRAL in both, undeclared
    left = next(n for n in out["notes"] if "also prints these areas" in n)
    assert "Total 100" in left and "East North Central 7" in left and "Guam no number ('\u2014')" in left


def test_an_area_printed_twice_in_the_finalized_table_is_not_compared(tmp_path: Path) -> None:
    served = _cauris_2023(tmp_path, [_annual("California", "560"), _annual("California", "561")])
    ca = _by_area(_ask(served, condition=CLIN, year=2023))["CALIFORNIA"]
    assert ca["final_value"] is None and ca["final_state"].startswith("the area appears more than once")


@pytest.mark.parametrize(
    ("change", "match"),
    [
        (lambda m: m.pop("publication_stage"), "only on a metric with publication_stage finalized"),
        (lambda m: m["finalizes"]["labels"][0].update(evidence="http://cdc.gov"), "cites an https page"),
        (lambda m: m["finalizes"]["areas"][0].update(quote=" "), "cites an https page"),
        (
            lambda m: m["finalizes"].update(condition_dimension="reporting_area_x"),
            "not a categorical dimension",
        ),
    ],
)
def test_a_bad_finalizes_declaration_is_refused_at_load(tmp_path: Path, change: Any, match: str) -> None:
    import shutil

    import yaml

    from health_data_registry.registry import RegistryError

    for d in ("catalog", "contracts", "semantic"):
        shutil.copytree(ROOT / d, tmp_path / d)
    path = tmp_path / "semantic" / f"{ANNUAL}.yaml"
    doc = yaml.safe_load(path.read_text())
    change(doc["metrics"][0])
    path.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True))
    with pytest.raises((RegistryError, ValueError), match=match):
        load_registry(tmp_path)


# ------------------------------------------------ #926: the pairs come from the dbt model's SQL (int_<id>_publication_pairs)
def test_the_places_asked_for_are_filtered_before_pairing(tmp_path: Path) -> None:
    """#986's review: a place asked for is matched on the rows printed under its own labels, before the pairing,
    so a second spelling of the same key that wasn't asked for is neither counted nor chosen."""
    reg, eng = _serve(tmp_path, [
        *_table(2023, 52, {"OHIO": ("10", None), "MICHIGAN": ("20", None)}),
        *_table(2024, 52, {"OHIO": (None, "11"), "MICHIGAN": (None, "21")}),
        nndss("Michigan", LEGIO, 2024, 52, m4="99"),
    ])  # fmt: skip
    ((ds, s, r),) = revisions._matches(reg, LEGIO, None)
    got = revisions._fetch(reg, eng, ds, r, LEGIO, 2023, {"Michigan": "Michigan"})
    (mich,) = [x for x in got.rows if x["mmwr_week"] == 52]
    assert (mich["original_rows"], mich["later_rows"], mich["cases_prior_year_to_date"]) == (0, 1, 99)
    assert mich["pair_status"] == "original_missing" and mich["reporting_area_as_printed"] == "Michigan"
    # Over every place: the weeks the year prints the condition and how far the later tables reach.
    assert got.weeks == [52] and got.later_table_last == 52


def test_a_source_with_no_pair_model_is_not_compared(monkeypatch: pytest.MonkeyPatch) -> None:
    """#986's review: a running total printed again whose source has no pair model (no running count, or no
    calendar for its periods) is not offered for comparison, so the tool never fails on it."""
    from health_data_registry import transform_gen

    reg = load_registry(ROOT)
    assert revisions._matches(reg, LEGIO, None)
    monkeypatch.setattr(transform_gen, "pair_spec", lambda ds: None)
    assert revisions._matches(reg, LEGIO, None) == []


TERRITORIES = "US TERRITORIES"


def _headed_table(year: int, week: int, *names: str) -> list[dict[str, Any]]:
    """One printed table in exactly this order; a name in DIVISION or TERRITORIES is a heading row."""
    return [
        nndss(n, LEGIO, year, week, m3="5", m4="6", flag="-", summary=n in (DIVISION, TERRITORIES))
        for n in names
    ]


def _out_of_order_2023_week_12(tmp_path: Path, listed: bool = True) -> tuple[Registry, Engine, int]:
    """The registry with 2023 week 12 declared out of heading order, serving that table (alphabetical) beside
    ordered ones; also how many rows it serves. `listed=False` leaves the declaration out."""
    for folder in ("catalog", "contracts", "semantic"):
        shutil.copytree(ROOT / folder, tmp_path / "reg" / folder)
    path = tmp_path / "reg" / "contracts" / "cdc_nndss_weekly.odcs.yaml"
    declared = "value: {heading: location2, orderBy: sort_order, within: [year, week, label], " + (
        "outOfOrder: [{year: 2023, week: 12}]}" if listed else "}"
    )
    text, found = re.subn(r"value: \{heading: location2,.*", declared, path.read_text(encoding="utf-8"))
    assert found == 1
    path.write_text(text, encoding="utf-8")
    reg = load_registry(tmp_path / "reg")
    cnmi = "Commonwealth of Northern Mariana Islands"
    ordered = (DIVISION, "MICHIGAN", "OHIO", TERRITORIES, "GUAM", "NORTHERN MARIANA ISLANDS")
    printed = [
        # Alphabetical: by position, Michigan and Ohio would sit under US TERRITORIES and Guam under nothing.
        *_headed_table(2023, 12, cnmi, DIVISION, "GUAM", TERRITORIES, "MICHIGAN", "OHIO", "PALAU"),
        *_headed_table(2023, 13, *ordered),
        *_headed_table(2024, 12, *ordered),
        # Ohio has two headings among the other tables, one of them in a year the comparison never asks about.
        *_headed_table(2021, 13, TERRITORIES, "OHIO"),
    ]
    return reg, _lake(tmp_path, reg, _printed(printed)), len(printed)


def test_a_table_printed_out_of_heading_order_takes_each_areas_usual_heading(tmp_path: Path) -> None:
    reg, eng, served = _out_of_order_2023_week_12(tmp_path)
    cnmi = "Commonwealth of Northern Mariana Islands"
    ds = reg.get("cdc_nndss_weekly")
    model = transform_gen.intermediate_sql(ds).replace("{{ ref('stg_cdc_nndss_weekly') }}", ds.id)
    columns, got = eng.select(ds.id, model)
    built = [dict(zip(columns, row, strict=True)) for row in got]
    assert len(built) == served
    assert columns == eng.select(ds.id, f"SELECT * FROM {ds.id}")[0] + [
        n for n, *_ in transform_gen.derived_columns(ds.contract)
    ]
    heading = {(r["year"], r["week"], r["states"]): r["states_printed_under"] for r in built}
    assert {area: under for (y, w, area), under in heading.items() if (y, w) == (2023, 12)} == {
        cnmi: TERRITORIES,  # its key is the earlier label it continues
        DIVISION: DIVISION,  # a heading row stays under itself
        "GUAM": TERRITORIES,
        TERRITORIES: TERRITORIES,
        "MICHIGAN": DIVISION,
        "OHIO": None,
        "PALAU": None,
    }
    assert heading[2021, 13, "OHIO"] == TERRITORIES  # every other table reads by position, as before

    # compare_publications reads the same headings, though it asks the engine for two years of one condition.
    got_pairs = _by_area(_ask((reg, eng), condition=LEGIO, year=2023, week=12))
    levels = {area: row["place_level"] for area, row in got_pairs.items()}
    assert levels["MICHIGAN"] == "state"
    assert levels["GUAM"] == "territory" and levels["OHIO"].startswith("not keyed")


@pytest.mark.parametrize(
    ("year", "week", "learns"),
    [
        (2023, 12, True),
        (2023, None, True),  # no week asked: the latest is chosen after the read
        (2022, 12, True),  # reads 2022's table and 2023's
        (2023, 13, False),
        (2021, None, False),
    ],
)
def test_headings_are_learned_from_every_table_only_when_a_listed_one_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, year: int, week: int | None, learns: bool
) -> None:
    reg, eng, _served = _out_of_order_2023_week_12(tmp_path)
    ran: list[str] = []
    select = eng.select

    def spy(source: str, sql: str, *args: Any) -> Any:
        ran.append(sql)
        return select(source, sql, *args)

    monkeypatch.setattr(eng, "select", spy)
    revisions.compare_publications(reg, eng, condition=LEGIO, year=year, week=week, fmt="json")
    paired = [sql for sql in ran if "i2 AS (" in sql]
    assert paired and all(("_every AS (" in sql) is learns for sql in paired)


def test_the_year_models_heading_description_says_when_a_table_is_out_of_order(tmp_path: Path) -> None:
    for listed in (True, False):
        reg, _eng, _served = _out_of_order_2023_week_12(tmp_path / str(listed), listed)
        models = transform_gen.period_models(reg.get("cdc_nndss_weekly"))
        schema = next(text for path, text in models.items() if path.name.endswith("_by_mmwr_year.yml"))
        assert ("outOfOrder" in schema) is listed


def test_a_label_respelled_in_capitals_between_years_is_one_condition(tmp_path: Path) -> None:
    """#435: 'Coccidioidomycosis, total' (2024) and '..., Total' (2025) differ only in a capital letter."""
    old, new = "Coccidioidomycosis, total", "Coccidioidomycosis, Total"
    served = _serve(tmp_path, [
        *_table(2024, 52, {"OHIO": ("50", None)}, label=old),
        *_table(2025, 52, {"Ohio": (None, "55")}, label=new),
    ])  # fmt: skip
    for asked in (old, new):
        out = _ask(served, condition=asked, year=2024)
        got = rows(out)
        assert [r["reporting_area"] for r in got].count("OHIO") == 1, asked
        ohio = _by_area(out)["OHIO"]
        assert ohio["pairing_status"] == "both tables have a figure"
        assert (ohio["original_value"], ohio["later_value"]) == (50, 55)
        said = " ".join(out["notes"])
        assert f"2024's tables print '{old}'; 2025's tables print '{new}'" in said
