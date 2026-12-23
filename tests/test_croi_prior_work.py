"""CROI in find_prior_work, query.py and the semantic models (#300, PR B): per-year coverage, index_incomplete,
excerpts from the private text store (never the whole text, never in query_sql), multi-valued tag dimensions and
the croi_abstract entity. Synthetic rows only, written to a temporary private store; nothing is fetched."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import duckdb
import pytest

from health_data_registry import private, tools
from health_data_registry.query import Engine, QueryRefused, compile_metric
from health_data_registry.registry import (
    Excerpt,
    Registry,
    RegistryError,
    SemanticModel,
    _check_entities,
    _cross_check,
    load_registry,
    parse_contract,
)
from tests.private_store_helpers import a_row

INDEX, TEXT = "croi_abstracts_index", "croi_abstracts_text"
CROI = "CROI (Conference on Retroviruses and Opportunistic Infections)"
# Long enough that the 280-character limit, not the half-of-the-text one, decides the excerpt.
BODY = (
    "Background\nTenofovir use among adolescents in western Kenya was studied in a synthetic cohort written for "
    "these tests only. Methods\nWe followed every synthetic participant for two years and counted the visits. "
    "Results\nThe synthetic retention was high in every clinic, and nothing here describes a real study. "
    "Conclusions\nThe words after this point must never be shown: SECRET-TAIL-WORDS."
)


def _page(n: str, year: int) -> str:
    return f"https://www.croiconference.org/abstract/synthetic-{n}-{year}/"


def _index_row(n: str, year: int, title: str, **over: Any) -> dict[str, Any]:
    r: dict[str, Any] = {
        "abstract_number": n, "year": year, "conference": CROI, "title": title, "authors": "Doe J",
        "session_type": "poster", "session_title": "P-A1", "category": "hiv-prevention", "page_url": _page(n, year),
        "poster_url": None, "condition_tags": None, "design_tags": None, "data_source_tags": None,
        "geography_tags": None, "source_url": _page(n, year), "raw_sha256": "a" * 64,
        "retrieved_at": f"{year}-03-01T12:00:00+00:00",
    }  # fmt: skip
    r.update(over)
    return r


def _sha(n: str, year: int) -> str:
    """A text page's own synthetic sha256, one per page."""
    return hashlib.sha256(f"{n}-{year}".encode()).hexdigest()


def _text_row(n: str, year: int, body: str) -> dict[str, Any]:
    return {
        "abstract_number": n, "year": year, "abstract_text": body, "page_url": _page(n, year),
        "raw_sha256": _sha(n, year), "retrieved_at": f"{year}-03-01T12:00:00+00:00",
    }  # fmt: skip


@pytest.fixture(scope="module")
def reg() -> Registry:
    """The registry with an excerpt limit on CROI's text, which its contract no longer declares (the maintainer's
    decision of 23 Dec 2026): the limit still holds for any text column that does declare one."""
    registry = load_registry()
    ds = registry.datasets[TEXT]
    columns = [replace(c, excerpt=Excerpt(max_chars=280, max_share=0.5)) if c.name == "abstract_text" else c
               for c in ds.contract.columns]  # fmt: skip
    registry.datasets[TEXT] = replace(ds, contract=replace(ds.contract, columns=columns))
    return registry


def test_croi_text_is_declared_to_be_given_in_full() -> None:
    ds = load_registry().get(TEXT)
    assert not ds.contract.excerpt_only
    assert ds.entry.private_store and ds.entry.hosting == "private" and not ds.entry.licence.redistribution


def _lake(reg: Registry, lake: Path, *, text: bool = True) -> Engine:
    rows = {
        2025: [
            _index_row("101", 2025, "Tenofovir cohort in Kenya", condition_tags="hiv", design_tags="cohort",
                       geography_tags="kenya"),
            _index_row("102", 2025, "Screening for tuberculosis", condition_tags="hiv; tuberculosis",
                       data_source_tags="surveillance"),
        ],
        2026: [_index_row("101", 2026, "Doxycycline after sex", condition_tags="stis")],
    }  # fmt: skip
    for year, rs in rows.items():
        private.write_rows(lake, reg.get(INDEX), f"year={year}", rs, complete=True, replace=True)
        if text:
            body = [_text_row(r["abstract_number"], year, BODY) for r in rs]
            private.write_rows(lake, reg.get(TEXT), f"year={year}", body, complete=True, replace=True)
    return Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)


def _json(out: Any) -> dict[str, Any]:
    assert isinstance(out, dict), out
    return out


def _rows(out: Any) -> list[dict[str, Any]]:
    o = _json(out)
    return [dict(zip(o["columns"], r, strict=True)) for r in o["rows"]]


# ------------------------------------------------------------------------------------------------ excerpts


def test_an_excerpt_is_cut_at_a_word_within_both_limits_and_never_whole() -> None:
    cut = Excerpt(max_chars=40, max_share=0.5)
    shown = cut.cut("one two three four five six seven eight nine ten eleven twelve thirteen")
    assert shown.endswith(" \u2026") and len(shown) <= 42 and "thirteen" not in shown
    short = cut.cut(
        "one two three four"
    )  # half of 18 characters is 9: 'one two' fits, 'one two three' doesn't
    assert short == "one two \u2026"
    assert cut.cut("tiny") == "" and cut.cut("") == ""  # nothing fits: no excerpt rather than the whole text
    assert Excerpt(max_chars=280, max_share=0.5).cut("Background\nShort.\nMethods") == "Background \u2026"


def test_find_prior_work_shows_croi_excerpts_with_their_links_never_the_text(
    reg: Registry, tmp_path: Path
) -> None:
    eng = _lake(reg, tmp_path)
    out = tools.find_prior_work(reg, eng, condition="hiv", conference="CROI", fmt="json")
    rows = _rows(out)
    assert {(r["year"], r["title"]) for r in rows} == {(2025, "Tenofovir cohort in Kenya"),
                                                       (2025, "Screening for tuberculosis")}  # fmt: skip
    for r in rows:
        assert r["link"] == _page("101" if "Kenya" in r["title"] else "102", 2025)
        assert r["excerpt"].startswith("Background Tenofovir use") and r["excerpt"].endswith("\u2026")
        assert len(r["excerpt"]) <= 282 and r["retrieved_at"] and len(r["metadata_sha256"]) == 64
        assert r["text_may_be_shown"] == "excerpt only (read the full text at the link)"
    text = str(out)
    assert "SECRET-TAIL-WORDS" not in text and BODY not in text
    notes = " ".join(_json(out)["notes"])
    assert "at most 280 characters, never the whole text" in notes and "© CROI Foundation" in notes
    # The excerpt's time is the text store's own read, and the catalog's internal title never sits mid-sentence.
    assert "read from CROI Foundation's abstract pages, most recently on 2026-03-01" in notes
    assert "(abstract text, private store)" not in notes
    # with_text never adds CROI's text either: only CC BY or CC0 text, and CROI's store has none.
    wide = _rows(
        tools.find_prior_work(reg, eng, condition="hiv", conference="CROI", with_text=True, fmt="json")
    )
    assert all(r["abstract_text"] is None for r in wide)
    # The text was staged in a connection of its own: the tables every tool reads never held it.
    assert TEXT not in eng.manifests and eng._con is not None
    assert TEXT not in {r[0] for r in eng._con.execute("SELECT table_name FROM duckdb_tables()").fetchall()}


def test_without_a_text_store_the_links_stand_alone_and_the_answer_says_why(
    reg: Registry, tmp_path: Path
) -> None:
    eng = _lake(reg, tmp_path, text=False)
    out = _json(tools.find_prior_work(reg, eng, condition="hiv", conference="CROI", fmt="json"))
    assert out["rows"] and all(r["excerpt"] == "none shown (read it at the link)" for r in _rows(out))
    assert all(r["text_may_be_shown"] == "no (read it at the link)" for r in _rows(out))
    assert any(n.startswith(f"No excerpts of {CROI}'s abstracts are shown") for n in out["notes"])


def _corrupt_text_store(lake: Path) -> None:
    """A half-written line in the text store's 2025 file, its manifest's sha256 matching (a write cut off)."""
    data = lake / "private" / TEXT / "year=2025.jsonl"
    data.write_bytes(data.read_bytes() + b'{"abstract_number": "103", "year": 20\n')
    meta = lake / "private" / TEXT / "year=2025.manifest.json"
    doc = json.loads(meta.read_text())
    meta.write_text(json.dumps({**doc, "sha256": hashlib.sha256(data.read_bytes()).hexdigest()}))


def test_a_text_store_that_cannot_be_read_leaves_the_links_and_never_fails_the_answer(
    reg: Registry, tmp_path: Path
) -> None:
    eng = _lake(reg, tmp_path)
    _corrupt_text_store(tmp_path)
    out = _json(tools.find_prior_work(reg, eng, condition="hiv", conference="CROI", fmt="json"))
    rows = _rows(out)
    assert {r["title"] for r in rows} == {"Tenofovir cohort in Kenya", "Screening for tuberculosis"}
    assert all(r["link"] and r["excerpt"] == "none shown (read it at the link)" for r in rows)
    assert (
        f"No excerpts of {CROI}'s abstracts are shown, because the store holding their text could not be read "
        "now. Read each one at its link." in out["notes"]
    )
    assert "JSONDecodeError" not in str(out) and "SECRET" not in str(out)


def test_an_abstract_with_no_text_held_says_so_in_its_excerpt_cell(reg: Registry, tmp_path: Path) -> None:
    eng = _lake(reg, tmp_path)
    # The 2025 text partition holds abstract 101 only: 102's text isn't held.
    private.write_rows(tmp_path, reg.get(TEXT), "year=2025", [_text_row("101", 2025, BODY)], complete=True,
                       replace=True)  # fmt: skip
    rows = {r["title"]: r for r in _rows(tools.find_prior_work(reg, eng, condition="hiv", conference="CROI",
                                                                fmt="json"))}  # fmt: skip
    assert rows["Tenofovir cohort in Kenya"]["excerpt"].startswith("Background Tenofovir")
    assert rows["Screening for tuberculosis"]["excerpt"] == "none held (read it at the link)"
    assert rows["Screening for tuberculosis"]["text_may_be_shown"] == "no (read it at the link)"


def test_a_no_excerpt_refusal_is_in_plain_words(reg: Registry, tmp_path: Path) -> None:
    eng = _lake(reg, tmp_path)
    with pytest.raises(QueryRefused) as why:
        eng.excerpts(reg.get(TEXT), [("101", 2025)], ["abstract_number", "no_such_column"])
    assert why.value.code == "no_excerpt"
    assert str(why.value) == "CROI Foundation's abstract text could not be matched to these abstracts."


def test_the_hosted_server_never_quotes_an_abstract(reg: Registry, tmp_path: Path) -> None:
    """CROI's text is never public, and anyone can reach the hosted server (ADR 0027): titles and links only."""
    eng = _lake(reg, tmp_path)
    eng.hosted = True
    out = _json(tools.find_prior_work(reg, eng, condition="hiv", conference="CROI", fmt="json"))
    rows = _rows(out)
    assert rows and all(r["link"] and r["excerpt"] == "none shown (read it at the link)" for r in rows)
    assert "Background" not in str(out) and "terms keep its abstract text off this shared server" in str(out)


def test_query_sql_never_reads_the_croi_text_store(reg: Registry, tmp_path: Path) -> None:
    eng = _lake(reg, tmp_path)
    for sql in (f"SELECT abstract_text FROM {TEXT}", f"SELECT abstract_number FROM {TEXT}"):
        out = _json(tools.query_sql(eng, sql, fmt="json"))
        assert out["refused"] == "excerpt_only" and "SECRET" not in str(out)
        assert "find_prior_work" in out["next_step"]
    assert TEXT not in eng.manifests  # refused before the store was read
    with pytest.raises(QueryRefused, match="quote its abstract text only briefly") as why:
        eng.manifest(TEXT)
    assert str(why.value).count("abstract text") == 1
    # The metadata index is still a table query_sql reads (it holds no text).
    ok = _json(tools.query_sql(eng, f"SELECT abstract_number, year FROM {INDEX} ORDER BY 1, 2", fmt="json"))
    assert ok["rows"] == [["101", 2025], ["101", 2026], ["102", 2025]]


# ------------------------------------------------------------------------------------------------ coverage


def test_every_answer_says_per_year_what_was_searched(reg: Registry, tmp_path: Path) -> None:
    eng = _lake(reg, tmp_path)
    out = _json(tools.find_prior_work(reg, eng, condition="hiv", conference="CROI", fmt="json"))
    status = {c["year"]: c["status"] for c in out["search_years"]}
    assert status == {2022: "not_indexed", 2023: "not_indexed", 2024: "not_indexed", 2025: "indexed",
                      2026: "indexed"}  # fmt: skip
    # One plain line per conference, from the search record (#907): never a second line saying the same.
    line = f"{CROI}: 2 matching abstracts in 2025-2026; 2022-2024 are not in the index."
    assert out["search_coverage"] == [line] and line in out["notes"]
    assert not any(n.startswith(f"{CROI}: the index holds every") for n in out["notes"])
    # Machine codes are for programs: the plain-words answer carries the notes and never the codes.
    csv = tools.find_prior_work(reg, eng, condition="hiv", conference="CROI")
    assert isinstance(csv, str) and "not_indexed" not in csv and "index_incomplete" not in csv


def test_a_sample_year_is_index_incomplete_and_never_no_match(reg: Registry, tmp_path: Path) -> None:
    ds = reg.get("idweek_abstracts")
    private.write_rows(
        tmp_path, ds, "year=2024", [a_row("10.1/a", year=2024, title="Hand hygiene")], complete=True
    )
    private.write_rows(
        tmp_path, ds, "year=2025", [a_row("10.1/b", year=2025, title="Sepsis")], complete=False
    )
    eng = Engine(registry=reg, lake=tmp_path, hub=None, fetch_at_run_time=False)
    out = _json(tools.find_prior_work(reg, eng, condition="measles", conference="IDWeek", years="2024-2025",
                                      fmt="json"))  # fmt: skip
    assert out["refused"] == "index_incomplete" and out["message"] == (
        "No abstract matched in the years the index holds in full. IDWeek is not fully indexed for 2024-2025, so "
        "this doesn't show that nothing was presented. Each conference's years are below."
    )
    assert any("only part of 2025" in a for a in out["available"]) and "PubMed" in out["next_step"]
    # The decline carries the same search record as an answer (#907).
    assert out["search_outcome"] == ["none_matched_coverage_partial"]
    assert out["search_coverage"] and set(out["search_coverage"]) <= set(out["available"])
    assert {c["year"]: c["status"] for c in out["search_years"]} == {
        2024: "indexed",
        2025: "index_incomplete",
    }
    # A year held in full with no match is a true "no match"; counting still gives every held year a row.
    full = _json(tools.find_prior_work(reg, eng, condition="measles", conference="IDWeek", years="2024",
                                       fmt="json"))  # fmt: skip
    assert "refused" not in full and full["notes"][0].startswith("No abstract in the index matched")
    counted = _json(tools.find_prior_work(reg, eng, conference="IDWeek", years="2024-2025", count_by=["year"],
                                          fmt="json"))  # fmt: skip
    assert counted["rows"] == [[2024, 1], [2025, 1]]
    assert counted["search_outcome"] == ["found_coverage_partial"]
    assert {c["year"]: c["status"] for c in counted["search_years"]} == {
        2024: "indexed",
        2025: "index_incomplete",
    }


def test_an_incomplete_index_names_each_conference_once_with_every_coverage_line(
    reg: Registry, tmp_path: Path
) -> None:
    eng = _lake(reg, tmp_path)  # CROI holds 2025-2026; the catalog lists 2024 too
    ds = reg.get("idweek_abstracts")
    private.write_rows(
        tmp_path, ds, "year=2024", [a_row("10.1/a", year=2024, title="Hand hygiene")], complete=True
    )
    private.write_rows(
        tmp_path, ds, "year=2025", [a_row("10.1/b", year=2025, title="Sepsis")], complete=False
    )
    eng = Engine(registry=reg, lake=tmp_path, hub=None, fetch_at_run_time=False)
    out = _json(tools.find_prior_work(reg, eng, condition="measles", years="2024-2025", fmt="json"))
    assert out["refused"] == "index_incomplete"
    assert out["message"].startswith(
        f"No abstract matched in the years the index holds in full. {CROI} and IDWeek are not fully indexed for "
        "2024-2025, so this doesn't show that nothing was presented."
    )
    # Every conference's coverage line, each once: the ones searched and the ones whose store couldn't be read.
    assert len(out["available"]) == len(set(out["available"]))
    assert set(out["search_coverage"]) <= set(out["available"])
    assert any(a.startswith("IDWeek: 0 matching abstracts in 2024-2025") for a in out["available"])
    assert sum(a.startswith(f"{CROI}:") for a in out["search_coverage"]) == 1
    assert len(out["served_elsewhere"]) == len(set(out["served_elsewhere"])) == 2
    assert {(c["conference"], c["year"]) for c in out["search_years"]} >= {("IDWeek", 2025), (CROI, 2024)}


def test_status_codes_are_in_json_only_and_plain_answers_say_coverage_in_sentences(
    reg: Registry, tmp_path: Path
) -> None:
    eng = _lake(reg, tmp_path)
    codes = ("index_incomplete", "not_indexed", "search_years", "search_outcome", '"indexed"', "'indexed'")
    for asked in ({"condition": "hiv"}, {"condition": "measles", "years": "2024-2025"}):
        text = tools.find_prior_work(reg, eng, conference="CROI", **asked)
        assert isinstance(text, str) and not any(c in text for c in codes), text
        assert f"{CROI}: " in text and "not in the index" in text  # coverage said in a plain sentence
        as_json = _json(tools.find_prior_work(reg, eng, conference="CROI", fmt="json", **asked))
        assert {c["status"] for c in as_json["search_years"]} >= {"indexed", "not_indexed"}


def test_a_croi_word_matched_in_titles_only_says_so(reg: Registry, tmp_path: Path) -> None:
    eng = _lake(reg, tmp_path)
    out = _json(tools.find_prior_work(reg, eng, condition="adolescents", conference="CROI", fmt="json"))
    assert out["rows"] == []  # 'adolescents' is only in the text, which the index doesn't hold
    assert any(
        n.startswith(f"For {CROI}, the search index holds only titles, not abstract text")
        for n in out["notes"]
    )


# ------------------------------------------------------------------------------------------------ semantics


def test_croi_abstracts_are_counted_by_page_and_by_each_tag(reg: Registry, tmp_path: Path) -> None:
    eng = _lake(reg, tmp_path)
    whole = eng.query_metric(INDEX, "abstract_count")
    assert whole["rows"][0][0] == 3  # 101 of 2025 and 101 of 2026 are two abstracts
    by_tag = eng.query_metric(INDEX, "abstract_count", group_by=["condition"])
    assert {r[0]: r[1] for r in by_tag["rows"]} == {"hiv": 2, "stis": 1, "tuberculosis": 1}
    assert "never added up to a total" in by_tag["method"]
    one = eng.query_metric(INDEX, "abstract_count", filters={"condition": "tuberculosis"})
    assert one["rows"][0][0] == 1  # the abstract tagged 'hiv; tuberculosis' holds it among others
    blank = eng.query_metric(INDEX, "abstract_count", group_by=["design"])
    assert {r[0]: r[1] for r in blank["rows"]} == {"cohort": 1, None: 2}  # no tag: counted, never dropped


def test_a_filter_and_a_group_on_one_multi_valued_dimension_give_only_the_values_asked(
    reg: Registry, tmp_path: Path
) -> None:
    eng = _lake(reg, tmp_path)
    # 'hiv; tuberculosis' matches the filter, but its tuberculosis tag was not asked for.
    got = eng.query_metric(INDEX, "abstract_count", filters={"condition": "hiv"}, group_by=["condition"])
    assert {r[0]: r[1] for r in got["rows"]} == {"hiv": 2}
    two = eng.query_metric(
        INDEX, "abstract_count", filters={"condition": ["hiv", "stis"]}, group_by=["condition"]
    )
    assert {r[0]: r[1] for r in two["rows"]} == {"hiv": 2, "stis": 1}
    # Grouped by another dimension, the filter still reads every value of a row: the abstract is counted once.
    by_design = eng.query_metric(
        INDEX, "abstract_count", filters={"condition": "tuberculosis"}, group_by=["design"]
    )
    assert [tuple(r[:2]) for r in by_design["rows"]] == [(None, 1)]


def test_a_key_with_an_empty_part_is_a_suppressed_row_never_an_abstract(reg: Registry) -> None:
    ds = reg.get(INDEX)
    compiled = compile_metric(ds, "abstract_count")
    con = duckdb.connect()
    types = ", ".join(f'"{c.name}" {c.physical_type}' for c in ds.contract.columns)
    con.execute(f'CREATE TABLE "{INDEX}" ({types})')
    cols = [c.name for c in ds.contract.columns]
    for page in ("p/101", "p/102", "p/102", None, None):
        con.execute(
            f'INSERT INTO "{INDEX}" ("page_url", "year", "conference") VALUES (?, 2025, ?)', [page, CROI]
        )
    assert {"page_url", "year"} <= set(cols)
    row = dict(
        zip(compiled.columns, con.execute(compiled.sql, compiled.params).fetchone() or (), strict=False)
    )
    assert row["abstract_count"] == 2 and row["suppressed_rows"] == 2


def test_a_multi_valued_dimension_is_never_read_as_one_value(reg: Registry) -> None:
    ds = reg.get(INDEX)
    sql = compile_metric(ds, "abstract_count", group_by=["geography"]).sql
    assert "unnest(" in sql and "string_split" in sql
    raw = ds.semantic.model_dump()
    raw["metrics"][0]["single_value_of"] = ["condition"]
    with pytest.raises(ValueError, match="holds several values a row"):
        SemanticModel.model_validate(raw)
    bad = ds.semantic.model_dump()
    bad["dimensions"][-1]["type"] = "time"
    with pytest.raises(ValueError, match="separator goes only on a categorical dimension"):
        SemanticModel.model_validate(bad)
    year = ds.semantic.model_dump()
    next(d for d in year["dimensions"] if d["name"] == "year")["separator"] = "; "
    year["dimensions"] = [{**d, "type": "categorical", "grain": None} if d["name"] == "year" else d
                          for d in year["dimensions"]]  # fmt: skip
    with pytest.raises(RegistryError, match="is text"):
        _cross_check(ds.entry, ds.contract, SemanticModel.model_validate(year))


def test_the_croi_abstract_entity_is_checked_at_both_ends(reg: Registry) -> None:
    index, text = reg.get(INDEX), reg.get(TEXT)
    own = index.semantic.primary_entity()
    assert own is not None and own.columns == ["page_url"]
    wrong = index.semantic.model_dump()
    wrong["entities"][0]["columns"] = ["abstract_number", "year"]
    wrong["measures"][0]["entity"] = None
    with pytest.raises(RegistryError, match="primary key"):
        _cross_check(index.entry, index.contract, SemanticModel.model_validate(wrong))
    orphan = text.semantic.model_dump()
    orphan["entities"][0]["name"] = "no_such_abstract"
    with pytest.raises(RegistryError, match="names no other model's primary entity"):
        _check_entities([index, replace(text, semantic=SemanticModel.model_validate(orphan))])
    swapped = text.semantic.model_dump()
    swapped["entities"][0]["columns"] = ["year"]
    with pytest.raises(RegistryError, match="same types, in the same order"):
        _check_entities([index, replace(text, semantic=SemanticModel.model_validate(swapped))])
    twice = index.semantic.model_dump()
    twice["entities"].append({**twice["entities"][0], "name": "other"})
    with pytest.raises(ValueError, match="at most one primary entity"):
        SemanticModel.model_validate(twice)
    loose = index.semantic.model_dump()
    loose["measures"][0]["entity"] = "other"
    with pytest.raises(ValueError, match="primary entity"):
        SemanticModel.model_validate(loose)
    plain = index.semantic.model_dump()
    plain["measures"][0].update(entity=None, column="abstract_number")  # not the one-column key
    with pytest.raises(RegistryError, match="one-column primary key"):
        _cross_check(index.entry, index.contract, SemanticModel.model_validate(plain))


@pytest.mark.parametrize(
    "value",
    [{"maxChars": 0, "maxShare": 0.5}, {"maxChars": 280, "maxShare": 1}, {"maxChars": 280}, "280",
     {"maxChars": True, "maxShare": 0.5}],
)  # fmt: skip
def test_an_excerpt_limit_is_declared_in_full_on_a_text_column(reg: Registry, value: Any) -> None:
    raw = reg.get(TEXT).contract.raw
    doc = {**raw, "schema": [{**raw["schema"][0], "properties": [
        {**p, "customProperties": [c for c in p.get("customProperties", []) if c["property"] != "excerpt"]
         + [{"property": "excerpt", "value": value}]} if p["name"] == "abstract_text" else p
        for p in raw["schema"][0]["properties"]]}]}  # fmt: skip
    with pytest.raises(RegistryError, match="excerpt goes on a text"):
        parse_contract(doc, expected_id=TEXT)
    assert reg.get(TEXT).contract.column("abstract_text").excerpt == Excerpt(280, 0.5)
    assert [c.name for c in reg.get(TEXT).contract.excerpt_only] == ["abstract_text"]
    assert not reg.get(INDEX).contract.excerpt_only


def test_describe_and_provenance_never_offer_the_text_store_as_a_table(reg: Registry, tmp_path: Path) -> None:
    eng = _lake(reg, tmp_path)
    text = str(tools.describe_dataset(reg, TEXT, engine=eng))
    assert (
        "query_sql and the data tools never read this table; find_prior_work shows a short excerpt of each "
        "abstract beside its link" in text
    )
    assert "query_sql can still read the table" not in text
    # Provenance is read from the store's manifests, never its text (hard rule 8): one row per page read.
    prov = _json(tools.get_provenance(reg, eng, source_id=TEXT, fmt="json"))
    assert "refused" not in prov, prov
    assert {(r[1], r[3]) for r in prov["rows"]} == {(_page(n, y), _sha(n, y)) for n, y in
                                                    (("101", 2025), ("102", 2025), ("101", 2026))}  # fmt: skip
    assert {r[2] for r in prov["rows"]} == {"2026-03-01T12:00:00+00:00"}  # the store's latest read
    assert any("3 rows" in n for n in prov["notes"]) and any("2025 to 2026" in n for n in prov["notes"])
    assert "SECRET" not in str(prov) and "Background" not in str(prov)
    # Never staged as a table: query_sql, metrics and select are still refused.
    assert TEXT not in eng.manifests and eng._con is not None
    assert TEXT not in {r[0] for r in eng._con.execute("SELECT table_name FROM duckdb_tables()").fetchall()}
    with pytest.raises(QueryRefused) as why:
        eng.select(TEXT, f'SELECT abstract_number FROM "{TEXT}"')
    assert why.value.code == "excerpt_only"
    # describe_dataset and list_sources now say when the store was read and how many rows it holds.
    described = _json(tools.describe_dataset(reg, TEXT, engine=eng, fmt="json"))
    assert described["last_fetched"] == "2026-03-01" and described["retrieved_at"].startswith("2026-03-01")
    listed = _json(tools.list_sources(reg, eng, fmt="json"))
    row = next(dict(zip(listed["columns"], r, strict=True)) for r in listed["rows"] if r[0] == TEXT)
    assert row["retrieved_at"].startswith("2026-03-01") and row["audit_raw_sha256"].split(" ")[0] in {
        _sha("101", 2025),
        _sha("102", 2025),
        _sha("101", 2026),
    }


def test_the_hosted_server_gives_a_text_stores_provenance_without_its_text(
    reg: Registry, tmp_path: Path
) -> None:
    eng = _lake(reg, tmp_path)
    eng.hosted = True
    prov = _json(tools.get_provenance(reg, eng, source_id=TEXT, fmt="json"))
    assert "refused" not in prov and "Background" not in str(prov)


def test_the_hosted_server_never_returns_text_whose_licence_keeps_it_private(
    reg: Registry, tmp_path: Path
) -> None:
    ds = reg.get("idweek_abstracts")
    rows = []
    for n, tier in (("1", "private"), ("2", "public"), ("3", "link_only")):
        row = dict.fromkeys(ds.contract.column_names)
        row |= {"doi": f"10.1/{n}", "conference": "IDWeek", "year": 2025, "title": f"Title {n}",
                "doi_url": f"https://doi.org/10.1/{n}", "page_url": f"https://doi.org/10.1/{n}",
                "abstract_text": f"Synthetic text {n}", "abstract_tier": tier,
                "granularity": "abstract", "metadata_sources": "crossref", "metadata_terms": "CC0",
                "source_url": "https://api.crossref.org/x", "raw_sha256": "a" * 64,
                "retrieved_at": "2025-10-01T00:00:00+00:00"}  # fmt: skip
        rows.append({k: v for k, v in row.items() if k in ds.contract.column_names})
    private.write_rows(tmp_path, ds, "year=2025", rows, complete=True, replace=True)
    ask = "SELECT i.title, i.abstract_text FROM idweek_abstracts AS i ORDER BY i.title"
    probe = "SELECT title FROM idweek_abstracts WHERE abstract_text ILIKE '%text 1%'"

    def read(sql: str, hosted: bool) -> list[Any]:
        eng = Engine(registry=reg, lake=tmp_path, hub=None, fetch_at_run_time=False, hosted=hosted)
        return [tuple(r) for r in eng.query_sql(sql)["rows"]]

    assert read(ask, hosted=True) == [("Title 1", None), ("Title 2", "Synthetic text 2"), ("Title 3", None)]
    assert read(probe, hosted=True) == []  # nor can a filter tell what the text holds
    assert (
        len([r for r in read(ask, hosted=False) if r[1]]) == 3
    )  # a maintainer's own computer reads its own store
