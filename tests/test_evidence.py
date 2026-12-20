"""The evidence table for one structured abstract (#906, first slice): every number in a sentence traced to the
result it came from, and every result to its source rows and calculation. Synthetic figures only (hard rule 5).

The example: one count published twice (CDC's weekly table, then the finalized annual table), the difference
between the two, and a rate with its denominator. Results are recomputed from their inputs before rounding. A review
checklist shows a number attached to the wrong row, a dropped qualifier, an unsupported causal claim and a missing
citation, and keeps "supported by the checks" apart from "verified by a person": a human sign-off is never automatic.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from health_data_registry import evidence as ev

STUDY = "sha256:" + "1" * 64  # the study manifest the rows come from (#905)


def _table() -> dict[str, Any]:
    return {
        "results": [
            {
                "id": "weekly_2023",
                "kind": "source_value",
                "label": "Clinical C. auris cases, Michigan, 2023, as the last weekly table printed it",
                "value": "30", "places": 0, "display": "30", "units": "cases", "period": "2023",
                "place": "Michigan", "population": "Reported clinical cases, all ages",
                "sources": [{"study": STUDY, "row": ["Michigan", 2023, "weekly"], "column": "cases"}],
                "qualifiers": ["provisional"], "uncertainty": {"kind": "none"}, "review": "unreviewed",
            },
            {
                "id": "annual_2023",
                "kind": "source_value",
                "label": "Clinical C. auris cases, Michigan, 2023, in the finalized annual table",
                "value": "33", "places": 0, "display": "33", "units": "cases", "period": "2023",
                "place": "Michigan", "population": "Reported clinical cases, all ages",
                "sources": [{"study": STUDY, "row": ["Michigan", 2023, "annual"], "column": "cases"}],
                "qualifiers": [], "uncertainty": {"kind": "none"}, "review": "unreviewed",
            },
            {
                "id": "population_2023",
                "kind": "source_value",
                "label": "Michigan resident population, July 1, 2023",
                "value": "10037261", "places": 0, "display": "10,037,261", "units": "people", "period": "2023",
                "place": "Michigan", "population": "All residents",
                "sources": [{"study": STUDY, "row": ["Michigan", 2023], "column": "population"}],
                "qualifiers": [], "uncertainty": {"kind": "none"}, "review": "unreviewed",
            },
            {
                "id": "difference",
                "kind": "difference",
                "label": "Annual minus weekly count",
                "inputs": ["annual_2023", "weekly_2023"], "formula": "annual_2023 - weekly_2023",
                "value": "3", "places": 0, "display": "3", "units": "cases", "period": "2023",
                "place": "Michigan", "population": "Reported clinical cases, all ages",
                "sources": [], "qualifiers": [], "uncertainty": {"kind": "none"}, "review": "unreviewed",
            },
            {
                "id": "rate",
                "kind": "rate",
                "label": "Crude rate per 100,000, annual count",
                "inputs": ["annual_2023", "population_2023"], "per": 100000,
                "formula": "annual_2023 / population_2023 x 100,000",
                "value": "0.328775", "places": 2, "display": "0.33", "units": "per 100,000", "period": "2023",
                "place": "Michigan", "population": "All residents",
                "sources": [], "qualifiers": [],
                "uncertainty": {"kind": "analyst", "method": "exact Poisson", "lower": "0.23", "upper": "0.46"},
                "review": "unreviewed",
            },
        ],
        "claims": [
            {"id": "c1", "section": "Results", "kind": "fact", "results": ["weekly_2023", "annual_2023"],
             "text": "Michigan reported 30 provisional clinical C. auris cases in 2023 in weekly tables and 33 in "
                     "the finalized annual table."},
            {"id": "c2", "section": "Results", "kind": "fact", "results": ["difference"],
             "text": "The annual table counted 3 more cases than the provisional weekly tables."},
            {"id": "c3", "section": "Results", "kind": "fact", "results": ["rate"],
             "text": "The crude rate was 0.33 per 100,000 residents (95% CI 0.23 to 0.46)."},
        ],
    }  # fmt: skip


def _review(table: dict[str, Any]) -> dict[str, dict[str, Any]]:
    out = ev.review(table)
    return {c["id"]: c for c in out["claims"]}


def _codes(claim: dict[str, Any]) -> set[str]:
    return {i["code"] for i in claim["items"]}


def _plain(text: str) -> None:
    for code in ev.CHECK_CODES:
        assert code not in text, code


def test_the_example_is_supported_by_the_checks_but_not_verified() -> None:
    claims = _review(_table())
    for c in claims.values():
        assert c["status"] == "supported" and c["items"] == [], c
    assert "checks" in claims["c1"]["said"] and "a person" in claims["c1"]["said"]  # not verified yet
    _plain(claims["c1"]["said"])


def test_calculated_results_are_recomputed_before_rounding() -> None:
    table = _table()
    rate = next(r for r in table["results"] if r["id"] == "rate")
    rate["value"] = "0.33"  # the rounded figure stored as if exact
    problems = ev.check_results(table)
    assert [p["code"] for p in problems] == ["recompute_mismatch"]
    assert "0.328775" in problems[0]["say"]
    rate["value"], rate["display"] = "0.328775", "0.32"  # rounded the wrong way
    assert [p["code"] for p in ev.check_results(table)] == ["rounding_mismatch"]


def test_a_number_attached_to_the_wrong_row_is_visible() -> None:
    table = _table()
    table["claims"][2]["text"] = (  # 30 is the weekly count; the rate is calculated from the annual 33
        "The crude rate was 0.33 per 100,000 residents (95% CI 0.23 to 0.46), from 30 cases."
    )
    claim = _review(table)["c3"]
    assert claim["status"] == "incomplete" and _codes(claim) == {"wrong_row"}
    assert "weekly" in claim["items"][0]["say"]


def test_a_number_with_no_result_is_visible() -> None:
    table = _table()
    table["claims"][1]["text"] = "The annual table counted 4 more cases than the provisional weekly tables."
    assert _codes(_review(table)["c2"]) == {"unlinked_number"}


def test_a_dropped_suppression_or_provisional_qualifier_is_visible() -> None:
    table = _table()
    table["claims"][0]["text"] = table["claims"][0]["text"].replace("provisional ", "")
    claim = _review(table)["c1"]
    assert _codes(claim) == {"qualifier_dropped"} and "provisional" in claim["items"][0]["say"]


def test_a_causal_explanation_needs_its_own_evidence_and_a_person() -> None:
    table = _table()
    table["claims"].append(
        {"id": "c4", "section": "Conclusions", "kind": "interpretation", "results": ["difference"],
         "text": "Reporting delays explain the 3 cases added after the provisional weekly tables."}
    )  # fmt: skip
    claim = _review(table)["c4"]
    assert _codes(claim) == {"unsupported_interpretation"}
    table["claims"][-1]["support"] = ["doi:10.0000/synthetic-delay-study"]
    claim = _review(table)["c4"]
    assert (
        claim["status"] == "needs_human_review" and claim["items"] == []
    )  # never "supported" by the checks alone


def test_a_result_without_a_citation_is_visible() -> None:
    table = _table()
    table["results"][0]["sources"] = []
    claim = _review(table)["c1"]
    assert "missing_citation" in _codes(claim)


def test_human_sign_off_is_recorded_never_inferred() -> None:
    table = _table()
    table["claims"][2]["review"] = "human_verified"
    assert _review(table)["c3"]["status"] == "supported"  # a bare flag, with no record of what was signed
    table["claims"][2]["signed_off"] = ev.sign_off(table["claims"][2])
    claims = _review(table)
    assert claims["c3"]["status"] == "human_verified" and claims["c2"]["status"] == "supported"
    table["claims"][2]["text"] = "The crude rate was 0.35 per 100,000 residents (95% CI 0.23 to 0.46)."
    assert _review(table)["c3"]["status"] == "incomplete"  # a sign-off never hides a problem found later


@pytest.mark.parametrize(
    ("change", "results", "claims"),
    [
        (("weekly_2023", "value", "31"), {"weekly_2023", "difference"}, {"c1", "c2"}),  # a source value
        (
            ("annual_2023", "population", "Confirmed cases"),
            {"annual_2023", "difference", "rate"},
            {"c1", "c2", "c3"},
        ),
        (("population_2023", "period", "2022"), {"population_2023", "rate"}, {"c3"}),  # a date range
        (
            ("weekly_2023", "place", "Detroit"),
            {"weekly_2023", "difference"},
            {"c1", "c2"},
        ),  # geographic scope
    ],
)
def test_a_change_names_exactly_the_results_and_claims_to_review(
    change: tuple[str, str, str], results: set[str], claims: set[str]
) -> None:
    before = _table()
    after = copy.deepcopy(before)
    rid, field, value = change
    next(r for r in after["results"] if r["id"] == rid)[field] = value
    got = ev.affected(before, after)
    assert set(got["results"]) == results and set(got["claims"]) == claims


def test_uncertainty_says_whose_interval_it_is() -> None:
    results = {r["id"]: r for r in _table()["results"]}
    assert (
        ev.uncertainty_words(results["rate"]) == "95% interval calculated here (exact Poisson): 0.23 to 0.46"
    )
    assert ev.uncertainty_words(results["weekly_2023"]) == "no interval was supplied"
    published = dict(results["rate"], uncertainty={"kind": "publisher", "lower": "0.2", "upper": "0.5"})
    assert ev.uncertainty_words(published) == "95% interval published by the source: 0.2 to 0.5"


def test_a_calculation_that_cannot_be_redone_is_named() -> None:
    table = _table()
    results = {r["id"]: r for r in table["results"]}
    results["difference"]["inputs"] = ["annual_2023", "gone"]
    results["rate"]["kind"] = "standardised_rate"
    codes = {p["code"] for p in ev.check_results(table)}
    assert codes == {"missing_input", "unknown_calculation"}
    for p in ev.check_results(table):
        _plain(p["say"])


def test_a_sentence_must_link_results_the_table_holds() -> None:
    table = _table()
    table["claims"][1]["results"] = []
    table["claims"][2]["results"] = ["rate", "nowhere"]
    claims = _review(table)
    assert "missing_citation" in _codes(claims["c2"])
    assert _codes(claims["c3"]) == {"unknown_result"}


def test_a_missing_source_row_shows_on_every_claim_calculated_from_it() -> None:
    table = _table()
    table["results"][2]["sources"] = []  # the population
    claims = _review(table)
    assert _codes(claims["c3"]) == {"missing_citation"} and claims["c1"]["status"] == "supported"


def test_digits_inside_names_are_not_numbers() -> None:
    table = _table()
    table["claims"][1]["text"] = (
        "The annual table counted 3 more cases than the provisional weekly tables, none of the C3 clade or H5N1."
    )
    assert _review(table)["c2"]["status"] == "supported"


def test_a_changed_sentence_is_named_for_review() -> None:
    before = _table()
    after = copy.deepcopy(before)
    after["claims"][2]["text"] = "The crude rate was 0.33 per 100,000."
    assert ev.affected(before, after) == {"results": [], "claims": ["c3"]}


def test_an_interval_without_a_method_still_says_whose() -> None:
    result = {"uncertainty": {"kind": "analyst", "lower": "1", "upper": "2", "level": "90"}}
    assert ev.uncertainty_words(result) == "90% interval calculated here: 1 to 2"


@pytest.mark.parametrize("kind", [None, "conclusion"])
def test_a_claim_not_marked_a_fact_is_read_as_an_interpretation(kind: str | None) -> None:
    table = _table()
    table["claims"][1]["kind"] = kind
    assert _codes(_review(table)["c2"]) == {"unsupported_interpretation"}


def test_a_sign_off_is_for_one_wording() -> None:
    table = _table()
    claim = table["claims"][2]
    claim["review"], claim["signed_off"] = "human_verified", ev.sign_off(claim)
    claim["text"] = "The crude rate was only 0.33 per 100,000 residents (95% CI 0.23 to 0.46)."
    out = _review(table)["c3"]
    assert out["status"] == "supported" and "earlier wording" in out["said"]


def test_a_shown_figure_is_rounded_from_the_exact_result() -> None:
    table = _table()
    rate = next(r for r in table["results"] if r["id"] == "rate")
    table["results"][2]["value"], table["results"][2]["display"] = (
        "10157000",
        "10,157,000",
    )  # rate 0.324899...
    rate["value"], rate["display"] = "0.325", "0.33"  # rounded twice: 0.3248 → 0.325 → 0.33
    assert [p["code"] for p in ev.check_results(table)] == ["rounding_mismatch"]
    rate.pop("places")
    rate["value"] = "0.33"  # with no places, the shown figure's own places count
    assert [p["code"] for p in ev.check_results(table)] == ["recompute_mismatch"]


def test_a_negative_difference_can_be_said_either_way() -> None:
    table = _table()
    diff = next(r for r in table["results"] if r["id"] == "difference")
    diff["inputs"], diff["value"], diff["display"] = ["weekly_2023", "annual_2023"], "-3", "-3"
    table["claims"][1]["text"] = "The provisional weekly tables counted 3 fewer cases."
    assert _review(table)["c2"]["status"] == "supported"
    table["claims"][1]["text"] = "The provisional weekly count differed by −3 cases."
    assert _review(table)["c2"]["status"] == "supported"
    table["claims"][1]["text"] = "The provisional weekly count differed by −4 cases."
    assert _codes(_review(table)["c2"]) == {"unlinked_number"}


def test_a_flag_on_an_input_carries_to_what_is_calculated_from_it() -> None:
    table = _table()
    table["claims"][1]["text"] = "The annual table counted 3 more cases."
    claim = _review(table)["c2"]
    assert _codes(claim) == {"qualifier_dropped"} and "weekly" in claim["items"][0]["say"]


def test_null_fields_read_as_empty_and_never_crash() -> None:
    table = _table()
    table["results"][0]["qualifiers"] = None
    table["results"][3]["inputs"] = None
    table["claims"][1]["results"] = None
    table["claims"][0]["support"] = None
    claims = _review(table)
    assert "missing_input" in {p["code"] for p in ev.check_results(table)}
    assert "missing_citation" in _codes(claims["c2"])
    assert ev.affected(table, table) == {"results": [], "claims": []}


def test_numbers_written_without_a_leading_zero_or_after_a_comma_are_read() -> None:
    table = _table()
    table["claims"][2]["text"] = "The crude rate was .45 per 100,000 residents (95% CI 0.23 to 0.46)."
    assert _codes(_review(table)["c3"]) == {"unlinked_number"}
    table["claims"][0]["text"] = (
        "Michigan reported 30 provisional clinical C. auris cases in 2023 in weekly tables and 33,31 in the "
        "finalized annual table."
    )
    assert _codes(_review(table)["c1"]) == {"unlinked_number"}


def test_a_result_id_used_twice_is_named() -> None:
    table = _table()
    table["results"].append(dict(table["results"][4], value="0.5"))
    codes = [p["code"] for p in ev.check_results(table)]
    assert codes == ["duplicate_result"]
    assert "duplicate_result" in _codes(_review(table)["c3"])


def test_a_rate_may_give_its_own_count_and_population() -> None:
    table = _table()
    table["claims"][2]["text"] = (
        "There were 33 cases among 10,037,261 residents, 0.33 per 100,000 (95% CI 0.23 to 0.46)."
    )
    assert _review(table)["c3"]["status"] == "supported"


def test_missing_figures_are_said_in_words_never_as_none() -> None:
    table = _table()
    table["results"][0]["value"] = None
    table["results"][2]["display"] = None
    rate = next(r for r in table["results"] if r["id"] == "rate")
    rate["uncertainty"] = {"kind": "publisher"}
    says = [p["say"] for p in ev.check_results(table)]
    assert says and not any("None" in s for s in says), says
    assert "10,037,261" in " ".join(says)  # grouped as a physician reads it
    assert "None" not in ev.uncertainty_words(rate)


def test_a_recomputed_count_is_written_in_full() -> None:
    table = _table()
    table["results"][2]["value"], table["results"][2]["display"] = "10037261", "10,037,261"
    table["results"].append(
        {"id": "pop_sum", "kind": "difference", "label": "Population check", "inputs": ["population_2023", "annual_2023"],
         "value": "10037200", "places": 0, "display": "10,037,200", "sources": [], "qualifiers": []}
    )  # fmt: skip
    say = next(p["say"] for p in ev.check_results(table) if p["code"] == "recompute_mismatch")
    assert "10,037,228" in say and "e+" not in say


def test_a_claim_missing_its_kind_is_told_how_to_fix_it() -> None:
    table = _table()
    del table["claims"][1]["kind"]
    item = _review(table)["c2"]["items"][0]
    assert "isn't marked as a statement of fact" in item["say"]
