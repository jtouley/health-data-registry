"""scripts/source_check.py's own logic, with every command and fetch stood in for: offline."""

from __future__ import annotations

import functools
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path

import pytest

from health_data_registry.registry import Registry, load_registry
from scripts import source_check as check

# A stored source with a fixture and a place column, so every step of the run has something to do.
SOURCE = "cdc_nndss_weekly"


class Commands:
    """Stands in for every subprocess: records them, and fails those whose words hold one of `failing`."""

    def __init__(self, *failing: str) -> None:
        self.failing = failing
        self.ran: list[str] = []

    def __call__(self, cmd: Sequence[str], env: Mapping[str, str], cwd: Path) -> tuple[int, str]:
        said = " ".join(cmd)
        self.ran.append(said)
        if any(word in said for word in self.failing):
            return 1, "FAIL it could not be reached\n"
        if said.startswith("git status"):
            return 0, f"?? catalog/{SOURCE}.yaml\n M transform/models/staging/_raw_sources.yml\n"
        return 0, "1 passed\n"


@functools.cache
def _registry() -> Registry:
    """One load for the module: no test changes it."""
    return load_registry(check.ROOT)


def _check(tmp_path: Path, commands: Commands) -> check.Check:
    run = check.Check(check.ROOT, [SOURCE], commands)
    run.registry = _registry()
    run.lake = tmp_path  # empty: nothing has been read
    return run


def test_an_id_with_no_files_names_the_three_to_write(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    commands = Commands()
    assert check.Check(tmp_path, ["new_source"], commands).all() == 1
    out = capsys.readouterr().out
    for path in ("catalog/new_source.yaml", "contracts/new_source.odcs.yaml", "semantic/new_source.yaml"):
        assert path in out
    assert "FAIL files new_source" in out
    assert commands.ran == []


def test_every_step_runs_and_a_clean_run_exits_0(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    commands = Commands()
    assert _check(tmp_path, commands).all() == 0
    out = capsys.readouterr().out
    for name in ("generate", "validate", "contract versions", "tests", f"live read {SOURCE}", "routing"):
        assert f"PASS {name}" in out
    assert "PASS dbt" in out
    built = next(c for c in commands.ran if " build " in c)
    assert f"+fct_{SOURCE}" in built and "--indirect-selection cautious" in built
    assert "census" not in "\n".join(c for c in commands.ran if "refresh" in c)
    assert f"written by you: catalog/{SOURCE}.yaml" in out
    ran = "\n".join(commands.ran)
    for word in ("transform_gen", "contract-versions", f"refresh {SOURCE}", "check-contracts --source", "-k"):
        assert word in ran
    assert "eval/sealed" not in ran


def test_a_source_with_its_own_tests_has_them_run(tmp_path: Path) -> None:
    own = "cdc_nvsn_positivity"
    assert (check.ROOT / f"tests/test_source_{own}.py").is_file()
    commands = Commands()
    run = _check(tmp_path, commands)
    run.ids = [own, SOURCE]
    run.tests()
    assert f"tests/test_source_{own}.py" in commands.ran[0]
    assert f"tests/test_source_{SOURCE}.py" not in commands.ran[0]  # it has none


def test_a_failed_fetch_is_one_fail_line_and_the_rest_goes_on(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    commands = Commands(f"refresh {SOURCE}")
    assert _check(tmp_path, commands).all() == 1
    out = capsys.readouterr().out
    assert out.count(f"FAIL live read {SOURCE}") == 1
    assert f"failed: live read {SOURCE}" in out
    assert "PASS tests" in out and "PASS answers" in out
    assert not any("check-contracts" in c for c in commands.ran)


def test_a_question_is_asked_at_each_level_the_data_holds() -> None:
    held = check.held_places(
        [("Ohio", "US-39"), ("Michigan", "US-26"), ("Wayne", "US-26163"), ("United States", "USA")]
    )
    assert held == {"nation": "United States", "state": "Michigan", "county": "Wayne"}
    assert check.place_questions(["Pertussis", "Pertussis"], held) == [
        ("Pertussis", ["United States"]),
        ("Pertussis", ["Michigan"]),
        ("Pertussis", ["Wayne"]),  # no city is held, so none is asked
    ]


def test_a_place_is_keyed_by_the_contract_s_places_first() -> None:
    nndss = _registry().get(SOURCE)
    assert check.place_key(nndss, "US RESIDENTS") == "USA"
    assert check.place_key(nndss, "Ohio") == "US-39"
    assert check.place_key(nndss, "Nowhere") is None
    assert check.place_key(nndss, "Alcona County, Michigan") is None  # not Michigan


def test_an_existing_source_with_no_data_here_is_named_as_not_compared(tmp_path: Path) -> None:
    others = replace(_registry(), datasets={k: v for k, v in _registry().datasets.items() if k != SOURCE})
    assert "cdc_nndss_annual_tables" in check.not_compared(others, tmp_path, _registry().get(SOURCE))


def test_a_source_that_answers_none_of_its_questions_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[int] = []
    monkeypatch.setattr(check, "_ask_series", lambda sides, *_a: bool(asked.append(len(sides))))
    monkeypatch.setattr(check, "ranking_lines", lambda *_a: "")
    monkeypatch.setattr(check, "suggest", lambda *_a: {})
    monkeypatch.setattr(check, "search", lambda *_a: {})
    monkeypatch.setattr("eval.routing_rank.ranked_ids", lambda *_a: [])
    assert check.answers(_registry(), tmp_path, [SOURCE, "ahead_ehe_indicators"]) == 1
    out = capsys.readouterr().out
    assert asked == [2, 1]  # stored: without it and with it; read live only: by itself
    assert f"NO FIGURES: get_series returned no row of {SOURCE}" in out and "NOT COMPARED" in out


def test_only_what_the_new_source_did_to_others_is_reported() -> None:
    columns = ["source_id", "location", "year", "value"]
    before = check.summarise({"columns": columns, "rows": [["old", "Michigan", 2024, 3]]}, ["new"])
    beside = check.summarise(
        {"columns": columns, "rows": [["old", "Michigan", 2024, 3], ["new", "Michigan", 2025, 4]]}, ["new"]
    )
    assert check.answer_changes(before, beside, ["new"]) == []
    ahead = check.summarise({"columns": columns, "rows": [["new", "Michigan", 2025, 4]]}, ["new"])
    assert check.answer_changes(before, ahead, ["new"]) == [
        "CHANGED: another source's rows differ (was 1 row(s))",
        "CHANGED: now reaches new first (was old)",
    ]
    assert check.show_answer(ahead) == ["  new: 1 row(s); latest Michigan, 2025: 4"]


def test_an_answer_too_long_to_read_whole_is_never_reported_as_a_change() -> None:
    columns = ["source_id", "location", "year", "value"]
    before = check.summarise({"columns": columns, "rows": [["old", "Michigan", 2024, 3]]}, ["new"])
    part = check.summarise({"columns": columns, "rows": [["old", "Ohio", 2024, 5]], "cut": True}, ["new"])
    assert [c.split(":")[0] for c in check.answer_changes(before, part, ["new"])] == ["NOT COMPARED"]
    ahead = check.summarise(
        {"columns": columns, "rows": [["new", "Michigan", 2025, 4]], "cut": True}, ["new"]
    )
    said = [c.split(":")[0] for c in check.answer_changes(before, ahead, ["new"])]
    assert said == ["NOT COMPARED", "CHANGED"]  # which source comes first is on page 1


def test_a_refusal_is_shown_with_its_note() -> None:
    answer = check.summarise({"message": "Not by place.", "refused": "no_place_breakdown"}, ["new"])
    assert check.show_answer(answer) == ["  no rows (no_place_breakdown)", "  note: Not by place."]


def test_a_new_source_that_reaches_a_question_first_is_marked() -> None:
    assert "CHANGED (was old)" in check.ranking_lines("q", ["old"], ["new", "old"], "search_datasets")
    assert "CHANGED" not in check.ranking_lines("q", ["old"], ["old", "new"], "search_datasets")


def test_a_rule_fails_the_live_read_only_when_it_is_more_than_a_warning() -> None:
    warned = {"results": [{"test": "a", "status": "warn", "severity": "warn", "observed": 1}]}
    assert not check.print_rules(warned)
    assert check.print_rules({"results": [{"test": "b", "status": "fail", "severity": "error"}]})
    assert check.print_rules({"rule_errors": [{"test": "c", "error": "no such column"}]})


def test_the_tests_it_runs_exist_and_pick_the_new_sources() -> None:
    for path in (*check.PER_SOURCE_TESTS, *check.CATALOG_TESTS):
        assert (check.ROOT / path).is_file(), path
    said = check.test_expression(["a_b", "c_d"])
    assert said.startswith("a_b or c_d or ") and "test_publish" in said
    assert "test_model_completeness" not in said  # picked by the ids, not whole
    for case in check.CATALOG_CASES:
        path, name = case.split("::")
        assert name in said and name in (check.ROOT / path).read_text(encoding="utf-8"), case


def test_a_series_that_needs_words_is_also_asked_with_them() -> None:
    nndss = _registry().get(SOURCE).semantic.series[0]
    gated = nndss.model_copy(update={"condition": "CLABSI", "asked_with": ["SIR", "HAI"]})
    assert check.asked_conditions([gated]) == ["CLABSI", "CLABSI SIR"]
    open_already = gated.model_copy(
        update={"condition": "Vaccine effectiveness", "asked_with": ["effectiveness"]}
    )
    assert check.asked_conditions([open_already]) == ["Vaccine effectiveness"]


def test_a_place_the_data_holds_and_the_answer_lacks_is_flagged() -> None:
    nothing = {"sources": [], "refused": None}
    held = {"nation": "All US", "state": "Ohio"}
    assert "All US" in check.held_but_not_returned(["United States"], held, nothing, "new")[0]
    assert check.held_but_not_returned(["Ohio"], held, nothing, "new")
    assert check.held_but_not_returned(["Ohio"], held, {"sources": ["new"], "refused": None}, "new") == []
    assert check.held_but_not_returned([], held, nothing, "new") == []
    not_reached = {"sources": [], "refused": "unknown_condition"}  # the words reach no series at all
    assert check.held_but_not_returned(["Ohio"], held, not_reached, "new") == []
