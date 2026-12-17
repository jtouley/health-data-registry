"""#903, first slice: one year's NNDSS running total as two weekly tables printed it, paired by reporting area at one
MMWR week. Synthetic rows only (hard rule 5); the CDC figures quoted in the issue are never in git."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import revisions
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from tests.smoke.fixtures import ROOT, nndss
from tests.test_release_blockers import CLIN, LEGIO, _lake, rows

DIVISION = "EAST NORTH CENTRAL"


def _printed(rows_: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Give each row the publisher's 11-digit row order (year, week, position in the printed table) so the
    printed-under heading, and so the place kind, is read as from a real table."""
    pos: dict[tuple[str, str, str], int] = {}
    for r in rows_:
        k = (r["year"], r["week"], r["label"])
        pos[k] = pos.get(k, 0) + 1
        r["sort_order"] = f"{r['year']}{int(r['week']):02d}{pos[k]:05d}"
    return rows_


def _table(year: int, week: int, values: dict[str, tuple[str | None, str | None]], label: str = LEGIO,
           national: tuple[str | None, str | None] = (None, None), flag: str = "-") -> list[dict[str, Any]]:  # fmt: skip
    """One printed table: US RESIDENTS, a census division heading, then its areas, each (m3, m4)."""
    out = [nndss("US RESIDENTS", label, year, week, m3=national[0], m4=national[1], summary=True),
           nndss(DIVISION, label, year, week, summary=True)]  # fmt: skip
    out += [nndss(a, label, year, week, m3=m3, m4=m4, flag=flag) for a, (m3, m4) in values.items()]
    return out


def _serve(tmp: Path, rows_: list[dict[str, Any]]) -> tuple[Registry, Engine]:
    reg = load_registry(ROOT)
    return reg, _lake(tmp, reg, _printed(rows_))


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
