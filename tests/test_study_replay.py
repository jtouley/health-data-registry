"""Replaying a study manifest (#905, second slice): verify a replay against the recorded study and say why they
differ, in plain words a physician can read; the codes are for programs only. Synthetic data only (hard rule 5).

A difference is put down to what changed: the source (a newer copy was read), the definitions (contract or semantic
version), the analysis (steps, app revision or dependencies), the formatting only, or the values. A recorded copy
that can't be read any more (a release gone, a paging pin expired) means the study can't be checked, and a newer
copy is never used silently in its place. A refresh is a new revision that points to the original, which is kept.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from health_data_registry import study_manifest as sm
from tests.study_manifest_helpers import COLUMNS, ROWS, _doc

CODES = set(sm.REPLAY_FINDINGS)


def _replay(rows: list[list[Any]] | None = None, **input_changes: Any) -> dict[str, Any]:
    doc = _doc(rows)
    doc["inputs"][0].update(input_changes)
    return doc


def _check_plain(report: dict[str, Any]) -> str:
    text = " ".join(report["said"])
    for code in CODES:
        assert code not in text, code  # codes for programs only
    assert "toy_cases" not in text  # sources by their plain names, never ids
    return text


def test_an_identical_replay_says_so() -> None:
    report = sm.verify(_doc(), _replay())
    assert report["verdict"] == "same" and report["findings"] == []
    assert _check_plain(report) == "The replay gives exactly the recorded table."


def test_a_newer_copy_of_the_source_is_named_as_the_reason() -> None:
    newer = _replay(
        [*ROWS[:4], ["Michigan", 2024, 44, "0.44"]],
        retrieved_at="2026-12-10T00:00:00+00:00", snapshot_id="toy_cases-20261210-def456",
        release_ref="release-2026-12-10", raw_sha256=["c" * 64],
    )  # fmt: skip
    report = sm.verify(_doc(), newer, names={"toy_cases": "CDC NNDSS Weekly Data"})
    assert report["verdict"] == "different"
    assert {f["code"] for f in report["findings"]} == {"source_changed", "values_changed"}
    text = _check_plain(report)
    assert "CDC NNDSS Weekly Data was read from a newer copy" in text
    assert "1 row changed" in text and "Michigan, 2024" in text


def test_a_changed_definition_is_named() -> None:
    report = sm.verify(
        _doc(), _replay(contract_version="0.2.0"), names={"toy_cases": "CDC NNDSS Weekly Data"}
    )
    assert [f["code"] for f in report["findings"]] == ["definitions_changed"]
    text = _check_plain(report)
    assert "CDC NNDSS Weekly Data's definitions (how its figures are read) were updated" in text
    assert report["verdict"] == "same_table" and text.endswith(
        "The numbers are the same as in the recorded table."
    )


def test_a_changed_analysis_version_is_named() -> None:
    report = sm.verify(_doc(), _replay(app_revision="1" * 40))
    assert [f["code"] for f in report["findings"]] == ["analysis_changed"]
    assert "a different version of the analysis" in _check_plain(report)
    steps = _doc()
    steps["steps"][0]["arguments"]["year_end"] = 2023
    report = sm.verify(_doc(), steps)
    assert "analysis_changed" in {f["code"] for f in report["findings"]}


def test_formatting_alone_is_said_to_leave_the_numbers_alone() -> None:
    replay = _doc()
    replay["result"] = sm.assemble_result(
        columns=COLUMNS,
        row_keys=["place", "year"],
        pages=[ROWS],
        row_count=5,
        caveats=["Provisional figures."],
    )
    report = sm.verify(_doc(), replay)
    assert [f["code"] for f in report["findings"]] == ["formatting_only"]
    assert "the numbers are the same" in _check_plain(report)


def test_different_values_from_the_same_copy_are_flagged_as_a_problem_with_a_file() -> None:
    report = sm.verify(_doc(), _replay([*ROWS[:4], ["Michigan", 2024, 99, "0.99"]]))
    assert [f["code"] for f in report["findings"]] == ["values_changed_same_inputs"]
    assert "the same copy" in _check_plain(report).lower()


def test_a_missing_historic_release_is_never_silently_replaced() -> None:
    """The recorded release is gone (or the paging pin that read it expired): the replay can't check the study,
    and says so; a newer copy is not used in its place."""
    gone = _replay(replay="unavailable")
    report = sm.verify(_doc(), gone, names={"toy_cases": "CDC NNDSS Weekly Data"})
    assert report["verdict"] == "cannot_check"
    assert [f["code"] for f in report["findings"]] == ["release_missing"]
    text = _check_plain(report)
    assert "can't be read any more" in text and "a newer copy was not used in its place" in text


def test_an_exact_replay_that_read_another_copy_is_not_a_replay() -> None:
    swapped = _replay(snapshot_id="toy_cases-20261210-def456", retrieved_at="2026-12-10T00:00:00+00:00")
    report = sm.verify(_doc(), swapped)
    assert report["findings"][0]["code"] == "source_changed"
    assert report["verdict"] == "same_table"  # another copy, though it happens to give the same table


def test_missing_reordered_and_duplicated_pages_are_caught_before_verifying() -> None:
    with pytest.raises(sm.StudyManifestError, match="a page is missing"):
        sm.assemble_result(columns=COLUMNS, row_keys=["place", "year"], pages=[ROWS[:3]], row_count=5)
    with pytest.raises(sm.StudyManifestError, match="read twice"):
        sm.assemble_result(columns=COLUMNS, row_keys=["place", "year"], pages=[ROWS, ROWS[:2]], row_count=5)
    reordered = _doc()
    reordered["result"] = sm.assemble_result(
        columns=COLUMNS, row_keys=["place", "year"], pages=[ROWS[2:], ROWS[:2]], row_count=5
    )
    assert sm.verify(_doc(), reordered)["verdict"] == "same"


def test_a_refresh_is_a_new_revision_and_the_original_is_kept() -> None:
    original = _doc()
    before = copy.deepcopy(original)
    newer = _replay([*ROWS[:4], ["Michigan", 2024, 44, "0.44"]], snapshot_id="toy_cases-20261210-def456")
    revised = sm.new_revision(original, newer)
    assert original == before  # untouched
    assert revised["revision_of"] == sm.digest(original)
    assert sm.load(revised)["result"] == sm.load(newer)["result"]
    assert sm.digest(revised) != sm.digest(original)


def test_a_restricted_input_compares_by_count_and_hash_only() -> None:
    def restricted(rows: list[list[Any]]) -> dict[str, Any]:
        doc = _doc(rows)
        doc["inputs"][0].update(redistribution=False, licence="WHO-dataset-terms", replay="re_query_required")
        doc["result"]["rows"] = None
        return doc

    same = sm.verify(restricted(ROWS), restricted(ROWS))
    assert same["verdict"] == "same"
    other = sm.verify(restricted(ROWS), restricted([*ROWS[:4], ["Michigan", 2024, 44, "0.44"]]))
    # Only the hash differs: the rows can't be compared, so nothing is said about the numbers or a changed file.
    assert [f["code"] for f in other["findings"]] == ["rows_not_compared"]
    text = _check_plain(other)
    assert "only their number and a fingerprint could be compared" in text
    assert "numbers changed" not in text and "changed after it was made" not in text


def test_a_manifest_written_at_0_1_0_still_loads_and_verifies() -> None:
    """0.2.0 only adds the optional revision_of: a 0.1.0 manifest stays valid in the same major version."""
    old = _doc()
    old["schema_version"] = "0.1.0"
    assert sm.verify(old, _doc())["verdict"] == "same"


# Fix round (#963): each test below reproduces a posted finding.


def test_a_source_the_replay_did_not_read_is_not_a_missing_copy() -> None:
    replay = _doc()
    replay["inputs"][0]["source_id"] = "other_cases"
    report = sm.verify(_doc(), replay, names={"toy_cases": "CDC NNDSS Weekly Data"})
    assert report["verdict"] == "cannot_check"
    assert [f["code"] for f in report["findings"]] == ["source_not_read"]
    text = _check_plain(report)
    assert "The replay didn't read CDC NNDSS Weekly Data" in text and "can't be read any more" not in text


def test_a_missing_copy_points_to_a_new_revision() -> None:
    report = sm.verify(_doc(), _replay(replay="unavailable"))
    assert "save it as a new revision" in _check_plain(report)


def test_a_source_only_the_replay_read_is_reported() -> None:
    replay = _doc([*ROWS[:4], ["Michigan", 2024, 44, "0.44"]])
    extra = copy.deepcopy(replay["inputs"][0])
    extra.update(source_id="pop_denominators", publisher="US Census Bureau")
    replay["inputs"].append(extra)
    report = sm.verify(_doc(), replay)
    codes = [f["code"] for f in report["findings"]]
    assert codes[0] == "source_added" and "values_changed_same_inputs" not in codes
    assert "The replay also read US Census Bureau" in _check_plain(report)


def test_reordered_columns_with_the_same_values_are_formatting_only() -> None:
    order = [2, 0, 1, 3]
    columns = [COLUMNS[i] for i in order]
    rows = [[r[i] for i in order] for r in ROWS]
    replay = _doc()
    replay["result"] = sm.assemble_result(
        columns=columns, row_keys=["place", "year"], pages=[rows], row_count=5
    )
    report = sm.verify(_doc(), replay)
    assert [f["code"] for f in report["findings"]] == ["formatting_only"]


def test_a_restricted_result_names_a_change_in_its_row_count() -> None:
    def restricted(rows: list[list[Any]], count: int) -> dict[str, Any]:
        doc = _doc()
        doc["inputs"][0].update(redistribution=False, licence="WHO-dataset-terms", replay="re_query_required")
        doc["result"] = sm.assemble_result(
            columns=COLUMNS, row_keys=["place", "year"], pages=[rows], row_count=count
        )
        doc["result"]["rows"] = None
        return doc

    report = sm.verify(restricted(ROWS, 5), restricted(ROWS[:4], 4))
    assert "(5 rows then, 4 now)" in _check_plain(report)


def test_an_older_copy_reads_in_plain_english() -> None:
    report = sm.verify(
        _doc(), _replay(retrieved_at="2026-11-01T00:00:00+00:00", snapshot_id="toy_cases-older")
    )
    assert "was read from an older copy" in _check_plain(report)


def test_two_sources_from_one_publisher_are_told_apart() -> None:
    doc = _doc()
    second = copy.deepcopy(doc["inputs"][0])
    second["source_id"] = "toy_deaths"
    doc["inputs"].append(second)
    replay = copy.deepcopy(doc)
    for x in replay["inputs"]:
        x["replay"] = "unavailable"
    text = _check_plain(sm.verify(doc, replay))
    assert "(the study's source 1 of 2)" in text and "(the study's source 2 of 2)" in text


def test_changed_values_name_columns_in_plain_words() -> None:
    newer = _replay([*ROWS[:4], ["Michigan", 2024, 44, "0.44"]], snapshot_id="toy_cases-newer")
    text = _check_plain(sm.verify(_doc(), newer))
    assert "rate per 100k 0.41 → 0.44" in text and "rate_per_100k" not in text
