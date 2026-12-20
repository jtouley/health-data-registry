"""The evidence table (#906): every number in a structured abstract traced to its source rows and calculation.

Synthetic data only: two printings of one running total, their difference, and a rate with its denominator.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from health_data_registry import evidence_table as et


def _source(rid: str, value: str, shown: str, column: str, **extra: Any) -> dict[str, Any]:
    result: dict[str, Any] = {
        "id": rid,
        "value": value,
        "shown": shown,
        "precision": 0,
        "unit": "cases",
        "period": "2023, MMWR weeks 1-52",
        "population": "Synthetic State",
        "definition": "Synthetic fever, confirmed cases",
        "formula": {"op": "source"},
        "sources": [
            {
                "source_id": "synthetic_weekly",
                "row": {"reporting_area": "Synthetic State", "mmwr_week": "52"},
                "column": column,
                "release": "synthetic-release-1",
            }
        ],
        "interval": {"kind": "none"},
        "qualifiers": [],
    }
    result.update(extra)
    return result


def _table() -> dict[str, Any]:
    return {
        "schema": "hdr.evidence-table",
        "schema_version": "0.1.0",
        "rounding": "half_up",
        "results": [
            _source(
                "first_print",
                "1200",
                "1,200",
                "cum_2023",
                qualifiers=[{"code": "provisional", "phrase": "provisional"}],
            ),
            _source("second_print", "1234", "1,234", "cum_2023_in_2024"),
            {
                "id": "revision",
                "shown": "34",
                "precision": 0,
                "unit": "cases",
                "period": "2023, MMWR weeks 1-52",
                "population": "Synthetic State",
                "definition": "Synthetic fever, confirmed cases",
                "formula": {"op": "difference", "of": ["second_print", "first_print"]},
                "interval": {"kind": "none"},
                "qualifiers": [],
            },
            _source(
                "population",
                "987654",
                "987,654",
                "population",
                unit="people",
                definition="Resident population, July 1 estimate",
                period="2023",
                sources=[
                    {
                        "source_id": "synthetic_population",
                        "row": {"state": "Synthetic State", "year": "2023"},
                        "column": "population",
                        "release": "synthetic-pop-1",
                    }
                ],
            ),
            {
                "id": "rate",
                "shown": "124.9",
                "precision": 1,
                "unit": "per 100,000 people",
                "period": "2023",
                "population": "Synthetic State",
                "definition": "Synthetic fever, confirmed cases",
                "formula": {
                    "op": "rate",
                    "count": "second_print",
                    "population": "population",
                    "per": "100000",
                },
                "interval": {
                    "kind": "calculated",
                    "method": "exact Poisson 95%",
                    "lower": "118.1",
                    "upper": "132.0",
                },
                "qualifiers": [],
            },
        ],
        "claims": [
            {
                "id": "counts",
                "text": "The provisional count was 1,200 cases; the next year's table printed 1,234.",
                "numbers": [
                    {"shown": "1,200", "result": "first_print"},
                    {"shown": "1,234", "result": "second_print"},
                ],
                "citations": ["Synthetic agency, weekly table 2023 and 2024"],
            },
            {
                "id": "difference",
                "text": "The later printing was 34 cases higher than the provisional figure.",
                "numbers": [{"shown": "34", "result": "revision"}],
                "citations": ["Synthetic agency, weekly table 2023 and 2024"],
            },
            {
                "id": "rate_claim",
                "text": "That is 124.9 cases per 100,000 people (95% CI 118.1-132.0).",
                "numbers": [{"shown": "124.9", "result": "rate"}],
                "citations": ["Synthetic agency; synthetic population estimates"],
            },
        ],
    }


def _codes(findings: list[dict[str, str]]) -> list[tuple[str, str]]:
    return [(f["id"], f["code"]) for f in findings]


def test_the_synthetic_abstract_passes_every_check() -> None:
    table = et.load(_table())
    assert et.review(table) == []
    assert et.status(table) == {"counts": "checked", "difference": "checked", "rate_claim": "checked"}


def test_recompute_works_from_the_unrounded_inputs() -> None:
    table = et.load(_table())
    exact = et.recompute(table)
    assert str(exact["revision"]) == "34"
    assert et.shown(exact["rate"], 1, "half_up") == "124.9"


def test_rounding_inputs_first_would_give_another_figure() -> None:
    doc = _table()
    doc["results"] = [
        _source("a", "10.26", "10.3", "x", precision=1, unit="percent"),
        _source("b", "10.14", "10.1", "y", precision=1, unit="percent"),
        {
            "id": "gap",
            "shown": "0.1",
            "precision": 1,
            "unit": "percentage points",
            "period": "2023",
            "population": "Synthetic State",
            "definition": "d",
            "formula": {"op": "difference", "of": ["a", "b"]},
            "interval": {"kind": "none"},
            "qualifiers": [],
        },
    ]
    doc["claims"] = []
    assert et.review(et.load(doc)) == []
    doc["results"][2]["shown"] = "0.2"  # 10.3 - 10.1: the rounded inputs' difference
    findings = et.review(et.load(doc))
    assert _codes(findings) == [("gap", "shown_differs")]
    assert "0.1" in findings[0]["message"]


def test_a_plausible_number_on_the_wrong_row_is_found() -> None:
    doc = _table()
    doc["claims"][0]["numbers"][0]["result"] = "second_print"  # 1,200 linked to the 1,234 row
    findings = et.review(et.load(doc))
    assert ("counts", "wrong_result") in _codes(findings)
    message = next(f["message"] for f in findings if f["code"] == "wrong_result")
    assert "first_print" in message  # names the result that does show 1,200


def test_a_number_missing_from_the_sentence_is_found() -> None:
    doc = _table()
    doc["claims"][1]["text"] = "The later printing was higher than the provisional figure."
    assert ("difference", "number_not_in_text") in _codes(et.review(et.load(doc)))


def test_a_dropped_qualifier_is_found_and_carries_into_calculations() -> None:
    doc = _table()
    doc["claims"][0]["text"] = "The count was 1,200 cases; the next year's table printed 1,234."
    doc["claims"][1]["text"] = "The later printing was 34 cases higher."
    findings = et.review(et.load(doc))
    assert ("counts", "dropped_qualifier") in _codes(findings)
    # the difference is built from the provisional figure, so it is provisional too
    assert ("difference", "dropped_qualifier") in _codes(findings)
    assert ("rate_claim", "dropped_qualifier") not in _codes(findings)


def test_a_causal_explanation_needs_its_own_evidence() -> None:
    doc = _table()
    doc["claims"][1]["cause"] = {"stated": "reporting delays", "evidence": []}
    assert ("difference", "unsupported_cause") in _codes(et.review(et.load(doc)))
    doc["claims"][1]["cause"]["evidence"] = ["Synthetic agency, note on late reports"]
    assert et.review(et.load(doc)) == []


def test_a_missing_citation_is_found() -> None:
    doc = _table()
    doc["claims"][2]["citations"] = []
    assert _codes(et.review(et.load(doc))) == [("rate_claim", "missing_citation")]


def test_every_finding_has_a_plain_message() -> None:
    doc = _table()
    doc["claims"][2]["citations"] = []
    doc["claims"][1]["cause"] = {"stated": "reporting delays", "evidence": []}
    for finding in et.review(et.load(doc)):
        assert finding["message"][0].isupper()
        assert finding["code"] not in finding["message"]


def test_sign_off_is_a_person_s_and_never_hides_a_finding() -> None:
    doc = _table()
    doc["claims"][0]["reviewer"] = "Dr Synthetic"
    assert et.status(et.load(doc))["counts"] == "signed off"
    doc["claims"][0]["citations"] = []
    assert et.status(et.load(doc))["counts"] == "incomplete"


def test_changing_one_source_value_flags_only_what_depends_on_it() -> None:
    old = et.load(_table())
    doc = _table()
    doc["results"][0]["value"] = "1199"
    doc["results"][0]["shown"] = "1,199"
    assert et.changed(old, et.load(doc)) == {
        "results": ["first_print", "revision"],
        "claims": ["counts", "difference"],
    }


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("definition", "Synthetic fever, confirmed and probable cases"),
        ("period", "2023, MMWR weeks 1-51"),
        ("population", "Synthetic County"),
    ],
)
def test_changing_a_definition_period_or_place_flags_its_dependents(field: str, value: str) -> None:
    old = et.load(_table())
    doc = _table()
    doc["results"][3][field] = value  # the population denominator
    assert et.changed(old, et.load(doc)) == {"results": ["population", "rate"], "claims": ["rate_claim"]}


def test_a_source_row_change_is_a_change() -> None:
    old = et.load(_table())
    doc = _table()
    doc["results"][1]["sources"][0]["row"]["mmwr_week"] = "51"
    assert et.changed(old, et.load(doc)) == {
        "results": ["rate", "revision", "second_print"],
        "claims": ["counts", "difference", "rate_claim"],
    }


def test_intervals_say_whose_they_are() -> None:
    doc = _table()
    table = et.load(doc)
    kinds = {r["id"]: et.interval_words(r) for r in table["results"]}
    assert kinds["rate"] == "95% interval calculated here (exact Poisson 95%): 118.1 to 132.0"
    assert kinds["first_print"] == "No interval supplied"
    doc["results"][0]["interval"] = {"kind": "publisher", "lower": "1100", "upper": "1300"}
    assert (
        et.interval_words(et.load(doc)["results"][0]) == "Interval as the publisher printed it: 1100 to 1300"
    )


@pytest.mark.parametrize(
    ("mutate", "words"),
    [
        (lambda d: d["results"].append(copy.deepcopy(d["results"][0])), "used twice"),
        (lambda d: d["results"][2]["formula"].update({"of": ["second_print", "nowhere"]}), "nowhere"),
        (lambda d: d["results"][0].update({"value": "1.2e3"}), "decimal"),
        (lambda d: d["results"][0].update({"sources": []}), "source row"),
        (lambda d: d["results"][2].update({"value": "34"}), "calculated"),
        (lambda d: d["results"][0].update({"interval": {"kind": "none", "lower": "1"}}), "no bounds"),
        (
            lambda d: d["results"][4].update(
                {"interval": {"kind": "calculated", "lower": "1", "upper": "2"}}
            ),
            "method",
        ),
        (lambda d: d["results"][4]["interval"].update({"kind": "guessed"}), "kind"),
        (lambda d: d.update({"rounding": "banker"}), "rounding"),
        (lambda d: d["claims"][0]["numbers"][0].update({"result": "nowhere"}), "nowhere"),
        (lambda d: d["results"][2]["formula"].update({"of": ["revision", "first_print"]}), "itself"),
        (lambda d: d.update({"extra": 1}), "extra"),
        (lambda d: d.update({"schema_version": "1.0.0"}), "version"),
        (lambda d: d.update({"results": {}}), "results must be a list"),
        (lambda d: d.update({"claims": {}}), "claims must be a list"),
        (lambda d: d["results"].__setitem__(0, "a row"), "must be an object"),
        (lambda d: d["results"][0].update({"id": "has space"}), "letters"),
        (lambda d: d["results"][0].update({"precision": True}), "precision"),
        (lambda d: d["results"][0].update({"precision": 11}), "precision"),
        (lambda d: d["results"][2].update({"formula": {"op": "ratio"}}), "formula must be one of"),
        (lambda d: d["results"][2]["formula"].update({"of": ["first_print"]}), "two results"),
        (lambda d: d["claims"].append(copy.deepcopy(d["claims"][0])), "unique"),
    ],
)
def test_load_refuses_a_table_it_cannot_check(mutate: Any, words: str) -> None:
    doc = _table()
    mutate(doc)
    with pytest.raises(et.EvidenceTableError, match=words):
        et.load(doc)


def test_load_does_not_change_its_input() -> None:
    doc = _table()
    before = copy.deepcopy(doc)
    et.load(doc)
    assert doc == before
