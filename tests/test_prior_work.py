"""find_prior_work over the abstract index (issue #106): matching, counts, coverage and refusals. Synthetic rows."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import private, research_tags, tools
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, RegistryError, load_registry
from tests.private_store_helpers import a_row

A, B, C, D = (
    "10.1093/ofid/ofad500.001", "10.1093/ofid/ofae631.002", "10.1093/ofid/ofaf695.003", "10.1093/ofid/ofaf695.004"
)  # fmt: skip


@pytest.fixture
def reg() -> Registry:
    return load_registry()


@pytest.fixture
def eng(reg: Registry, tmp_path: Path) -> Engine:
    ds = reg.get("idweek_abstracts")
    rows = [
        a_row(A, year=2023, title="GBD estimates of sepsis in the USA", condition_tags="sepsis",
              geography_tags="united_states", abstract_tier="public", abstract_text="Open text."),
        a_row(B, year=2024, title="C. auris screening in Michigan", condition_tags="candida_auris",
              data_source_tags="surveillance"),
        a_row(C, year=2025, title="HIV care cascades", condition_tags="hiv", abstract_tier="private",
              abstract_text="Data from the Institute for Health Metrics. Private words."),
        a_row(D, year=2025, title="Hand hygiene audits", data_source_tags="surveillance"),
    ]  # fmt: skip
    for r in rows:
        private.write_rows(tmp_path, ds, f"year={r['year']}", [r], complete=True)
    return Engine(registry=reg, lake=tmp_path, hub=None, fetch_at_run_time=False)


def _json(out: Any) -> dict[str, Any]:
    assert isinstance(out, dict), out
    return out


def _dois(out: Any) -> set[str]:
    o = _json(out)
    return {r[o["columns"].index("doi")] for r in o["rows"]}


def test_rules_for_names_tags_by_their_rules_or_their_name() -> None:
    assert [t for _, t, _, _ in research_tags.rules_for("GBD")] == ["gbd"]
    assert [t for _, t, _, _ in research_tags.rules_for("candida_auris")] == ["candida_auris"]
    assert [(c, t) for c, t, _, _ in research_tags.rules_for("C. auris")] == [
        ("condition_tags", "candida_auris")
    ]
    assert research_tags.rules_for("usable data") == []  # USA is matched only in capitals, as a word
    assert research_tags.rules_for("Michigan") == []
    # A rule that matches only part of the term never counts, and a named data set drops the broad kind it is in.
    assert research_tags.rules_for("Candida auris bloodstream infection") == []
    assert [t for _, t, _, _ in research_tags.rules_for("NHSN")] == ["nhsn"]
    assert [t for _, t, _, _ in research_tags.rules_for("surveillance")] == ["surveillance"]


def test_dataset_matches_title_held_text_and_the_rule(reg: Registry, eng: Engine) -> None:
    # A by "GBD" in its title; C by the IHME rule over text we hold (never shown); B names no GBD.
    assert _dois(tools.find_prior_work(reg, eng, dataset="GBD", fmt="json")) == {A, C}
    assert _dois(tools.find_prior_work(reg, eng, dataset="GBD", years="2024-2025", fmt="json")) == {C}


def test_filters_are_combined(reg: Registry, eng: Engine) -> None:
    assert _dois(tools.find_prior_work(reg, eng, condition="C. auris", geography="Michigan", fmt="json")) == {
        B
    }
    assert (
        _dois(tools.find_prior_work(reg, eng, condition="sepsis", geography="Michigan", fmt="json")) == set()
    )
    assert _dois(tools.find_prior_work(reg, eng, condition="candida_auris", fmt="json")) == {B}
    assert _dois(tools.find_prior_work(reg, eng, geography="United States", fmt="json")) == {A}


def test_every_abstract_comes_with_its_text_and_citation(reg: Registry, eng: Engine) -> None:
    """The maintainer's decision of 23 Dec 2026 (ADR 0027): the text held, whatever its tier, by default."""
    o = _json(tools.find_prior_work(reg, eng, conference="IDWeek", fmt="json"))
    rows = {r[o["columns"].index("doi")]: dict(zip(o["columns"], r, strict=True)) for r in o["rows"]}
    assert rows[A]["abstract_text"] == "Open text." and "Private words" in rows[C]["abstract_text"]
    none = "none held (read it at the link)"
    assert none in {r["abstract_text"] for r in rows.values()}
    for col in ("authors", "title", "conference", "year", "abstract_licence", "link", "metadata_from"):
        assert col in o["columns"]
    assert any("Cite any abstract or paper you use" in n and "preliminary" in n for n in o["notes"])
    assert any("became a paper" in n and "OpenAlex" in n and "first author" in n for n in o["notes"])
    short = _json(tools.find_prior_work(reg, eng, conference="IDWeek", with_text=False, fmt="json"))
    assert "abstract_text" not in short["columns"] and "Open text." not in str(short)
    assert "authors" in short["columns"]


@pytest.mark.parametrize(
    ("licence", "sources", "text", "said"),
    [
        (
            "cc-by-nc-nd",
            "crossref; openalex",
            "Grew 105 CFU/mL.",
            "The text of 1 abstract here comes from a copy",
        ),
        (None, "crossref; openalex", "Grew 105 CFU/mL.", "The text of 1 abstract here may come from a copy"),
        (
            "cc by",
            "crossref; openalex; europepmc",
            "Grew 105 CFU/mL.",
            "The text of 1 abstract here may come from a copy",
        ),
        ("https://creativecommons.org/licenses/by/4.0/", "crossref; openalex", "Grew 10^5 CFU/mL.", None),
        (None, "crossref", "Grew 10^5 CFU/mL.", None),
        ("cc-by", "crossref; openalex", None, None),
    ],
)
def test_text_that_lost_its_raised_characters_is_said_only_where_it_is_shown(
    reg: Registry, tmp_path: Path, licence: str | None, sources: str, text: str | None, said: str | None
) -> None:
    row = a_row(A, year=2023, title="Colony counts", abstract_licence=licence, metadata_sources=sources,
                abstract_text=text)  # fmt: skip
    private.write_rows(tmp_path, reg.get("idweek_abstracts"), "year=2023", [row], complete=True)
    engine = Engine(registry=reg, lake=tmp_path, hub=None, fetch_at_run_time=False)

    def notes(**kw: Any) -> list[str]:
        out = _json(tools.find_prior_work(reg, engine, conference="IDWeek", years="2023", fmt="json", **kw))
        return [n for n in out["notes"] if "raised and lowered" in n]

    if said is None:
        assert notes() == []
        return
    [note] = notes()
    assert note.startswith(said) and "10\u2075 can appear as 105" in note and A in note
    assert notes(with_text=False) == []  # no text shown, nothing to warn about


def test_every_row_carries_its_provenance(reg: Registry, eng: Engine) -> None:
    o = _json(tools.find_prior_work(reg, eng, conference="idweek", fmt="json"))
    for r in o["rows"]:
        row = dict(zip(o["columns"], r, strict=True))
        assert row["link"] == f"https://doi.org/{row['doi']}" and row["retrieved_at"] and row["metadata_url"]
        assert row["metadata_sha256"] == "0" * 64
    assert any(n.startswith("Provenance for idweek_abstracts") for n in o["notes"])


def test_counts_agree_with_the_semantic_metric(reg: Registry, eng: Engine) -> None:
    o = _json(tools.find_prior_work(reg, eng, count_by=["conference", "year"], fmt="json"))
    assert o["columns"] == ["conference", "year", "abstracts"]
    assert o["rows"] == [["IDWeek", 2023, 1], ["IDWeek", 2024, 1], ["IDWeek", 2025, 2]]
    metric = eng.query_metric("idweek_abstracts", "abstract_count", group_by=["year"])
    assert [r[:2] for r in metric["rows"]] == [[y, n] for _, y, n in o["rows"]]
    whole = eng.query_metric("idweek_abstracts", "abstract_count")
    assert whole["rows"][0][0] == 4 and "Count of abstracts" in whole["method"]


def test_counts_by_tag_count_each_abstract_once_per_tag(reg: Registry, eng: Engine) -> None:
    o = _json(tools.find_prior_work(reg, eng, count_by=["tag"], fmt="json"))
    assert o["columns"] == ["tag_kind", "tag", "abstracts"]
    assert ["condition", "hiv", 1] in o["rows"] and ["data_source", "surveillance", 2] in o["rows"]
    # Every abstract counts once per kind: under its tags, or under (none) when it has none of that kind.
    for kind in ("condition", "design", "data_source", "geography"):
        assert sum(r[2] for r in o["rows"] if r[0] == kind) >= 4
    assert ["design", "(none)", 4] in o["rows"] and ["condition", "(none)", 1] in o["rows"]
    assert any("never added up" in n for n in o["notes"])


def test_years_the_index_lacks_are_said_not_counted_as_zero(reg: Registry, eng: Engine) -> None:
    o = _json(
        tools.find_prior_work(reg, eng, conference="IDWeek", years="2025-2026", count_by=["year"], fmt="json")
    )
    assert o["rows"] == [[2025, 2]]
    assert any("no abstracts for 2026" in n and "not the same as no matching" in n for n in o["notes"])
    r = _json(tools.find_prior_work(reg, eng, conference="IDWeek", years="2030", fmt="json"))
    assert r["refused"] == "years_not_indexed" and "IDWeek: holds 2023-2025" in r["available"]


def test_plain_refusals_with_a_next_step(reg: Registry, eng: Engine) -> None:
    other = _json(tools.find_prior_work(reg, eng, conference="ESCMID", fmt="json"))
    assert (
        other["refused"] == "conference_not_indexed"
        and "IDWeek: catalogued for 2014-2025" in other["available"]
        and any(
            a.startswith("CROI (Conference on Retroviruses") and "2022-2026" in a for a in other["available"]
        )
    )
    assert other["next_step"].count("PubMed") == 1
    # CROI is catalogued, read from its own private store; with none here the answer says so and links CROI's site.
    croi = _json(tools.find_prior_work(reg, eng, conference="CROI", fmt="json"))
    assert croi["refused"] == "private_store_unavailable"
    assert croi["served_elsewhere"] == [
        "CROI (Conference on Retroviruses and Opportunistic Infections): https://www.croiconference.org/search-abstracts/"
    ]
    part = _json(tools.find_prior_work(reg, eng, conference="ID", fmt="json"))  # never part of a name
    assert part["refused"] == "conference_not_indexed"
    assert _dois(tools.find_prior_work(reg, eng, conference="IDWeek", condition="hiv", fmt="json")) == {C}
    bad = _json(tools.find_prior_work(reg, eng, years="last year", fmt="json"))
    assert bad["refused"] == "bad_years" and bad["next_step"]
    by = _json(tools.find_prior_work(reg, eng, count_by=["author"], fmt="json"))
    assert by["refused"] == "bad_count_by" and by["available"] == ["conference", "year", "tag"]
    shea = _json(tools.find_prior_work(reg, eng, conference="SHEA", fmt="json"))
    assert shea["refused"] == "private_store_unavailable"
    assert shea["served_elsewhere"][0].startswith("SHEA Spring Conference: https://")


def test_a_store_that_cannot_be_read_is_named_and_the_rest_answer(reg: Registry, eng: Engine) -> None:
    o = _json(tools.find_prior_work(reg, eng, dataset="GBD", fmt="json"))
    assert any(n.startswith("SHEA Spring Conference was not searched:") for n in o["notes"])


def test_no_abstract_source_is_index_not_built(tmp_path: Path) -> None:
    reg = load_registry()
    only = Registry(
        root=reg.root,
        datasets={k: v for k, v in reg.datasets.items() if "abstracts" not in k and "case_reports" not in k},
    )
    eng = Engine(registry=only, lake=tmp_path, hub=None, fetch_at_run_time=False)
    o = _json(tools.find_prior_work(only, eng, condition="C. auris", geography="Michigan", fmt="json"))
    assert o["refused"] == "index_not_built" and "PubMed" in o["next_step"]


def test_record_count_must_count_the_primary_key(reg: Registry) -> None:
    from health_data_registry.registry import SemanticModel, _cross_check

    ds = reg.get("idweek_abstracts")
    raw = ds.semantic.model_dump()
    raw["measures"][0]["column"] = "title"
    with pytest.raises(RegistryError, match="primary key"):
        _cross_check(ds.entry, ds.contract, SemanticModel.model_validate(raw))


def test_a_held_year_with_no_match_counts_zero(reg: Registry, eng: Engine) -> None:
    o = _json(tools.find_prior_work(reg, eng, dataset="GBD", count_by=["year"], fmt="json"))
    assert o["rows"] == [[2023, 1], [2024, 0], [2025, 1]]


def test_nothing_matched_points_forward_in_both_modes(reg: Registry, eng: Engine) -> None:
    for by in (None, ["year"]):
        o = _json(tools.find_prior_work(reg, eng, condition="measles", count_by=by, fmt="json"))
        # Published case reports aren't loaded in this lake, and that is said before anything else.
        assert o["notes"][0].startswith("Published case reports aren't loaded here yet")
        assert o["notes"][1].startswith("No abstract in the index matched") and "PubMed" in o["notes"][1]


def test_named_data_set_does_not_widen_to_its_kind(reg: Registry, eng: Engine) -> None:
    assert _dois(tools.find_prior_work(reg, eng, dataset="NHSN", fmt="json")) == set()


def test_an_empty_store_with_no_years_asked_never_says_none(reg: Registry, tmp_path: Path) -> None:
    ds = reg.get("idweek_abstracts")
    private.write_rows(tmp_path, ds, "year=2025", [], complete=True)
    eng = Engine(registry=reg, lake=tmp_path, hub=None, fetch_at_run_time=False)
    o = _json(tools.find_prior_work(reg, eng, conference="IDWeek", fmt="json"))
    assert o["refused"] == "years_not_indexed" and "None" not in o["message"]
    assert o["served_elsewhere"] == ["IDWeek: https://academic.oup.com/ofid"]


# Issue #907: every answer says what was searched and what was found, so a failed or partial search can never pass
# for "nothing has been studied". The codes are for a client's search log, in JSON only; every reader gets plain words.


def test_a_known_positive_says_found_and_what_was_searched(reg: Registry, eng: Engine) -> None:
    o = _json(
        tools.find_prior_work(
            reg, eng, condition="C. auris", conference="IDWeek", years="2023-2025", fmt="json"
        )
    )
    assert o["search_outcome"] == ["found"]
    assert o["search_coverage"] == ["IDWeek: 1 matching abstract in 2023-2025."]
    assert "IDWeek: 1 matching abstract in 2023-2025." in o["notes"]


def test_zero_matches_over_full_coverage_is_not_a_novelty_claim(reg: Registry, eng: Engine) -> None:
    o = _json(tools.find_prior_work(reg, eng, condition="sepsis", geography="Michigan", conference="IDWeek",
                                    years="2023-2025", fmt="json"))  # fmt: skip
    assert o["rows"] == [] and o["search_outcome"] == ["none_matched"]
    assert o["search_coverage"] == ["IDWeek: 0 matching abstracts in 2023-2025."]
    assert any("doesn't show the topic is unstudied" in n for n in o["notes"])


def test_an_uncovered_year_makes_the_coverage_partial(reg: Registry, eng: Engine) -> None:
    o = _json(tools.find_prior_work(reg, eng, condition="sepsis", geography="Michigan", conference="IDWeek",
                                    years="2024-2026", fmt="json"))  # fmt: skip
    assert o["search_outcome"] == ["none_matched_coverage_partial"]
    assert o["search_coverage"] == ["IDWeek: 0 matching abstracts in 2024-2025; 2026 is not in the index."]
    assert any("may still exist" in n for n in o["notes"])
    found = _json(tools.find_prior_work(reg, eng, conference="IDWeek", years="2025-2026", fmt="json"))
    assert found["search_outcome"] == ["found_coverage_partial"]


def test_with_no_years_asked_coverage_is_judged_against_the_catalog(reg: Registry, eng: Engine) -> None:
    # The catalog lists IDWeek for 2014-2025 and the store holds 2023-2025: the years it lacks make it partial.
    o = _json(tools.find_prior_work(reg, eng, condition="hiv", conference="IDWeek", fmt="json"))
    assert o["search_outcome"] == ["found_coverage_partial"]
    assert o["search_coverage"] == [
        "IDWeek: 1 matching abstract in 2023-2025; 2014-2022 are not in the index."
    ]


def test_a_conference_whose_store_cannot_be_read_is_named_not_searched(reg: Registry, eng: Engine) -> None:
    # Only IDWeek's store exists in this lake: every other indexed conference was not searched, and says so once.
    o = _json(tools.find_prior_work(reg, eng, condition="C. auris", years="2023-2025", fmt="json"))
    assert o["search_outcome"] == ["found_coverage_partial"]
    assert "IDWeek: 1 matching abstract in 2023-2025." in o["search_coverage"]
    croi = [c for c in o["search_coverage"] if c.startswith("CROI")]
    assert croi == ["CROI (Conference on Retroviruses and Opportunistic Infections): not searched, because its store "
                    "could not be read now."]  # fmt: skip


def scope(**kw: Any) -> dict[str, Any]:
    return {"read": True, "asked": set(), "held": set(), "searched": set(), "hit": set(), **kw}


def test_search_coverage_in_plain_words() -> None:
    lines, partial = tools._search_coverage({
        # An empty store, asked about no year: not searched, never "0 matching".
        "APIC": scope(asked={2024}),
        # A gap inside the years held, from the catalog's list.
        "IDWeek": scope(asked={2019, 2020, 2021}, held={2019, 2021}, searched={2019, 2021}, hit={"a", "b"}),
    })  # fmt: skip
    assert lines == [
        "APIC: not searched; 2024 is not in the index.",
        "IDWeek: 2 matching abstracts in 2019, 2021; 2020 is not in the index.",
    ]
    assert partial
    lines, partial = tools._search_coverage({"SHEA": scope()})
    assert lines == ["SHEA: not searched; the index holds no abstracts for it yet."] and partial
    lines, partial = tools._search_coverage({"ICID": scope(asked={2024}, held={2024}, searched={2024})})
    assert lines == ["ICID: 0 matching abstracts in 2024."] and not partial


def test_a_conference_with_two_sources_gets_one_line(reg: Registry, tmp_path: Path) -> None:
    # CROI has two sources (the index and the text store) under one name: one coverage line, never two that disagree.
    ds = reg.get("idweek_abstracts")
    private.write_rows(tmp_path, ds, "year=2024", [a_row(B, year=2024, title="x", condition_tags="hiv")],
                       complete=True)  # fmt: skip
    eng2 = Engine(registry=reg, lake=tmp_path, hub=None, fetch_at_run_time=False)
    o = _json(tools.find_prior_work(reg, eng2, condition="hiv", years="2024", fmt="json"))
    names = [c.split(":")[0] for c in o["search_coverage"]]
    assert len(names) == len(set(names))  # one line per conference, whatever its number of sources


def test_text_answers_carry_plain_words_never_codes(reg: Registry, eng: Engine) -> None:
    text = tools.find_prior_work(reg, eng, condition="sepsis", geography="Michigan", conference="IDWeek",
                                 years="2023-2025")  # fmt: skip
    assert isinstance(text, str)
    assert "# IDWeek: 0 matching abstracts in 2023-2025." in text
    assert "search_outcome" not in text and "none_matched" not in text and "search_coverage" not in text
    counted = tools.find_prior_work(reg, eng, condition="hiv", conference="IDWeek", count_by=["year"])
    assert isinstance(counted, str) and "_coverage_partial" not in counted and "may still exist" in counted
