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
from tests.test_compare_publications import DIVISION, _annual, _cauris_2023, _serve, _table
from tests.test_release_blockers import CLIN, LEGIO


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
    assert "Check each area you care about" in text
    assert "find_prior_work" in text or "conference abstract index isn't available" in text  # #909 slice 2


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


# ------------------------------------------------------------------------------------- #909, second slice


def _json(served: tuple[Registry, Engine], condition: str = LEGIO, **kw: Any) -> dict[str, Any]:
    reg, eng = served
    out = revisions.compare_publications(
        reg, eng, condition=condition, year=2023, worksheet=True, fmt="json", **kw
    )
    assert isinstance(out, dict) and "rows" in out, out
    return out


def test_the_header_says_what_is_counted_and_how_final_each_printing_is(tmp_path: Path) -> None:
    text = _text(_sheet(_offsetting(tmp_path)))
    assert (
        "reported cases, as counts" in text and "no population denominator, so no rate is worked out" in text
    )
    assert (
        "Both are provisional weekly figures" in text and "How final each printing is" not in text
    )  # said once


def test_areas_only_one_table_prints_are_named_as_a_coverage_change(tmp_path: Path) -> None:
    served = _serve(tmp_path, [
        *_table(2023, 52, {"OHIO": ("10", None), "IOWA": ("3", None)}),
        *_table(2024, 52, {"OHIO": (None, "11"), "KANSAS": (None, "2")}),
    ])  # fmt: skip
    text = _text(_sheet(served))
    assert (
        "The two tables don't print the same areas: only the 2023 table prints IOWA; only the 2024 table prints "
        "KANSAS" in text
    )


def test_the_finalized_count_is_described_beside_both_printings_never_as_the_right_one(
    tmp_path: Path,
) -> None:
    served = _cauris_2023(tmp_path, [
        _annual("California", "551"), _annual("Nevada", "600"), _annual("New York (excluding New York City)", "50"),
        _annual("U.S. Residents, excluding U.S. Territories", "3200"),
    ])  # fmt: skip
    text = _text(_json(served, CLIN)["review_worksheet"])
    assert "finalized annual count for 2023" in text
    assert ("How final each printing is: the 2023 and 2024 weekly tables are both provisional; CDC's finalized annual "
            "table for 2023 is a separate, later publication.") in text  # fmt: skip
    assert "CDC's finalized annual count for 2023, national row: 3200." in text
    # California: the later printing (551); New York: the first (50); Nevada: neither (2, 607, 600).
    assert ("the finalized annual count equals both printings for 0, the 2024 printing only for 1, the 2023 printing "
            "only for 1, and neither for 1") in text  # fmt: skip
    assert (
        "Not matched to CDC's finalized annual table" in text and "NEW YORK CITY" in text
    )  # unmatched, named
    for word in ("correct figure", "right one", "safer", "true figure", "more accurate"):
        assert word not in text.lower()


def test_a_part_year_worksheet_says_the_finalized_count_is_for_the_whole_year(tmp_path: Path) -> None:
    served = _serve(tmp_path, [
        *_table(2023, 10, {"OHIO": ("1", None)}, label=CLIN), *_table(2024, 10, {"OHIO": (None, "2")}, label=CLIN),
    ])  # fmt: skip
    text = _text(_json(served, CLIN)["review_worksheet"])
    assert "finalized annual count" not in text or "whole year" in text


def test_each_candidate_is_listed_for_a_reviewer_in_json_only(tmp_path: Path) -> None:
    served = _offsetting(tmp_path)
    out = _json(served)
    cands = {c["area"]: c for c in out["review_candidates"]}
    ohio = cands["OHIO"]
    assert ohio["change"] == -100 and ohio["rank_original"] == 1 and ohio["rank_later"] == 1
    assert ohio["without_this_area"].startswith("3 areas have a number in both tables")
    assert "2023 table row" in ohio["trace"] and "2024 table row" in ohio["trace"]
    assert "WISCONSIN" in cands and cands["WISCONSIN"]["change"] is None  # kept, never a zero
    reg, eng = served
    csv = revisions.compare_publications(reg, eng, condition=LEGIO, year=2023, worksheet=True)
    assert "review_candidates" not in str(csv) and "review_replay" not in str(csv)


def test_the_replay_step_is_a_study_manifest_step_for_a_fresh_client(tmp_path: Path) -> None:
    import asyncio
    import os
    from unittest import mock

    from health_data_registry import study_manifest
    from health_data_registry.query import Engine as _Engine
    from health_data_registry.registry import load_registry
    from health_data_registry.server import build_server
    from tests.test_study_manifest import _doc

    out = _json(_offsetting(tmp_path), drop_largest=[2])
    replay = out["review_replay"]
    step = replay["step"]
    assert step == {
        "tool": "compare_publications",
        "arguments": {"condition": LEGIO, "year": 2023, "week": 52, "worksheet": True, "drop_largest": [2]},
    }
    with mock.patch.dict(os.environ, {"HDR_HUB": "off"}):
        reg = load_registry()
        listed = asyncio.run(build_server(reg, _Engine(registry=reg, lake=tmp_path, hub=None)).list_tools())
    registered = {t.name: set(t.input_schema["properties"]) for t in listed}
    doc = _doc()
    doc["steps"] = [step]
    assert study_manifest.step_problems(study_manifest.load(doc), registered) == []
    assert [i["source_id"] for i in replay["inputs"]] == ["cdc_nndss_weekly"]
    assert all(set(i) == {"source_id", "retrieved_at"} for i in replay["inputs"])


def test_the_csv_worksheet_says_how_to_ask_again_with_no_codes_or_ids(tmp_path: Path) -> None:
    reg, eng = _offsetting(tmp_path)
    out = revisions.compare_publications(reg, eng, condition=LEGIO, year=2023, worksheet=True)
    text = str(out)
    assert "To ask the same question again, in this or a new session" in text
    for code in ("matched", "ambiguous_key", "cdc_nndss_weekly", "sha256", "snapshot"):
        assert code not in _text(_sheet((reg, eng)))


def test_asking_twice_gives_byte_identical_answers(tmp_path: Path) -> None:
    reg, eng = _offsetting(tmp_path)
    for fmt in ("csv", "json"):
        a = revisions.compare_publications(reg, eng, condition=LEGIO, year=2023, worksheet=True, fmt=fmt)
        b = revisions.compare_publications(reg, eng, condition=LEGIO, year=2023, worksheet=True, fmt=fmt)
        assert repr(a) == repr(b)


def test_changing_one_outlier_changes_only_that_candidates_own_figures(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    a = {c["area"]: c for c in _json(_offsetting(tmp_path / "a"))["review_candidates"]}
    b = {c["area"]: c for c in _json(_serve(tmp_path / "b", [
        *_table(2023, 52, {"OHIO": ("500", None), "MICHIGAN": ("100", None), "INDIANA": ("40", None),
                           "ILLINOIS": ("300", None), "WISCONSIN": (None, None)}, national=("940", None)),
        *_table(2024, 52, {"OHIO": (None, "480"), "MICHIGAN": (None, "198"), "INDIANA": (None, "44"),
                           "ILLINOIS": (None, "300"), "WISCONSIN": (None, "7")}, national=(None, "942")),
    ]))["review_candidates"]}  # fmt: skip
    assert a["OHIO"]["change"] == -100 and b["OHIO"]["change"] == -20
    for area in ("MICHIGAN", "INDIANA", "ILLINOIS", "WISCONSIN"):
        assert a[area]["change"] == b[area]["change"] and a[area]["trace"] == b[area]["trace"]
        assert a[area]["without_this_area"] != b[area]["without_this_area"] or a[area]["change"] is None


def test_the_prior_work_hand_off_says_plainly_when_no_index_can_be_searched(tmp_path: Path) -> None:
    text = _text(_sheet(_offsetting(tmp_path)))
    assert (
        "conference abstract index isn't available here, so no abstracts on Legionellosis are listed" in text
    )


# ------------------------------------------------------------------- #1008's review round, answered in its fix round
def test_an_area_the_finalized_table_prints_twice_is_said_never_as_no_number(tmp_path: Path) -> None:
    served = _cauris_2023(tmp_path, [_annual("California", "551"), _annual("California", "560"),
                                     _annual("Nevada", "U")])  # fmt: skip
    text = _text(_json(served, CLIN)["review_worksheet"])
    assert "because its table prints these areas more than once: CALIFORNIA" in text
    assert "prints no number for: NEVADA ('U'" in text and "None of these is counted as zero" in text
    assert "no number (" not in text.split("prints no number for:")[1].split("\n")[0]  # said once


def test_a_national_row_with_no_finalized_number_says_why(tmp_path: Path) -> None:
    served = _cauris_2023(tmp_path, [_annual("California", "551")])  # no national row in the finalized table
    text = _text(_json(served, CLIN)["review_worksheet"])
    assert (
        "CDC's finalized annual count for 2023, national row: not matched (the finalized table names" in text
    )


def test_the_replay_names_the_finalized_table_it_compares_with(tmp_path: Path) -> None:
    served = _cauris_2023(tmp_path, [_annual("California", "551"),
                                     _annual("U.S. Residents, excluding U.S. Territories", "3200")])  # fmt: skip
    inputs = _json(served, CLIN)["review_replay"]["inputs"]
    assert [i["source_id"] for i in inputs] == ["cdc_nndss_weekly", "cdc_nndss_annual_tables"]
    assert all(i["retrieved_at"] for i in inputs)


def test_the_ask_again_line_names_the_source_when_one_was_asked_for(tmp_path: Path) -> None:
    reg, eng = _offsetting(tmp_path)
    out = revisions.compare_publications(reg, eng, condition=LEGIO, year=2023, worksheet=True,
                                         source_id="cdc_nndss_weekly", locations=["Ohio", "Michigan"], fmt="json")  # fmt: skip
    assert isinstance(out, dict)
    line = next(x for x in out["review_worksheet"] if x.startswith("To ask the same question again"))
    assert "for Ohio and Michigan, from NNDSS Weekly Data, with the worksheet" in line


@pytest.mark.parametrize(
    ("answer", "says"),
    [
        (
            {"rows": [["a"], ["b"]], "columns": ["doi"]},
            "find_prior_work lists 2 conference abstracts on Legionellosis",
        ),
        (
            {"rows": [], "columns": ["doi"]},
            "found no conference abstracts on Legionellosis in the conference years",
        ),
        ({"message": "x", "refused": "index_incomplete"}, "some years are only partly indexed"),
        ({"message": "x", "refused": "index_not_built"}, "conference abstract index isn't available here"),
    ],
)
def test_the_prior_work_line_words_each_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: dict[str, Any], says: str
) -> None:
    from health_data_registry import tools

    monkeypatch.setattr(tools, "find_prior_work", lambda *a, **k: answer)
    assert says in _text(_sheet(_offsetting(tmp_path)))


def test_find_prior_works_found_answer_is_a_dict_with_rows() -> None:
    """code-review 1 said a found answer is a Result; the paged tool renders it, so the worksheet reads its rows."""
    import inspect

    from health_data_registry import tools

    assert "paged" in inspect.getsource(tools).split("def find_prior_work(")[0].rsplit("\n", 3)[-2]


def test_a_prior_work_failure_drops_only_its_own_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from health_data_registry import tools

    def broken(*a: Any, **k: Any) -> Any:
        raise OSError("the private store can't be read")

    monkeypatch.setattr(tools, "find_prior_work", broken)
    text = _text(_sheet(_offsetting(tmp_path)))
    assert "conference abstract index isn't available here" in text and "Changes by size" in text


def test_the_prior_work_index_is_read_once_across_a_multi_page_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1028: the worksheet is on page 1 only, so a later page never reads the abstract index for its prior-work
    line; the pages are the same either way, since every page is cut with the line at its longest."""
    from health_data_registry import tools

    calls: list[str] = []

    def counted(*a: Any, condition: str = "", **k: Any) -> Any:
        calls.append(condition)
        return {"rows": [["a"]], "columns": ["doi"]}

    states = ["OHIO", "MICHIGAN", "INDIANA", "ILLINOIS", "WISCONSIN", "IOWA", "MINNESOTA", "MISSOURI"]
    reg, eng = _serve(tmp_path, [
        *_table(2023, 52, {st: (str(10 + i), None) for i, st in enumerate(states)}),
        *_table(2024, 52, {st: (None, str(12 + i)) for i, st in enumerate(states)}),
    ])  # fmt: skip
    monkeypatch.setattr(tools, "find_prior_work", counted)
    monkeypatch.setenv("HDR_PAGE_CHARS", "6000")
    first = revisions.compare_publications(reg, eng, condition=LEGIO, year=2023, worksheet=True, fmt="json")
    assert isinstance(first, dict) and first["page"]["pages"] > 2, first.get("page")
    assert "find_prior_work lists 1 conference abstract on Legionellosis" in _text(first["review_worksheet"])
    assert len(calls) == 1
    for n in range(2, first["page"]["pages"] + 1):
        later = revisions.compare_publications(reg, eng, condition=LEGIO, year=2023, worksheet=True, page=n,
                                               pin=first["page"]["pin"], fmt="json")  # fmt: skip
        assert isinstance(later, dict) and "rows" in later and "review_worksheet" not in later
    assert len(calls) == 1, calls
    # The rows are cut the same way whichever page is asked: page 1 asked again gives the same rows.
    again = revisions.compare_publications(reg, eng, condition=LEGIO, year=2023, worksheet=True, page=1,
                                           pin=first["page"]["pin"], fmt="json")  # fmt: skip
    assert isinstance(again, dict) and again["rows"] == first["rows"]
