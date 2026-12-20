"""#909, first slice: an opt-in descriptive worksheet over compare_publications' reconciled pairs (#903). It describes
a pattern for a human reviewer; it never scores, ranks a finding as true, or concludes anything about reporting
quality, transmission, causation or publishability. Synthetic rows only (hard rule 5)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import revisions
from health_data_registry.query import Engine
from health_data_registry.registry import Registry
from tests.smoke.fixtures import nndss
from tests.test_compare_publications import DIVISION, _serve, _table
from tests.test_release_blockers import LEGIO


def _sheet(served: tuple[Registry, Engine], **kw: Any) -> list[str]:
    reg, eng = served
    out = revisions.compare_publications(
        reg, eng, condition=LEGIO, year=2023, worksheet=True, fmt="json", **kw
    )
    assert isinstance(out, dict) and "rows" in out, out
    return list(out["review_worksheet"])


def _offsetting(tmp: Path) -> tuple[Registry, Engine]:
    """Five areas; the national row barely moves (640 to 642) while two areas move by ~100 in opposite directions."""
    return _serve(tmp, [
        *_table(2023, 52, {"OHIO": ("500", None), "MICHIGAN": ("100", None), "INDIANA": ("40", None),
                           "ILLINOIS": ("300", None), "WISCONSIN": (None, None)}, national=("940", None)),
        *_table(2024, 52, {"OHIO": (None, "400"), "MICHIGAN": (None, "198"), "INDIANA": (None, "44"),
                           "ILLINOIS": (None, "300"), "WISCONSIN": (None, "7")}, national=(None, "942")),
    ])  # fmt: skip


def _text(sheet: list[str]) -> str:
    return "\n".join(sheet)


def test_the_worksheet_is_opt_in(tmp_path: Path) -> None:
    reg, eng = _offsetting(tmp_path)
    out = revisions.compare_publications(reg, eng, condition=LEGIO, year=2023, fmt="json")
    assert isinstance(out, dict) and "review_worksheet" not in out


def test_offsetting_changes_surface_a_stable_national_row_beside_large_local_ones(tmp_path: Path) -> None:
    text = _text(_sheet(_offsetting(tmp_path)))
    # The publisher's national row, apart from the areas.
    assert "national row: 940 in the 2023 table, 942 in the 2024 table, a change of +2" in text
    # The area comparison, numeric pairs only: Ohio -100, Michigan +98, Indiana +4, Illinois 0.
    assert "4 areas have a number in both tables: 2 up, 1 down, 1 unchanged" in text
    assert "the changes add up to 202, ignoring direction" in text
    assert "a size of revision, not a count of patients" in text
    assert "Changes by size, largest first: OHIO -100, MICHIGAN +98, INDIANA +4, ILLINOIS 0" in text


def test_a_stable_control_stays_stable(tmp_path: Path) -> None:
    served = _serve(tmp_path, [
        *_table(2023, 52, {"OHIO": ("10", None), "MICHIGAN": ("20", None)}, national=("30", None)),
        *_table(2024, 52, {"OHIO": (None, "10"), "MICHIGAN": (None, "20")}, national=(None, "30")),
    ])  # fmt: skip
    text = _text(_sheet(served))
    assert "2 areas have a number in both tables: 0 up, 0 down, 2 unchanged" in text
    assert "a change of 0" in text and "no area's figure changed" in text


def test_a_dash_becoming_a_number_is_kept_apart_and_never_a_percentage(tmp_path: Path) -> None:
    text = _text(_sheet(_offsetting(tmp_path)))
    assert (
        "Kept apart from the areas with a number in both tables: WISCONSIN (no number ('-': no reported cases), then a number)"
        in text
    )
    assert "%" not in text and "percent" not in text.lower()


def test_ranks_have_stated_ties_and_eligibility(tmp_path: Path) -> None:
    text = _text(_sheet(_offsetting(tmp_path)))
    # Ranked among the areas with a number in both tables (largest first; ties share the higher rank).
    assert "among the 4 with a number in both tables" in text
    assert "Ties share the higher rank" in text
    assert (
        "MICHIGAN: rank 3 in the 2023 table, rank 3 in the 2024 table" in text
    )  # 100 < 300 < 500; 198 < 300 < 400
    assert "WISCONSIN is not ranked" in text


def test_ties_are_ranked_deterministically(tmp_path: Path) -> None:
    served = _serve(tmp_path, [
        *_table(2023, 52, {"OHIO": ("10", None), "IOWA": ("10", None), "UTAH": ("5", None)}),
        *_table(2024, 52, {"OHIO": (None, "10"), "IOWA": (None, "12"), "UTAH": (None, "5")}),
    ])  # fmt: skip
    text = _text(_sheet(served))
    assert (
        "IOWA: rank 1 in the 2023 table, rank 1 in the 2024 table" in text
        and "OHIO: rank 1 in the 2023 table, rank 2 in the 2024 table" in text
    )


def test_the_pattern_without_the_largest_contributor_is_shown_and_the_search_space_stated(
    tmp_path: Path,
) -> None:
    text = _text(_sheet(_offsetting(tmp_path)))
    assert "Without OHIO" in text and "the changes add up to 102" in text
    assert "Every area was left out once" in text  # the whole search space, no threshold chosen by the tool
    assert "not confirmatory" in text


def test_declared_cutoffs_drop_the_largest_k(tmp_path: Path) -> None:
    text = _text(_sheet(_offsetting(tmp_path), drop_largest=[2]))
    assert "Without the 2 largest changes (OHIO, MICHIGAN)" in text and "add up to 4," in text
    assert "Cutoffs you asked for (drop_largest): 2" in text


def test_changing_one_outlier_changes_the_sensitivity_summary(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    a = _text(_sheet(_offsetting(tmp_path / "a")))
    served = _serve(tmp_path / "b", [
        *_table(2023, 52, {"OHIO": ("500", None), "MICHIGAN": ("100", None), "INDIANA": ("40", None),
                           "ILLINOIS": ("300", None), "WISCONSIN": (None, None)}, national=("940", None)),
        *_table(2024, 52, {"OHIO": (None, "480"), "MICHIGAN": (None, "198"), "INDIANA": (None, "44"),
                           "ILLINOIS": (None, "300"), "WISCONSIN": (None, "7")}, national=(None, "942")),
    ])  # fmt: skip
    b = _text(_sheet(served))
    assert a != b and "Without MICHIGAN" in b  # Michigan is now the largest change


def test_replaying_the_same_inputs_gives_the_same_worksheet(tmp_path: Path) -> None:
    served = _offsetting(tmp_path)
    assert _sheet(served) == _sheet(served)


def test_limits_and_next_steps_are_said_and_nothing_is_concluded(tmp_path: Path) -> None:
    text = _text(_sheet(_offsetting(tmp_path)))
    assert "running totals" in text and "not independent" in text
    assert "does not establish" in text
    for word in ("reporting error", "transmission", "caus", "publishab", "novel"):
        assert word in text  # each named as something the data cannot establish
    assert "Check each area you care about" in text and "find_prior_work" in text


def test_the_scope_is_stated(tmp_path: Path) -> None:
    text = _text(_sheet(_offsetting(tmp_path)))
    assert "Legionellosis" in text and "2023" in text and "week 52" in text
    assert "Both are provisional weekly figures" in text
    assert "Each pair is one area at one week" in text


def test_a_partial_geography_or_unmatched_week_is_qualified(tmp_path: Path) -> None:
    served = _serve(tmp_path, [
        *_table(2023, 52, {"NEW YORK": ("10", None), "OHIO": ("5", None)}),
        *_table(2024, 45, {"NEW YORK": (None, "9")}),
    ])  # fmt: skip
    text = _text(_sheet(served))
    assert "NEW YORK covers part of a place" in text
    assert "Not paired" in text and "OHIO" in text


@pytest.mark.parametrize("bad", [[0], [-1]])
def test_a_cutoff_outside_the_areas_is_refused_with_a_next_step(tmp_path: Path, bad: list[int]) -> None:
    reg, eng = _offsetting(tmp_path)
    out = revisions.compare_publications(reg, eng, condition=LEGIO, year=2023, worksheet=True, drop_largest=bad,
                                         fmt="json")  # fmt: skip
    assert isinstance(out, dict) and out.get("refused") == "bad_cutoff" and out["next_step"]


def test_the_division_row_is_not_an_area_in_the_worksheet(tmp_path: Path) -> None:
    text = _text(_sheet(_offsetting(tmp_path)))
    assert DIVISION not in text.split("Changes by size, largest first:")[1].split("\n")[0]


def test_a_reviewer_can_trace_a_candidate_to_the_publisher_rows(tmp_path: Path) -> None:
    reg, eng = _offsetting(tmp_path)
    out = revisions.compare_publications(reg, eng, condition=LEGIO, year=2023, worksheet=True, fmt="json")
    assert isinstance(out, dict)
    ohio = next(r for r in out["rows"] if r[out["columns"].index("reporting_area")] == "OHIO")
    assert "2023 table row" in ohio[out["columns"].index("trace")]
    assert any("trace column" in line for line in out["review_worksheet"])


def test_nndss_fixture_helper_still_builds_rows() -> None:
    assert nndss("OHIO", LEGIO, 2023, 52, m3="1")["states"] == "OHIO"


# ------------------------------------------------------------------------------------------- #962's review round


def test_a_cutoff_too_large_for_one_source_is_skipped_with_a_sentence_never_a_refusal(tmp_path: Path) -> None:
    """code-review 2: the answer keeps every source's pairs; the worksheet says the cutoff was not used and why."""
    text = _text(_sheet(_offsetting(tmp_path), drop_largest=[99, 1, 1]))
    assert "drop_largest 99 was not used" in text and "can be 1 to 3 here" in text
    assert "Cutoffs you asked for (drop_largest): 1." in text  # each cutoff once


def test_an_unpaired_national_row_says_what_it_holds(tmp_path: Path) -> None:
    """code-review 1: never a blank figure."""
    served = _serve(tmp_path, [
        *_table(2023, 52, {"OHIO": ("10", None)}, national=("30", None)),
        *_table(2024, 52, {"OHIO": (None, "11")}),
    ])  # fmt: skip
    reg, eng = served
    # The 2024 national row is printed but with no number: say what it holds, never a blank.
    text = _text(_sheet(served))
    line = next(x for x in text.splitlines() if "national row:" in x)
    assert "30 in the 2023 table" in line and " , " not in line and "in the 2024 table" in line
    assert "  in the 2024" not in line


def test_two_rows_shown_under_one_name_are_ranked_and_left_out_apart(tmp_path: Path) -> None:
    """code-review 3: NEW YORK and NEW YORK CITY asked for as 'New York' stay two areas."""
    served = _serve(tmp_path, [
        *_table(2023, 52, {"NEW YORK": ("10", None), "NEW YORK CITY": ("40", None), "OHIO": ("5", None)}),
        *_table(2024, 52, {"NEW YORK": (None, "12"), "NEW YORK CITY": (None, "35"), "OHIO": (None, "5")}),
    ])  # fmt: skip
    text = _text(_sheet(served))
    assert "among the 3 with a number in both tables" in text
    assert text.count("rank ") >= 3 and "Every area was left out once, one at a time (3 views)" in text


def test_the_case_status_line_names_every_status_or_none(tmp_path: Path) -> None:
    """code-review 4: from the areas' own rows, never the first pair's (often the national row)."""
    text = _text(_sheet(_offsetting(tmp_path)))
    assert "What each printing counts: as the publisher's label says" in text


def test_the_worksheet_is_on_page_one_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """code-review 5: a long answer carries the worksheet once, with a note on later pages."""
    states = ["OHIO", "MICHIGAN", "INDIANA", "ILLINOIS", "WISCONSIN", "IOWA", "MINNESOTA", "MISSOURI"]
    reg, eng = _serve(tmp_path, [
        *_table(2023, 52, {st: (str(10 + i), None) for i, st in enumerate(states)}),
        *_table(2024, 52, {st: (None, str(12 + i)) for i, st in enumerate(states)}),
    ])  # fmt: skip
    monkeypatch.setenv("HDR_PAGE_CHARS", "6000")
    first = revisions.compare_publications(reg, eng, condition=LEGIO, year=2023, worksheet=True, fmt="json")
    assert isinstance(first, dict) and "review_worksheet" in first and first["page"]["pages"] > 1, first.get(
        "page"
    )
    second = revisions.compare_publications(reg, eng, condition=LEGIO, year=2023, worksheet=True, page=2,
                                            pin=first["page"]["pin"], fmt="json")  # fmt: skip
    assert isinstance(second, dict) and "review_worksheet" not in second
    assert "review_worksheet is on page 1." in second["notes"]
    csv_first = revisions.compare_publications(reg, eng, condition=LEGIO, year=2023, worksheet=True)
    assert isinstance(csv_first, str) and "\n# Review worksheet:\n#   " in csv_first
    pin = re.search(r"pin='([^']+)'", csv_first)
    assert pin, csv_first[:300]
    csv_second = revisions.compare_publications(reg, eng, condition=LEGIO, year=2023, worksheet=True, page=2,
                                                pin=pin.group(1))  # fmt: skip
    # #954: the CSV names the worksheet by its plain heading, never its key.
    assert isinstance(csv_second, str) and "# Review worksheet is on page 1." in csv_second
    assert "review_worksheet" not in csv_second
